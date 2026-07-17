# Design — AI Indian Stock Market Paper Trading Platform

## 1. Architecture Decision

### 1.1 Choice: Modular Monolith (not microservices)

The prompt lists 11 "modules" which could tempt a microservices split. I'm recommending a **modular monolith**: one FastAPI deployable, internally organized into strictly isolated modules (each with its own domain, service layer, and repository), communicating through Python interfaces and an in-process event bus — not network calls.

**Why this beats microservices here:**

- **Team size / stage**: this is a single-deployable product being built by one team (you + me), not multiple independently-scaled teams. Microservices add network latency, distributed transactions, service discovery, and deployment complexity that buy nothing at this stage.
- **Data cohesion**: almost every module reads/writes the same PostgreSQL schema transactionally (e.g., an AI decision → order → trade → position update must be consistent). Splitting these across services would force distributed transactions or eventual consistency for no real benefit.
- **Cost**: free-tier deployment (a single Docker Compose stack) is far more realistic for a project built on free data sources than running 8+ services.
- **Future-proofing**: because each module is isolated behind an interface (`MarketDataProvider`, `NewsProvider`, `AIAgent`, etc.), extracting any module into its own microservice later is a mechanical refactor, not a rewrite. You get the option without paying for it now.
- **Scheduler-heavy workload**: most "modules" here are actually scheduled batch jobs (data refresh, indicator compute, AI decision cycle) rather than independently-scaled request-serving services — that's a monolith-with-background-workers shape, not a microservices shape.

Where I do enforce hard boundaries: the **AI Decision Engine** (multi-agent) is isolated as its own subsystem with a clean orchestration interface, because it's the most likely candidate to later move to its own worker process if LLM latency demands it (see §7). I'm designing for that seam now.

**Local-LLM addendum**: with Ollama running on the same CPU-only host as everything else, LLM inference is a comparatively slow, CPU-bound operation (unlike a cloud API call, which is I/O-bound and cheap on local resources). AI Decision Engine calls to `AIProviderPort` are therefore always executed in a background thread pool (`run_in_threadpool` / a dedicated executor), never on the FastAPI event loop, so a slow inference doesn't stall unrelated API requests (e.g. someone loading the Portfolio page while a decision cycle is running). This is a concrete consequence of choosing local LLMs and is called out again in §6.5.

### 1.2 High-Level System Diagram

```
                         ┌─────────────────────────────┐
                         │        React Frontend       │
                         │  (Vite + Tailwind + TV Charts)│
                         └───────────────┬─────────────┘
                                         │ REST /api/v1
                         ┌───────────────▼─────────────┐
                         │        FastAPI App          │
                         │  (Dashboard API / Routers)  │
                         └───────────────┬─────────────┘
                                         │
        ┌────────────────────────────────┼─────────────────────────────────┐
        │                                │                                 │
┌───────▼────────┐              ┌────────▼─────────┐             ┌─────────▼────────┐
│ Market Data Svc │              │  News Service    │             │ Technical Indicator│
│ (Upstox→yfinance)│             │ (RSS aggregator)  │             │      Engine        │
└───────┬────────┘              └────────┬─────────┘             └─────────┬────────┘
        │                                │                                 │
        └────────────────┬───────────────┴────────────────┬────────────────┘
                          │                                │
                 ┌────────▼─────────┐            ┌─────────▼──────────┐
                 │ Fundamental Svc   │            │  AI Decision Engine │
                 │                   │            │ (6-agent pipeline)  │
                 └────────┬──────────┘            └─────────┬──────────┘
                          │                        AIProviderPort │
                          │                                 ▼
                          │                        ┌──────────────────┐
                          │                        │  Ollama (local)   │  ← default, offline
                          │                        │  qwen2.5:7b        │     OpenAI/Anthropic:
                          │                        │  localhost:11434   │     future, opt-in only
                          │                        └──────────────────┘
                          └────────────────┬────────────────┘
                                           │
                                 ┌─────────▼──────────┐
                                 │ Risk + Portfolio Mgr │
                                 │  (constraints check) │
                                 └─────────┬──────────┘
                                           │
                                 ┌─────────▼──────────┐
                                 │ Paper Trading Engine │
                                 │ (simulated fills)    │
                                 └─────────┬──────────┘
                                           │
                                 ┌─────────▼──────────┐
                                 │     PostgreSQL       │
                                 └──────────────────────┘

        ┌──────────────────────────────────────────────┐
        │   APScheduler (in-process background jobs)    │
        │  drives: data refresh, news refresh, indicator │
        │  recompute, AI decision cycles, notifications   │
        └──────────────────────────────────────────────┘
```

### 1.3 Core Architectural Patterns

- **Ports & Adapters (Hexagonal)**: each external dependency (Upstox, yfinance, RSS feeds, LLM provider, email/Telegram) is defined as a Python `Protocol`/ABC ("port") in the domain layer. Concrete implementations ("adapters") live in an `infrastructure/` layer and are wired via dependency injection. Swapping Upstox for yfinance, or OpenAI for a local model, never touches business logic.
- **Repository Pattern**: all DB access goes through repository classes per aggregate (`StockRepository`, `OrderRepository`, ...). Services never touch SQLAlchemy sessions directly beyond the repository boundary.
- **Service Layer**: one service per module encapsulating business rules (`PaperTradingService`, `IndicatorService`, ...). Routers are thin — they validate input (Pydantic), call a service, return a response schema.
- **Strategy/Registry Pattern**: technical indicators and AI agents are registered in a registry so new ones can be added by dropping in a new class + one registration line (Open/Closed Principle).
- **Dependency Injection**: FastAPI's `Depends()` system wires repositories/services/providers. No global singletons for stateful things (DB sessions, provider clients).
- **Event-driven glue (in-process)**: a lightweight in-process event bus (e.g., simple pub/sub, not Kafka) lets modules react to events like `PriceUpdated`, `DecisionMade`, `TradeExecuted` without hard-importing each other, keeping coupling low while staying in one process.
- **Layered config resolution (for experiments, §6.4)**: every tunable parameter (indicator period, ATR multiplier, analyst weight) and every swappable component (which Market Analyst implementation runs) is looked up through one `ConfigResolver.resolve(run_context, key, default)` call, never read as a raw constant or a direct `settings[key]` lookup. Production behavior is `resolve()` with no experiment in `run_context` (falls straight to defaults/settings). This is the seam that lets the Experiment Framework layer overrides on top without touching any module's business logic.
- **One model, many prompts (for the AI Decision Engine, §6.5)**: the six analyst/manager "agents" are not six models. They are one shared `AIProviderPort` client, invoked six times with six different system prompts (loaded from `prompts/`) and six different structured-output schemas. This keeps resource usage on local hardware bounded to a single loaded model, while still giving each agent a distinct persona/task.

### 1.4 Safety Guarantee: "Never real trades"

This is enforced architecturally, not just by convention:
- There is **no adapter class in the codebase that calls a real order-placement endpoint**. The `BrokerPort` interface only ever has one implementation: `SimulatedBroker`.
- Upstox integration is scoped to **read-only market-data endpoints only** (quotes/historical candles). The Upstox order-placement API is never imported, and API credentials used are request-token/read-scope only — this is documented explicitly in `infrastructure/market_data/upstox_client.py` and in setup docs so nobody accidentally wires in trading scope.
- A CI-style static check (simple grep-based test) asserts no source file references Upstox/broker order-placement endpoints, run in the test suite as a guardrail.

### 1.5 Safety Guarantee: "AI never decides the trade, and runs fully offline by default"

Two related guarantees, both enforced structurally, not by convention:

- **AI is an input, not the decision-maker.** No agent class, including Head Trader, is permitted to return a `FinalDecision` directly from an LLM call. `HeadTraderService.decide()` is a plain deterministic function (§6.2); it accepts `AgentReport`s (which may themselves be LLM-generated) as data and runs fixed scoring/gating code. There is no code path where `AIProviderPort.generate(...)` output is written directly into `orders`/`trades` — it always passes through the deterministic rules engine and the Risk/Portfolio gates first. This mirrors and enforces the required flow: **Market Data → Indicators → Rules Engine → AI Analysis → Risk Validation → Paper Trading** (detailed in §6.1).
- **Offline by default.** The default provider (`AI_PROVIDER=ollama`) talks only to `localhost:11434` (or a configured local/LAN Ollama host) — no external network call is made for AI reasoning. The only network calls the platform makes are to market-data and news sources (Upstox/yfinance/RSS feeds), which are unrelated to AI. `OpenAIProvider`/`AnthropicProvider` exist as future adapters behind the same `AIProviderPort` but are disabled by default and require an explicit API key + config change to activate — the system never silently reaches out to a paid cloud API.

## 2. Repository / Folder Structure

```
ai-paper-trading-platform/
├── backend/
│   ├── app/
│   │   ├── main.py                     # FastAPI app factory, startup/shutdown (scheduler)
│   │   ├── config.py                   # Pydantic Settings (env-driven config)
│   │   ├── dependencies.py             # DI providers (get_db, get_settings, get_*_service)
│   │   ├── events.py                   # in-process event bus
│   │   │
│   │   ├── api/                        # HTTP layer (thin routers only)
│   │   │   └── v1/
│   │   │       ├── router.py           # aggregates all routers
│   │   │       ├── stocks.py
│   │   │       ├── watchlist.py
│   │   │       ├── portfolio.py
│   │   │       ├── trades.py
│   │   │       ├── decisions.py
│   │   │       ├── news.py
│   │   │       ├── backtests.py
│   │   │       ├── settings.py
│   │   │       └── dashboard.py
│   │   │
│   │   ├── domain/                     # pure business logic, no framework/DB imports
│   │   │   ├── entities/               # dataclasses: Stock, Position, Order, Decision...
│   │   │   ├── value_objects/          # Money, Ticker, Percentage, DateRange...
│   │   │   └── ports/                  # Protocol/ABC interfaces
│   │   │       ├── market_data_port.py
│   │   │       ├── news_port.py
│   │   │       ├── ai_provider_port.py
│   │   │       ├── notification_port.py
│   │   │       └── broker_port.py      # SimulatedBroker is the ONLY implementer
│   │   │
│   │   ├── modules/                    # one package per system module
│   │   │   ├── market_data/
│   │   │   │   ├── service.py
│   │   │   │   └── schemas.py
│   │   │   ├── news/
│   │   │   │   ├── service.py
│   │   │   │   ├── sentiment.py
│   │   │   │   └── schemas.py
│   │   │   ├── indicators/
│   │   │   │   ├── service.py
│   │   │   │   ├── registry.py         # plugin registry for indicators
│   │   │   │   └── calculators/        # rsi.py, macd.py, ema.py, supertrend.py...
│   │   │   ├── fundamentals/
│   │   │   │   └── service.py
│   │   │   ├── ai_engine/
│   │   │   │   ├── orchestrator.py     # Head Trader orchestration
│   │   │   │   ├── agents/
│   │   │   │   │   ├── base.py
│   │   │   │   │   ├── market_analyst.py
│   │   │   │   │   ├── news_analyst.py
│   │   │   │   │   ├── fundamental_analyst.py
│   │   │   │   │   ├── risk_manager.py
│   │   │   │   │   ├── portfolio_manager.py
│   │   │   │   │   └── head_trader.py
│   │   │   │   └── schemas.py          # AgentReport, FinalDecision
│   │   │   ├── portfolio/
│   │   │   │   ├── service.py
│   │   │   │   └── analytics.py        # Sharpe, drawdown, win rate
│   │   │   ├── paper_trading/
│   │   │   │   ├── service.py
│   │   │   │   └── simulated_broker.py
│   │   │   ├── backtesting/
│   │   │   │   └── service.py
│   │   │   ├── scheduler/
│   │   │   │   └── jobs.py
│   │   │   └── notifications/
│   │   │       ├── service.py
│   │   │       └── adapters/           # log_adapter.py, email_adapter.py, telegram_adapter.py
│   │   │
│   │   ├── infrastructure/             # adapters implementing domain ports
│   │   │   ├── db/
│   │   │   │   ├── base.py             # SQLAlchemy Base, session factory
│   │   │   │   ├── models/             # ORM models, mirrors schema in design.md §3
│   │   │   │   └── repositories/       # StockRepository, OrderRepository, ...
│   │   │   ├── market_data_providers/
│   │   │   │   ├── upstox_client.py    # read-only: quotes/candles
│   │   │   │   └── yfinance_client.py
│   │   │   ├── news_providers/
│   │   │   │   └── rss_client.py       # generic RSS + per-source configs
│   │   │   └── ai_providers/           # all implementers of AIProviderPort
│   │   │       ├── ollama_provider.py  # DEFAULT — local, offline, free
│   │   │       ├── openai_provider.py  # future, disabled by default, requires API key
│   │   │       ├── anthropic_provider.py # future, disabled by default, requires API key
│   │   │       └── prompt_loader.py    # loads/versions files from prompts/
│   │   │
│   │   └── core/
│   │       ├── logging.py
│   │       ├── exceptions.py
│   │       └── security.py             # auth (see Open Decision OD-2)
│   │
│   ├── prompts/                        # version-controlled agent system prompts (see §6.6)
│   │   ├── market_analyst.md
│   │   ├── news_analyst.md
│   │   ├── fundamental_analyst.md
│   │   ├── risk_manager.md
│   │   ├── portfolio_manager.md
│   │   └── head_trader.md
│   ├── alembic/                        # DB migrations
│   ├── tests/
│   │   ├── unit/
│   │   ├── integration/
│   │   └── guardrails/
│   │       ├── test_no_real_broker_calls.py
│   │       └── test_ai_never_decides_trade.py   # asserts no direct AIProviderPort -> orders/trades write path
│   ├── pyproject.toml
│   └── Dockerfile
│
├── frontend/
│   ├── src/
│   │   ├── main.tsx
│   │   ├── App.tsx
│   │   ├── pages/
│   │   │   ├── Dashboard/
│   │   │   ├── Portfolio/
│   │   │   ├── Stocks/
│   │   │   ├── Watchlist/
│   │   │   ├── TradeHistory/
│   │   │   ├── AIDecisions/
│   │   │   ├── News/
│   │   │   ├── Backtesting/
│   │   │   └── Settings/
│   │   ├── components/
│   │   │   ├── charts/                 # TradingView Lightweight Charts wrappers
│   │   │   ├── layout/
│   │   │   └── ui/
│   │   ├── api/                        # typed API client (per module)
│   │   ├── hooks/
│   │   ├── store/                      # state management
│   │   └── types/
│   ├── vite.config.ts
│   ├── tailwind.config.js
│   └── Dockerfile
│
├── docs/
│   ├── architecture.md
│   ├── database.md
│   ├── api.md
│   └── setup.md
│
├── docker-compose.yml                  # services: postgres, backend, frontend, ollama (see §6.9)
├── .env.example                        # incl. AI_PROVIDER, OLLAMA_MODEL, OLLAMA_URL
└── README.md
```

## 3. Database Schema (PostgreSQL, normalized to 3NF)

Types use PostgreSQL conventions. All tables have `id BIGSERIAL PRIMARY KEY`, `created_at`, `updated_at` unless noted.

```sql
-- Reference data
stocks (
  id, symbol UNIQUE NOT NULL,        -- e.g. 'RELIANCE'
  isin, exchange DEFAULT 'NSE',
  name, sector, industry,
  is_active BOOLEAN DEFAULT TRUE,
  created_at, updated_at
)

historical_prices (
  id, stock_id FK->stocks,
  timeframe (enum: '1d','1h','15m',...),
  ts TIMESTAMPTZ NOT NULL,
  open, high, low, close NUMERIC,
  volume BIGINT,
  UNIQUE(stock_id, timeframe, ts)
)

live_prices (                        -- latest snapshot, upserted, not history
  stock_id FK->stocks PK,
  ltp NUMERIC, day_change NUMERIC, day_change_pct NUMERIC,
  volume BIGINT, updated_at
)

news (
  id, source (enum: google_news, moneycontrol, economic_times, livemint),
  url UNIQUE, title, summary, published_at,
  sentiment_score NUMERIC,           -- -1..1
  fetched_at
)

news_stock_map (                     -- many-to-many news <-> stocks
  news_id FK->news, stock_id FK->stocks,
  relevance_score NUMERIC,
  PRIMARY KEY(news_id, stock_id)
)

technical_indicators (
  id, stock_id FK->stocks, timeframe,
  indicator_name (e.g. 'RSI_14'),
  ts TIMESTAMPTZ, value NUMERIC,
  metadata JSONB,                    -- for multi-value indicators (MACD line/signal/hist)
  UNIQUE(stock_id, timeframe, indicator_name, ts)
)

watchlist (
  id, name DEFAULT 'default',
  user_id FK->users NULL,            -- nullable until multi-user decided (OD-2)
  created_at
)
watchlist_items (
  watchlist_id FK->watchlist, stock_id FK->stocks,
  added_at, PRIMARY KEY(watchlist_id, stock_id)
)

portfolio (
  id, user_id FK->users NULL,
  name, initial_capital NUMERIC DEFAULT 1000000,
  cash_balance NUMERIC NOT NULL,
  is_shadow BOOLEAN DEFAULT FALSE,   -- TRUE = belongs to an experiment's shadow_portfolios row, never the production one
  created_at, updated_at
)

positions (
  id, portfolio_id FK->portfolio, stock_id FK->stocks,
  quantity NUMERIC NOT NULL,
  avg_buy_price NUMERIC NOT NULL,
  realized_pnl NUMERIC DEFAULT 0,
  UNIQUE(portfolio_id, stock_id)
)

orders (
  id, portfolio_id FK->portfolio, stock_id FK->stocks,
  ai_decision_id FK->ai_decisions NULL,
  side (enum: BUY, SELL),
  order_type (enum: MARKET, LIMIT),
  quantity NUMERIC, limit_price NUMERIC NULL,
  status (enum: PENDING, FILLED, REJECTED, CANCELLED),
  created_at, updated_at
)

trades (                             -- fills against orders (simulated)
  id, order_id FK->orders,
  portfolio_id FK->portfolio, stock_id FK->stocks,
  side, quantity, price NUMERIC,
  fees NUMERIC DEFAULT 0,
  executed_at
)

ai_decisions (
  id, stock_id FK->stocks,
  action (enum: BUY, SELL, HOLD),
  confidence NUMERIC,                -- 0..1
  reasons TEXT[],
  risk_level (enum: LOW, MEDIUM, HIGH),
  suggested_allocation_pct NUMERIC,
  stop_loss NUMERIC, target NUMERIC,
  expected_holding_period_days INT,
  agent_reports JSONB,               -- snapshot of all 6 agent reports; each report embeds its own
                                      -- ai_metadata {model_name, model_version, prompt_name,
                                      -- prompt_version, temperature, inference_timestamp} (see §6.6)
  input_snapshot JSONB,              -- exact inputs the agents/rules ran against (see §6.3)
  rules_version TEXT NOT NULL,       -- version tag of the deterministic rule set / weights used
  settings_snapshot JSONB,           -- resolved settings values (weights, thresholds) at decision time
  ai_provider TEXT NOT NULL,         -- 'ollama' | 'openai' | 'anthropic', the provider active at decision time
  head_trader_ai_metadata JSONB,     -- ai_metadata for the Head Trader's own reasoning-generation call, if any
  experiment_run_id FK->experiment_runs NULL,  -- NULL = production baseline decision
  decided_at, backtest_id FK->backtests NULL   -- NULL = live decision
)

backtests (
  id, name, stock_universe JSONB,    -- list of stock_ids or 'ALL'
  start_date, end_date,
  initial_capital NUMERIC,
  status (enum: PENDING, RUNNING, COMPLETED, FAILED),
  result_metrics JSONB,              -- sharpe, drawdown, win_rate, cagr...
  experiment_id FK->experiments NULL,        -- NULL = baseline/production rules
  experiment_run_id FK->experiment_runs NULL,-- resolved param snapshot used
  created_at, completed_at
)

experiments (
  id, key TEXT UNIQUE NOT NULL,      -- e.g. 'rsi-period-21', 'atr-mult-3'
  name, description,
  status (enum: DRAFT, ACTIVE, PAUSED, ARCHIVED) DEFAULT 'DRAFT',
  overrides JSONB NOT NULL,          -- {"indicators.rsi.period": 21, "risk.atr_multiplier": 3}
  component_variants JSONB,          -- {"market_analyst": "market_analyst_v2"} - swap registry entries
  is_shadow_live BOOLEAN DEFAULT FALSE,  -- whether this experiment runs a live shadow portfolio
  created_by, created_at, updated_at
)

experiment_runs (                    -- one row per resolved-config snapshot an experiment actually used
  id, experiment_id FK->experiments,
  resolved_config JSONB NOT NULL,    -- full effective config (defaults + overrides merged), frozen
  config_hash TEXT NOT NULL,         -- hash of resolved_config, for dedup/comparison
  started_at, ended_at
)

shadow_portfolios (                  -- per-experiment paper portfolio, fully isolated from production portfolio
  id, experiment_id FK->experiments UNIQUE,
  portfolio_id FK->portfolio UNIQUE, -- points to a portfolio row created with is_shadow=TRUE
  created_at
)

settings (
  key TEXT PRIMARY KEY, value JSONB, updated_at
)

logs (
  id, level (enum: INFO, WARN, ERROR),
  module TEXT, message TEXT, context JSONB,
  created_at
)

users (                              -- included for auth (see OD-2), minimal for v1
  id, email UNIQUE, hashed_password, role, created_at
)
```

**Normalization notes:**
- `news_stock_map` resolves the news↔stock many-to-many (a news article can affect several stocks) instead of a repeated/array column.
- `technical_indicators` is a single generic table (EAV-lite via `indicator_name` + `metadata JSONB`) rather than one column per indicator — this directly satisfies the "more indicators should be easy to add" requirement without schema migrations per indicator.
- `orders` vs `trades` are separated because one order can (in future, e.g. partial fills) produce multiple trades; for v1 fills are always immediate/full, but the separation keeps the model correct and matches real trading systems, aiding later realism (e.g. simulated partial fills, slippage modeling).
- `ai_decisions.agent_reports JSONB` stores the full structured output of all 6 agents at decision time for audit, while `orders.ai_decision_id` links the resulting trade back to the exact decision that caused it — full traceability from decision → order → trade.
- `ai_decisions.input_snapshot`, `rules_version`, and `settings_snapshot` are denormalized/redundant by design (they duplicate data that also exists in `historical_prices`, `news`, `technical_indicators`, `settings`, etc.). This is an intentional, justified exception to 3NF: reproducibility requires freezing point-in-time inputs that the source tables do not guarantee to preserve unchanged (see §6.3).
- `experiment_runs.resolved_config` is likewise a deliberate denormalized snapshot: an `experiments.overrides` row can be edited later (e.g. you tweak the RSI period from 21 to 25 while iterating), but any decision/backtest that already ran must keep pointing at the exact config it used, not the experiment's current definition. `config_hash` lets the UI/API detect when two runs used identical effective config even if triggered separately.
- `shadow_portfolios` is a thin join table rather than adding an `experiment_id` column directly onto `portfolio`, because production portfolios must never have an experiment association (enforced structurally: a portfolio is either the one production row with `is_shadow=FALSE`, or it's linked from exactly one `shadow_portfolios` row).
- Per-agent AI metadata (`model_name`, `model_version`, `prompt_name`, `prompt_version`, `temperature`, `inference_timestamp`) is embedded inside each entry of `agent_reports JSONB` rather than a separate `ai_inferences` table, because the requirement is "persisted alongside every AI decision" for audit/replay, and each decision has a small fixed number of agent calls (≤6) — a JSONB array of small objects avoids a join for a read pattern that's always "give me the whole decision." If per-inference analytics across decisions becomes a need later (e.g. "average Ollama latency this week"), this is a mechanical extraction into a dedicated table without changing the decision read path.

## 4. API Contracts (`/api/v1`)

All responses use a consistent envelope: `{ "data": ..., "meta": {...} }` for lists (with pagination meta), or `{ "data": ... }` for single resources. Errors: `{ "error": { "code", "message", "details" } }`.

| Module | Method & Path | Description |
|---|---|---|
| Stocks | `GET /stocks` | List stocks, filter by sector/search |
| | `GET /stocks/{symbol}` | Stock detail incl. latest price |
| | `GET /stocks/{symbol}/history?timeframe=1d&from=&to=` | OHLCV series |
| | `GET /stocks/{symbol}/indicators?names=RSI_14,MACD` | Latest/series indicator values |
| Watchlist | `GET /watchlist` / `POST /watchlist/items` / `DELETE /watchlist/items/{stock_id}` | Manage watchlist |
| Portfolio | `GET /portfolio` | Cash, total value, allocation breakdown |
| | `GET /portfolio/positions` | Current open positions |
| | `GET /portfolio/analytics` | Sharpe, drawdown, win rate, equity curve |
| Trades | `GET /trades?from=&to=&stock=&side=` | Trade history, filterable |
| | `GET /orders/{id}` | Order + resulting trade detail |
| AI Decisions | `GET /decisions?stock=&action=&from=&to=` | Decision history |
| | `GET /decisions/{id}` | Full decision incl. all agent reports |
| | `POST /decisions/run` | Manually trigger a decision cycle (admin/dev) |
| News | `GET /news?stock=&from=&to=` | News feed with sentiment |
| Backtesting | `POST /backtests` | Create + queue a backtest run |
| | `GET /backtests/{id}` | Status + result metrics |
| | `GET /backtests/{id}/trades` | Trades generated during backtest |
| Settings | `GET /settings` / `PUT /settings/{key}` | Read/update configurable settings, incl. `ai.provider`, `ai.ollama_model`, `ai.ollama_url`, `ai.temperature` per agent |
| AI Providers | `GET /ai/providers` | List registered `AIProviderPort` implementations and which is active |
| | `GET /ai/health` | Checks connectivity to the active provider (e.g. pings Ollama `/api/tags`); surfaces "Ollama unreachable" in Settings UI |
| | `GET /ai/prompts` | List prompt files under `prompts/` with their current version metadata |
| Experiments | `GET /experiments` / `POST /experiments` | List/create experiments (key, overrides, component_variants) |
| | `GET /experiments/{key}` | Experiment detail incl. run history |
| | `PATCH /experiments/{key}` | Update status (DRAFT→ACTIVE→PAUSED→ARCHIVED), overrides |
| | `POST /experiments/{key}/backtest` | Run a backtest under this experiment's config |
| | `POST /experiments/{key}/shadow/start` \| `/shadow/stop` | Start/stop a live shadow portfolio for this experiment |
| | `GET /experiments/compare?keys=exp-a,exp-b&baseline=true` | Side-by-side metrics comparison across experiments (+ optional baseline) |
| Dashboard | `GET /dashboard/summary` | Aggregated home-page payload (portfolio snapshot, top movers, recent decisions, recent news) |

All list endpoints support `page`, `page_size`, and relevant filters. All endpoints are under `/api/v1` for versioning; breaking changes ship as `/api/v2` alongside.

## 5. Service Module Responsibilities

| Module | Responsibility | Depends on (via port) | Replaceable unit |
|---|---|---|---|
| Market Data Service | Fetch/cache live + historical prices | `MarketDataPort` | Upstox client, yfinance client |
| News Service | Fetch, dedupe, score sentiment | `NewsPort` | RSS client per source |
| Technical Indicator Engine | Compute indicators on demand/schedule | none (pure functions over price series) | each indicator calculator |
| Fundamental Analysis Service | Basic fundamentals (P/E, market cap, sector) from free sources | `MarketDataPort` (extended) | data source adapter |
| AI Decision Engine | Orchestrate 6 agents (1 shared model, 6 prompts) → deterministic final decision | `AIProviderPort` | Ollama (default), OpenAI, Anthropic |
| Portfolio Manager | Track positions, compute analytics | DB repositories | — |
| Paper Trading Engine | Convert decisions → simulated orders/trades | `BrokerPort` (SimulatedBroker only) | fee/slippage model |
| Backtesting Engine | Replay pipeline over historical range | reuses AI engine + paper trading engine with a "virtual clock" | — |
| Scheduler | Cron-like orchestration of all jobs | APScheduler | job definitions |
| Notification Service | Emit alerts on trades/high-confidence decisions | `NotificationPort` | log/email/Telegram adapters |
| Experiment Framework | Resolve config overrides, manage experiment/run lifecycle, orchestrate backtest & shadow-live execution, compare results | reuses AI Decision Engine + Backtesting Engine + Paper Trading Engine (via `run_context`) | — |
| Dashboard API | Aggregate reads for frontend | all above services | — |

Each service is instantiated with its dependencies injected (constructor injection), registered via FastAPI `Depends()` providers in `dependencies.py`. No service imports another service's internals directly — only through its public interface.

## 6. AI Decision Engine — Multi-Agent Design

### 6.1 Pipeline

```
        ┌───────────────┐ ┌───────────────┐ ┌──────────────────────┐
        │ Market Analyst │ │ News Analyst  │ │ Fundamental Analyst   │
        │ (indicators,   │ │ (sentiment,   │ │ (valuation, sector    │
        │  trend, momentum)│ │  news volume) │ │  health)             │
        └───────┬───────┘ └───────┬───────┘ └──────────┬────────────┘
                │                 │                     │
                └─────────────────┼─────────────────────┘
                                  ▼
                       [ 3 independent AgentReports ]
                                  │
              ┌───────────────────┼───────────────────┐
              ▼                                       ▼
       ┌─────────────┐                       ┌────────────────────┐
       │ Risk Manager │                       │ Portfolio Manager   │
       │ (position    │                       │ (current allocation,│
       │  limits, vol) │                       │  cash available)    │
       └──────┬───────┘                       └─────────┬───────────┘
              └───────────────────┬───────────────────────┘
                                  ▼
                          ┌──────────────┐
                          │ Head Trader   │  ← combines all 5 reports
                          │ (final decision)│    into FinalDecision
                          └──────────────┘
```

Each agent is a class implementing:

```python
class Agent(Protocol):
    name: str
    def analyze(self, context: DecisionContext) -> AgentReport: ...
```

`DecisionContext` bundles everything an agent might need (stock, price history, indicators, recent news, fundamentals, current portfolio state) — agents pull only what they need from it, keeping them independently testable with fixture contexts.

```python
@dataclass
class AIInferenceMetadata:
    model_name: str
    model_version: str          # Ollama model digest (not just tag - see §6.7)
    prompt_name: str
    prompt_version: str
    temperature: float
    inference_timestamp: datetime

@dataclass
class AgentReport:
    agent_name: str
    stance: Literal["BULLISH","BEARISH","NEUTRAL"]
    confidence: float               # 0..1
    key_signals: list[str]
    reasoning: str
    raw_metrics: dict               # e.g. {"rsi": 71.2, "macd_cross": "bullish"}
    ai_metadata: AIInferenceMetadata | None  # None for agents that produced no LLM call (e.g. degraded mode)

@dataclass
class FinalDecision:
    stock_id: int
    action: Literal["BUY","SELL","HOLD"]
    confidence: float
    reasons: list[str]
    risk_level: Literal["LOW","MEDIUM","HIGH"]
    suggested_allocation_pct: float
    stop_loss: float
    target: float
    expected_holding_period_days: int
    agent_reports: list[AgentReport]
```

### 6.2 End-to-end pipeline order & Head Trader combination logic

The full pipeline, in the exact required order, is:

```
Market Data → Indicators → Rules Engine → AI Analysis → Risk Validation → Paper Trading
```

Concretely, per decision cycle for a stock:

1. **Market Data**: latest OHLCV + live price fetched/read from `historical_prices`/`live_prices` (Market Data Service).
2. **Indicators**: RSI/MACD/EMA/ATR/etc. computed or read from `technical_indicators` (Technical Indicator Engine) — pure deterministic math, no AI involved.
3. **Rules Engine (pre-AI, deterministic)**: cheap deterministic filters run first — e.g. "skip stocks with insufficient historical data," "skip if ATR indicates a halt/circuit-limit condition," "skip if already at max position count." This avoids wasting a local LLM's limited throughput analyzing stocks that a deterministic rule would reject anyway. Only stocks that pass go on to AI Analysis.
4. **AI Analysis**: the three analyst agents (Market, News, Fundamental) each call the shared `AIProviderPort` with their own prompt + the relevant slice of `DecisionContext`, returning a structured `AgentReport` (§6.1). This is analysis/opinion generation only — no action is decided here.
5. **Rules Engine (combination, deterministic) — the Head Trader**: the Head Trader is **not** "ask an LLM to summarize the reports" — that would reintroduce the exact anti-pattern the requirements explicitly reject. It's a deterministic scoring function that consumes the AI analyst reports as data:
   1. Compute a weighted stance score from Market/News/Fundamental analyst reports (weights configurable in `settings`, e.g. 0.4/0.3/0.3).
   2. Map the weighted score to a provisional action + confidence via configurable thresholds (e.g., score > 0.6 → BUY, < -0.6 → SELL, else HOLD).
   3. Stop loss / target are computed from ATR-based volatility bands (deterministic, from the Risk Manager's structured output), not guessed by the LLM.
6. **Risk Validation (deterministic gate)**: Risk Manager and Portfolio Manager act as **gates**, not voters — they may also use the local LLM to produce a structured qualitative report (e.g. "elevated sector risk"), but the actual gating condition is deterministic code evaluating hard numeric constraints (max position %, available cash, ATR-volatility threshold, sector concentration limit). If either gate returns `block=True`, the action is forced to `HOLD` regardless of the weighted score from step 5, and the reason is recorded. This is the step that makes "the LLM never decides whether a trade executes" concrete: even a maximally bullish AI analysis cannot bypass a failed deterministic risk check.
7. **Paper Trading**: only a decision that passed Risk Validation reaches the Paper Trading Engine to become a simulated order/trade.
8. An LLM call (optional, via `AIProviderPort`, using the `head_trader` prompt) is used only to turn the structured decision + all upstream reports into a human-readable `reasoning` explanation for the dashboard — the LLM never decides the action itself, and this call happens *after* the action/risk gates are already final. This keeps the system deterministic/backtestable even with the LLM disabled (important since backtests must be reproducible, and LLM calls are nondeterministic and, for cloud providers, costly).

This satisfies "don't just ask an LLM buy/sell" while still allowing an LLM to add analytical and explanatory value at two clearly separated points (analysis in step 4, explanation in step 8), and — critically — keeps backtesting deterministic (steps 5-7 are pure functions of the stored `AgentReport`s) even when replaying without re-invoking the LLM at all.

### 6.3 Reproducibility & Explainability Guarantee

Requirement: *every decision must be reproducible from historical data and explainable through stored inputs, rules, and AI reasoning.* This is designed in, not bolted on after:

- **Input snapshot, not input reference.** `ai_decisions.input_snapshot` stores the actual values each agent consumed — the specific price bars, indicator values, news items (with sentiment scores), fundamentals, and portfolio/cash state *at decision time* — as a JSONB document, rather than just foreign keys into `historical_prices`/`news`/etc. Foreign keys alone are insufficient because upstream data can be corrected, backfilled, or deleted later (e.g. a bad Yahoo Finance tick gets fixed), which would silently change a "reproduced" decision if it re-read live tables. The snapshot freezes exactly what was seen.
- **Rules/weights versioning.** `rules_version` + `settings_snapshot` capture which version of the Head Trader's scoring rules and which weight/threshold values (§6.2 step 1-3) were active. Settings are mutable over time (configurable by design), so a decision from March must record the March weights, not read today's `settings` table.
- **Deterministic replay function.** `ai_engine/orchestrator.py` exposes `replay(decision_id) -> FinalDecision` which reconstructs a `DecisionContext` purely from `input_snapshot` + `rules_version`/`settings_snapshot` (never touching live DB tables for market/news/portfolio state) and re-runs the same deterministic scoring code. Because steps 1-4 of the Head Trader logic are pure functions of the snapshot, `replay()` must yield byte-identical action/confidence/risk output. This is asserted by a regression test that replays a sample of historical decisions on every CI run.
- **LLM reasoning is explanatory, not decisional (already true per §6.2 step 5)** — so replay reproduces the *decision* deterministically even if the LLM reasoning text is regenerated or the LLM is disabled. The originally-generated reasoning text is also stored verbatim in `agent_reports`/`reasons` so the original explanation is always available even if the LLM provider is later swapped or discontinued.
- **Backtests reuse the same replay path.** The Backtesting Engine (M8) doesn't have a separate decision codepath — it feeds historical `DecisionContext`s through the identical orchestrator used live, guaranteeing that "what the AI would have decided historically" and "why it decided that" use one code path, not two implementations that could drift.

### 6.4 Experiment Framework

**Problem this solves**: you listed concrete research questions (RSI 14 vs 21, ATR 2x vs 3x, alternate news weighting, a rewritten Market Analyst). Without a first-class mechanism, these turn into `if experiment == "x"` branches scattered through services, or worse, someone edits production constants directly to "just test something," which contaminates live decisions and isn't reproducible. The Experiment Framework's entire job is to make comparison **safe** (zero risk to production) and **rigorous** (fully reproducible, directly comparable).

**Mechanism — three pieces:**

1. **`ConfigResolver` (parameter overrides).** Every module that currently reads a tunable value — indicator periods, ATR multiplier, analyst weights, decision thresholds — reads it through `ConfigResolver.resolve(run_context, key, default)` instead of a hardcoded constant or a raw `settings` read. `run_context` optionally carries an `experiment_run_id`. If present, `resolve()` checks `experiment_runs.resolved_config` first, falling back to `settings`, then the code-level default. If absent (production path), it goes straight to `settings`/default — **zero overhead, zero behavior change** for normal operation. This is why §1.3 lists it as a core pattern: it's the single seam every experiment flows through, rather than N separate seams per module.

2. **Component variants (logic swaps, not just numbers).** For structural changes like "a new Market Analyst algorithm" (Experiment D), the existing registry pattern (§1.3, §5) already supports multiple named implementations. `experiments.component_variants` just tells the orchestrator which registry key to instantiate for that slot (e.g. `market_analyst: "market_analyst_v2"`) instead of the default. Registering a new analyst/indicator variant requires zero changes to the orchestrator — you already need the registry for OCP; the experiment framework just parameterizes *which registered entry* gets used for a given run.

3. **Execution modes.** An experiment can be exercised two ways, both going through the *same* orchestrator/pipeline code as production (no parallel implementation to drift):
   - **Backtest mode** (default, zero risk): `POST /experiments/{key}/backtest` creates an `experiment_runs` row (freezing the resolved config), then runs the existing Backtesting Engine with that `run_context`. Nothing here ever touches the live portfolio.
   - **Shadow-live mode** (opt-in via `is_shadow_live`): `POST /experiments/{key}/shadow/start` provisions a dedicated `shadow_portfolios` row (its own ₹10L virtual portfolio, `is_shadow=TRUE`) and adds the experiment's `run_context` to the live scheduled decision cycle *alongside* the production run — i.e. the scheduler runs the pipeline twice per stock per cycle (once for production config, once per active shadow experiment), each writing to its own portfolio/decisions rows. The production run is always first and is what the Dashboard/Portfolio pages show by default; shadow runs are additive reads, never substitutions. This directly satisfies "compare ideas without touching production behavior" — structurally, a shadow run has no code path that can write to the production `portfolio`/`positions` rows (different `portfolio_id`, enforced by the `shadow_portfolios` join and repository-level scoping).

4. **Comparison.** `GET /experiments/compare` pulls `result_metrics`/analytics for each requested experiment's backtests or shadow portfolio and the production baseline, and returns them in one payload for the frontend's Backtesting page to render side by side (equity curves, Sharpe, drawdown, win rate, CAGR).

**Reproducibility tie-in**: every `ai_decisions`/`backtests` row records `experiment_run_id` → `experiment_runs.resolved_config` (frozen), so replaying a decision from Experiment B six months from now reconstructs the exact ATR multiplier that was active then, even if the experiment's definition or production defaults have since changed (§6.3's guarantee extends to experiments, not just baseline).

**Promotion is manual, always.** Nothing in this framework auto-applies an experiment's parameters to production `settings` or auto-switches a component's default registry entry — that requires an explicit `PUT /settings/{key}` (or an equivalent deliberate admin action) after you've reviewed the comparison. This matches your instruction that experiments inform decisions but never silently become production behavior.

### 6.5 AI Provider Abstraction (`AIProviderPort`)

**Interface.** One port, defined in `domain/ports/ai_provider_port.py`, hides every LLM implementation detail from the rest of the app:

```python
class AIProviderPort(Protocol):
    def generate(
        self,
        *,
        system_prompt: str,           # loaded from prompts/<agent>.md by the caller
        user_content: str,            # rendered DecisionContext slice for this agent
        response_schema: type[BaseModel],  # Pydantic schema -> structured output
        temperature: float,
        seed: int | None = None,      # for reproducibility where the provider supports it
    ) -> AIResponse: ...

@dataclass
class AIResponse:
    content: BaseModel            # parsed structured output, validated against response_schema
    model_name: str
    model_version: str            # e.g. Ollama digest/tag, or OpenAI model snapshot id
    temperature: float
    seed: int | None
    inference_timestamp: datetime
    latency_ms: int
```

No module outside `infrastructure/ai_providers/` ever imports `ollama`, `openai`, or `anthropic` SDK packages — enforced by the same style of guardrail test as the broker-safety check (§1.4): `test_ai_never_decides_trade.py` also asserts no vendor SDK import appears outside that directory.

**Implementations:**

| Provider | Status | Notes |
|---|---|---|
| `OllamaProvider` | **Default, active** | Calls local Ollama HTTP API (`/api/chat`) with `format` set to the agent's JSON schema (Ollama's native [structured outputs](https://ollama.com/blog/structured-outputs) feature constrains decoding to valid JSON matching the schema, which is what makes six differently-shaped `AgentReport`/`FinalDecision` schemas reliable on a small local model without extra parsing/retry logic). Requests a `seed` for as-reproducible-as-possible sampling (see §6.7 caveat). Reads `OLLAMA_URL` and `OLLAMA_MODEL` from settings/env. |
| `OpenAIProvider` | Future, disabled by default | Stub adapter implementing the same port; requires `OPENAI_API_KEY`; not registered/instantiated unless `AI_PROVIDER=openai` is explicitly set. |
| `AnthropicProvider` | Future, disabled by default | Same shape as above, `AI_PROVIDER=anthropic`, requires `ANTHROPIC_API_KEY`. |

**Selection is pure configuration.** `dependencies.py` has one factory:

```python
def get_ai_provider(settings: Settings = Depends(get_settings)) -> AIProviderPort:
    match settings.ai_provider:
        case "ollama": return OllamaProvider(url=settings.ollama_url, model=settings.ollama_model)
        case "openai": return OpenAIProvider(api_key=settings.openai_api_key)
        case "anthropic": return AnthropicProvider(api_key=settings.anthropic_api_key)
```

No agent, service, or router ever constructs a provider directly — they all receive `AIProviderPort` through DI. Switching providers is changing `AI_PROVIDER` in `.env`/`settings` and restarting; zero source changes, per requirement §7 below.

**Degraded-mode behavior.** If the configured provider is unreachable (e.g. Ollama not running), analyst agents catch the failure and return a `NEUTRAL`, zero-confidence `AgentReport` with `key_signals: ["ai_provider_unavailable"]` rather than raising — the deterministic Rules Engine and Risk Validation gates still run normally, so a down LLM degrades decision quality (more HOLDs, since neutral reports pull the weighted score toward zero) rather than crashing the pipeline. `GET /ai/health` surfaces this state proactively in Settings.

### 6.6 Prompt Management & Versioning

**Directory layout** (already reflected in §2's folder structure):

```
backend/prompts/
├── market_analyst.md
├── news_analyst.md
├── fundamental_analyst.md
├── risk_manager.md
├── portfolio_manager.md
└── head_trader.md
```

**File format.** Each prompt file is Markdown with a small YAML front-matter header for version metadata, so prompts are human-editable, diffable in git, and machine-parseable without a separate manifest file:

```markdown
---
prompt_name: market_analyst
prompt_version: 1.2.0
response_schema: MarketAnalystReport
---

You are the Market Analyst on an Indian equities research desk...

Given the price action, indicator values, and trend data provided, assess...

Respond ONLY with a JSON object matching the required schema.
```

**Loading & versioning.** `infrastructure/ai_providers/prompt_loader.py` reads the file, parses front-matter, and returns a `PromptDefinition(name, version, template, response_schema)`. `prompt_version` is a manually-bumped semver string the developer sets when editing the prompt's wording/behavior meaningfully — this is what gets persisted per-decision (§6.3/§3), not a git commit hash, because git history isn't queryable from the running app without extra plumbing, and a manual bump keeps the versioning meaningful (typo fixes need not bump; behavior changes must). A guardrail test asserts every prompt file's front-matter is present and `prompt_version` is valid semver, so a forgotten bump fails CI rather than silently drifting.

**Editability.** Because prompts are plain files (not DB rows or inline Python strings), tuning an agent's behavior is a one-file edit + version bump + commit — no migration, no code review of orchestration logic required, consistent with §8 "Prompt Management" requirement to keep them easy to modify.

### 6.7 Reproducibility with Local LLMs — Replay Mode

§6.3 already established the reproducibility guarantee for the deterministic pipeline. Local LLMs add one more piece: **what happens when replay mode needs to reconstruct the AI analysis step itself**, not just the deterministic scoring on top of it.

- **Two replay depths.** `orchestrator.replay(decision_id, mode="fast" | "full")`:
  - `mode="fast"` (default): reuses the *originally stored* `AgentReport`s from `agent_reports` JSONB and re-runs only the deterministic Rules Engine / Risk Validation (§6.2 steps 5-7). This is instant, requires no LLM, and is what the CI reproducibility regression test (§6.3) runs on every commit — it proves the deterministic core is stable, independent of AI availability.
  - `mode="full"`: additionally *re-invokes* the LLM for each analyst using the exact `model_name`, `model_version` (Ollama model digest, so a `latest` tag drift doesn't silently change results), `prompt_name`/`prompt_version` (loaded from git history or an archived copy if the prompt file has since changed), `temperature`, and `seed` recorded in `input_snapshot`/`agent_reports[].ai_metadata`. This regenerates the AI analysis step itself, for cases like auditing "did the model actually reason correctly here" months later.
- **Why "full" replay is best-effort, not guaranteed byte-identical.** Even with a fixed seed and temperature=0, LLM inference is not guaranteed bit-for-bit reproducible across different hardware, Ollama versions, or quantization builds (floating-point non-associativity in batched matrix ops). This is a real, documented limitation of local (and cloud) LLM inference, not a gap in this design — so the requirement is scoped honestly: the *decision* (action/confidence/risk/allocation) is always exactly reproducible via `fast` replay (it's a pure function of the frozen `AgentReport`s), while `full` replay's regenerated reasoning text is expected to be semantically similar, not byte-identical, to the original. This is why the original reasoning text is always stored verbatim (§6.3) — you never depend on `full` replay to recover what was actually said.
- **Model pinning recommendation.** Because Ollama model tags can be re-pulled with updated weights under the same tag (e.g. `qwen2.5:7b` pointing to a newer build), `model_version` stores the specific model **digest** (`ollama show <model> --modelfile` / the manifest digest), not just the tag string, so `full` replay can detect "this exact model build is no longer available locally" rather than silently running a different model under the same name.

### 6.8 Local Model Recommendation for v1

**Your hardware**: 12 GB RAM, older Intel CPU, no dedicated GPU. This rules out anything above roughly a 7-8B parameter model at 4-bit quantization for usable latency — larger models will load but respond too slowly for a scheduled multi-agent pipeline calling the model six times per stock per cycle.

| Model family | Fit for this project | Trade-offs |
|---|---|---|
| **Qwen2.5 7B Instruct** (`qwen2.5:7b`, Q4_K_M) | **Recommended** | Strong instruction-following and structured-JSON reliability at 7B, ~4.5-5GB RAM at Q4_K_M (comfortably fits 12GB alongside Postgres/FastAPI), good multilingual/financial-text handling relevant to Indian market news phrasing. CPU-only throughput on an older Intel chip will be modest (roughly 3-8 tok/s is realistic without a GPU) but acceptable for a scheduled batch job, not a chat UI waiting on tokens. |
| **DeepSeek-R1-Distill-Qwen-7B** (`deepseek-r1:7b`) | Not recommended for v1 | R1-distill models are optimized for chain-of-thought *reasoning* traces — they emit long `<think>` blocks before answering, roughly doubling-to-tripling token output and thus latency for the same question. On CPU-only 12GB hardware, that's a meaningful throughput cost for six calls per stock, and the extra reasoning verbosity doesn't clearly improve structured-JSON reliability, which is what this pipeline actually needs (deterministic scoring already provides the "reasoning," per §6.2). Worth revisiting as an opt-in Experiment (§6.4) for the Head Trader's explanatory text specifically, not as the default for all six agents. |
| **Llama 3.1 8B Instruct** (`llama3.1:8b`) | Viable alternative | Comparable quality to Qwen2.5 7B on general instruction tasks, slightly larger (~4.7GB at Q4_K_M) and marginally slower on CPU. Meta's license is fine for this use. Reasonable fallback if Qwen's structured-output behavior proves less reliable in practice for a specific agent's schema. |
| **Gemma 2 9B Instruct** (`gemma2:9b`) | Not recommended for v1 | Good quality, but 9B is noticeably heavier than 7B/8B on CPU-only inference — closer to the edge of comfortable on 12GB total system RAM once Postgres/FastAPI/OS overhead is included, and slower per-token on an older CPU. Better suited if you later add a GPU. |

**Default recommendation: `qwen2.5:7b` at Q4_K_M quantization**, configured via:

```
AI_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5:7b
OLLAMA_URL=http://localhost:11434
```

Reasoning: it gives the best balance of structured-output reliability (critical — six agents each need valid JSON matching a specific schema, and malformed output degrades to the neutral-fallback path in §6.5) and RAM headroom on a 12GB CPU-only machine, without the extra reasoning-token overhead of R1-distill models that this architecture's deterministic rules engine doesn't need. If real-world latency on your specific machine proves too slow for the intended decision-cycle frequency (relevant to Open Decision OD-5, daily vs intraday), the first fallback is `qwen2.5:3b` (faster, slightly less reliable structured output) before considering cloud providers — note the user's own request explicitly asked for a *v1* recommendation for this hardware, with cloud providers positioned as a future, opt-in upgrade path via the same `AIProviderPort`, not a requirement.

Model choice is itself just a `settings`/env value (`OLLAMA_MODEL`), so switching models to compare (e.g. via the Experiment Framework's `component_variants`, or simply changing the setting) requires no code change — consistent with requirement §7.

### 6.9 Architecture Review — What Else Changes Because of Local LLMs

Requested review of knock-on effects beyond the six numbered requirements:

1. **Docker Compose gains an `ollama` service.** `docker-compose.yml` adds an `ollama/ollama` container with a named volume for pulled model weights (several GB — don't let this live in an ephemeral container layer), and the backend service depends on it via `depends_on` + a healthcheck (`GET /api/tags`) rather than a fixed startup delay. On your specific hardware (no GPU), Ollama runs CPU-only automatically; no special Compose GPU reservation is needed (and none should be added, to avoid a confusing failure on a no-GPU host).
2. **First-run model pull is a setup step, not code.** `qwen2.5:7b` is a multi-GB download. `docs/setup.md` must document running `ollama pull qwen2.5:7b` (or a `docker compose exec ollama ollama pull ...` one-liner) as part of first-time setup, and the backend's `/ai/health` check should distinguish "Ollama unreachable" from "Ollama reachable but model not pulled" so the failure mode is diagnosable rather than a generic error.
3. **Scheduler concurrency must respect single-model throughput.** Because there's one shared local model and no GPU, concurrent decision cycles across many stocks will serialize (or badly thrash RAM/CPU) if the scheduler fires them all in parallel. The AI Decision Engine needs an internal concurrency limit (e.g. a semaphore sized to 1-2 concurrent inference calls) so the scheduler's stock-universe loop processes agents sequentially or in small batches rather than firing 50 parallel Ollama requests. This directly informs Open Decision OD-5 (daily vs intraday): daily cycles with a modest stock universe are comfortably within a CPU-only model's throughput; intraday cycles across a large watchlist may not be, and should be sized to measured tokens/sec on your actual machine before committing to a schedule.
4. **Timeouts need to be longer and configurable.** Cloud LLM calls typically return in 1-3s; a 7B CPU-only model can take much longer per call, especially for longer `DecisionContext` inputs. HTTP client timeouts to Ollama must be a generous, configurable setting (not a hardcoded 5s cloud-style timeout), and the degraded-mode fallback (§6.5) must trigger on timeout, not just connection failure.
5. **Health/observability needs an AI-specific view.** Beyond `GET /ai/health`, `logs` entries for AI calls should record `latency_ms` per inference (already in `AIResponse`) so you can see in the Settings/Dashboard if the local model is becoming a bottleneck over time, e.g. as the watchlist grows.
6. **README/setup docs need an explicit hardware expectations section.** Given your 12GB/no-GPU baseline, `docs/setup.md` should state realistic expectations (a full 6-agent decision cycle per stock may take tens of seconds on CPU-only hardware) up front, so this isn't discovered as a surprise mid-implementation. This also justifies documenting the `qwen2.5:3b` fallback (§6.8) as a "if it's too slow" escape hatch in the same doc.
7. **No change to the safety/reproducibility guarantees already designed** — §1.4 (never real trades), §1.5/§6.2 (AI never decides the trade), and §6.3 (reproducibility) were all written to be provider-agnostic already; switching the default provider to Ollama required adding metadata/versioning (§6.5-§6.7) but no rework of those guarantees.

## 7. Milestone Roadmap

Implementation proceeds in this order; each milestone is independently runnable/demoable.

1. **M0 — Scaffolding**: repo structure, Docker Compose (Postgres + backend + frontend), FastAPI health check, Alembic setup, CI lint/test skeleton.
2. **M1 — Core data model**: SQLAlchemy models + migrations for all tables, repositories, seed script for NSE stock universe.
3. **M2 — Market Data Service**: yfinance adapter first (no credentials needed), Upstox adapter behind feature flag, historical backfill + live refresh jobs.
4. **M3 — Technical Indicator Engine**: indicator registry + all listed indicators, computed against seeded historical data, indicator API endpoints.
5. **M4 — News Service**: RSS adapters, dedupe, sentiment scoring, news API + linkage to stocks.
6. **M5 — Portfolio & Paper Trading Engine**: portfolio bootstrap (₹10L), simulated broker, orders/trades, position tracking, analytics (Sharpe/drawdown/win rate).
7. **M6 — AI Decision Engine**: `AIProviderPort` + `OllamaProvider` (default) + stub `OpenAIProvider`/`AnthropicProvider`, `prompts/` directory + loader/versioning, all 6 agents (deterministic pipeline first with neutral-fallback agents, real Ollama wiring second), Head Trader orchestration, decision persistence (incl. `input_snapshot`/`rules_version`/`settings_snapshot`/`ai_provider`/per-agent `ai_metadata`) + `replay()` function (fast + full modes) + API, guardrail tests (`test_ai_never_decides_trade.py`), and a replay-reproducibility regression test. Docker Compose `ollama` service added in this milestone.
8. **M7 — Scheduler**: wire APScheduler jobs for all cycles, NSE market-hours/holiday calendar.
9. **M8 — Backtesting Engine**: virtual clock, replay pipeline, backtest API + result storage.
10. **M9 — Experiment Framework**: `ConfigResolver` seam retrofitted into indicators/agents/risk config, `experiments`/`experiment_runs`/`shadow_portfolios` tables + migrations, experiment CRUD + backtest-under-experiment API, shadow-live scheduler integration, `/experiments/compare` endpoint. (Introduced after M8 because it depends on both the AI engine and backtesting engine already existing to wrap.)
11. **M10 — Notifications**: log adapter first, email/Telegram adapters second.
12. **M11 — Frontend**: pages in order — Dashboard, Portfolio, Stocks, Watchlist, Trade History, AI Decisions, News, Backtesting (with experiment comparison view), Settings; TradingView chart integration.
13. **M12 — Hardening**: auth (per OD-2), guardrail tests (incl. asserting shadow portfolios can never write to production portfolio rows), load/perf pass on indicator computation, documentation pass (`docs/`).

We will tackle these one at a time, confirming scope before each, per your "milestones not everything at once" instruction.

## 8. Documentation Plan

`docs/architecture.md`, `docs/database.md`, `docs/api.md`, `docs/setup.md` will be written/updated incrementally as each milestone lands, not all upfront — so they stay accurate rather than aspirational. Each module also gets a short docstring-level README in its package explaining its port/adapter boundary.

## 9. Coding Standards Applied

- SOLID: single-responsibility services, interfaces for every external dependency (DIP), registries for open extension (OCP) of indicators/agents.
- DRY: shared numeric/date utilities in `domain/value_objects`; no copy-pasted indicator math.
- KISS: deterministic Head Trader logic instead of chained opaque LLM calls; simple in-process event bus instead of a message broker.
- DI: constructor injection everywhere, wired via FastAPI `Depends()`.
- Config over hardcoding: capital, schedules, risk thresholds, indicator params, weighting, AI provider/model choice — all in `settings` table / `.env`, with sane defaults.
- Provider independence: zero business-logic or orchestration code imports a vendor LLM SDK directly (§6.5); the same principle already applied to market-data/news providers now extends to AI.

## 10. Open Decisions Needing Your Input

~~OD-1 — LLM provider~~ **Resolved**: local Ollama (`qwen2.5:7b`) is the default, mandatory-offline AI runtime, per this update (§6.5-§6.8). OpenAI/Anthropic remain future, opt-in, disabled-by-default adapters behind the same `AIProviderPort`.

1. **OD-2 — Auth / multi-user**: Is this single-user (just you) or should it support multiple users each with their own paper portfolio/watchlist? This affects whether `users`/auth middleware is built in M0 or deferred. Recommendation: single-user for v1 (skip auth complexity), schema already has nullable `user_id` FKs so multi-user can be added later without migration pain.
2. **OD-3 — Upstox API access**: Do you already have an Upstox developer account/API key, or should the system launch with yfinance as primary and Upstox added later? Upstox requires app registration + daily access token refresh even for free tier. Recommendation: start with yfinance as primary (zero setup), add Upstox as an upgrade path.
3. **OD-4 — Deployment target**: Local Docker Compose only, or do you want this deployed somewhere (a VPS, Render, Railway free tier, etc.)? Affects whether we need CI/CD pipeline work in the roadmap, and — now relevant for local LLMs — whether the deployment target even has enough RAM/CPU to run Ollama at all (a free-tier cloud VM likely does not; if you deploy remotely, the AI Decision Engine may need to stay local/on-prem while the rest of the app deploys elsewhere, or you'd switch `AI_PROVIDER` to a cloud option for that environment only).
4. **OD-5 — Intraday vs daily**: Do you want intraday (e.g. 15-min candle) decision cycles, or is end-of-day analysis sufficient for v1? This now also depends on measured local-model throughput (§6.9 point 3) — recommend confirming actual tokens/sec on your machine before committing to an intraday schedule. Recommendation: daily cycle for v1 (simpler, matches free-data-source rate limits and known-comfortable local-LLM throughput), intraday as a later milestone once real latency is measured.
5. **OD-6 — New: model already installed?** Do you already have Ollama installed with a model pulled, or should M6's setup steps include first-time Ollama install instructions for your OS? If you'd like, I can verify `qwen2.5:7b` performance on your exact machine early (a small benchmark script) before we commit the schedule design in OD-5.

I'll proceed with the stated recommendations as defaults unless you tell me otherwise — they're all reversible/configurable, not architectural dead-ends.
