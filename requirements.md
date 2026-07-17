# Requirements — AI Indian Stock Market Paper Trading Platform

## 1. Purpose

An AI-powered platform that continuously analyzes NSE-listed stocks and performs **simulated (paper) trading** with virtual capital. No real orders are ever placed with any broker. The system must produce auditable, explainable AI trading decisions, track a virtual portfolio, and expose everything through a dashboard.

## 2. Non-Goals

- No real money, no real broker order execution, no real order routing.
- No paid data or paid AI APIs required to run the core system. AI reasoning runs on a **local LLM via Ollama by default** (OD-1 resolved — see `design.md` §6.5). The application must run with zero paid AI dependency and function fully offline except for market/news data fetches.
- No multi-tenant SaaS billing, no mobile app (web dashboard only) for v1.

## 3. Functional Requirements (EARS format)

### 3.1 Market Data

- WHEN the scheduler triggers a market-data refresh, THE SYSTEM SHALL fetch live/latest prices for all watchlisted and portfolio-held stocks from the configured data provider.
- WHEN the primary data provider (Upstox API) is unavailable or unauthenticated, THE SYSTEM SHALL fall back to Yahoo Finance (yfinance) automatically without manual intervention.
- WHEN historical price data for a stock is requested and not present locally, THE SYSTEM SHALL backfill it from the data provider and persist it.
- THE SYSTEM SHALL store OHLCV data at daily granularity at minimum, with intraday granularity as a configurable option.

### 3.2 News & Sentiment

- WHEN the scheduler triggers a news refresh, THE SYSTEM SHALL pull articles from Google News RSS, Moneycontrol RSS, Economic Times RSS, and Livemint RSS for tracked stocks/sectors.
- THE SYSTEM SHALL deduplicate news articles across sources by URL/title similarity.
- THE SYSTEM SHALL attach a sentiment score and relevance score to each news item per stock.

### 3.3 Technical Indicators

- THE SYSTEM SHALL compute RSI, MACD, EMA, SMA, VWAP, ATR, ADX, Bollinger Bands, Supertrend, Ichimoku, Volume Profile, OBV, and Stochastic RSI for any stock with sufficient historical data.
- THE SYSTEM SHALL allow new indicators to be added without modifying existing indicator code (plugin/registry pattern).
- WHEN new price data arrives for a stock, THE SYSTEM SHALL recompute and persist affected indicators.

### 3.4 AI Decision Engine

- THE SYSTEM SHALL produce a trading decision only through a multi-agent pipeline: Market Analyst, News Analyst, Fundamental Analyst, Risk Manager, Portfolio Manager, and Head Trader.
- EACH analyst agent SHALL produce a structured report (not just free text) containing at minimum: stance, confidence, key signals, and reasoning.
- THE Head Trader agent SHALL combine all analyst reports and RISK/PORTFOLIO constraints into one final decision containing: action (BUY/SELL/HOLD), confidence, reasons, risk assessment, suggested allocation, stop loss, target, and expected holding period.
- THE SYSTEM SHALL persist every agent report and the final decision, linked together, for audit and later analysis.
- IF the Risk Manager or Portfolio Manager flags a hard constraint violation (e.g., exceeds max position size, insufficient cash), THEN THE Head Trader decision SHALL be forced to HOLD or reduced allocation regardless of analyst sentiment.
- THE SYSTEM SHALL access all LLM inference exclusively through an `AIProviderPort` abstraction. No module outside the `infrastructure/ai_providers/` layer SHALL import a vendor-specific LLM SDK or call a vendor-specific LLM HTTP API directly.
- THE SYSTEM SHALL run with a single local Ollama model shared across all six agents. Each agent SHALL be distinguished only by its system prompt and structured output schema, not by a distinct model.
- THE SYSTEM SHALL NEVER allow the LLM/AI provider to directly determine whether a paper trade executes. The final BUY/SELL/HOLD action SHALL be produced by deterministic rule logic (§6.2 of `design.md`) that consumes AI analyst output as one structured input among several, gated by deterministic Risk Manager and Portfolio Manager checks.
- THE SYSTEM SHALL support switching the AI provider (Ollama, OpenAI, Anthropic) via configuration only (`AI_PROVIDER` setting/env var), requiring no source code changes.
- THE SYSTEM SHALL persist, for every AI-generated agent report: `model_name`, `model_version`, `prompt_name`, `prompt_version`, `temperature`, and `inference_timestamp`, in addition to the structured report content.
- THE SYSTEM SHALL store every agent's prompt as a version-controlled file under `prompts/`, separate from application code, editable without a code deployment.
- WHEN replay mode is used to reproduce a historical decision, THE SYSTEM SHALL reconstruct the exact prompt version, model metadata, rules version, settings snapshot, and input snapshot that produced the original decision, per the Reproducibility & Explainability requirement in §4.

### 3.5 Paper Trading Engine

- THE SYSTEM SHALL initialize each portfolio with ₹10,00,000 virtual cash.
- WHEN an AI decision results in BUY or SELL and passes risk checks, THE SYSTEM SHALL create a simulated order, simulate fill using latest market price (+ configurable slippage/fee model), and update cash/positions atomically.
- THE SYSTEM SHALL never call any real broker order-placement API.
- THE SYSTEM SHALL maintain average buy price, realized P&L, unrealized P&L per position.
- THE SYSTEM SHALL compute portfolio-level metrics: win rate, max drawdown, Sharpe ratio, sector allocation, and instrument allocation.

### 3.6 Backtesting

- THE SYSTEM SHALL allow replaying the AI decision pipeline and paper trading engine over historical date ranges without affecting the live paper portfolio.
- THE SYSTEM SHALL persist backtest runs with parameters, resulting trades, and performance metrics for comparison.

### 3.7 Scheduler & Notifications

- THE SYSTEM SHALL run market data refresh, news refresh, indicator recompute, and AI decision cycles on independently configurable schedules.
- THE SYSTEM SHALL respect NSE market hours and holidays when scheduling live-market-dependent jobs.
- WHEN a trade is executed or a high-confidence decision is produced, THE SYSTEM SHALL emit a notification (initially: in-app/log; email/Telegram as pluggable adapters).

### 3.8 Experiment Framework

- THE SYSTEM SHALL allow defining named experiments, each with a unique ID/key, that override specific parameters (e.g. indicator periods, ATR multiplier, analyst weights) or swap specific component implementations (e.g. an alternate Market Analyst) without modifying production defaults.
- IF no experiment is specified, THEN THE SYSTEM SHALL behave identically to current production defaults — experiments must be strictly additive/opt-in, never a required code path.
- WHEN a backtest is run, THE SYSTEM SHALL record which experiment (if any) produced its trades and metrics, defaulting to "baseline" when none is specified.
- THE SYSTEM SHALL support running an experiment in "shadow live" mode: producing real-time AI decisions and simulated trades against a dedicated per-experiment paper portfolio, without ever reading from or writing to the production portfolio, cash balance, or positions.
- THE SYSTEM SHALL allow comparing performance metrics (Sharpe ratio, max drawdown, win rate, CAGR) across two or more experiments and the production baseline side by side.
- THE SYSTEM SHALL NEVER automatically promote an experiment's parameters or code variant into production; adopting an experiment's findings requires an explicit, separate settings change by a user.
- Every AI decision and backtest produced under an experiment SHALL remain fully reproducible per §Non-Functional Requirements (Reproducibility & Explainability) — i.e. its resolved parameters and variant selections must be snapshotted, not just its experiment ID.

### 3.9 Dashboard API

- THE SYSTEM SHALL expose REST endpoints sufficient to power: Dashboard, Portfolio, Stocks, Watchlist, Trade History, AI Decisions, News, Backtesting, and Settings pages.
- THE SYSTEM SHALL version its API (`/api/v1/...`).

## 4. Non-Functional Requirements

- **Maintainability**: every module isolated behind an interface (port); adapters swappable without touching business logic.
- **Configurability**: capital amount, schedules, risk limits, indicator parameters, and data-source priority must be configurable via settings, not hardcoded.
- **Auditability**: every AI decision and trade must be traceable to the inputs that produced it.
- **Reproducibility & Explainability**: every decision made by the platform must be reproducible from historical data and explainable through stored inputs, rules, and AI reasoning. Concretely: given a decision's persisted inputs (price/indicator snapshot, news/sentiment snapshot, fundamentals snapshot, portfolio/risk state at decision time), the deterministic scoring rules (`rules_version`, `settings_snapshot`), and — for the AI-generated portion — the exact `model_name`, `model_version`, `prompt_name`, `prompt_version`, and `temperature` used, re-running the pipeline in replay mode must yield the same action, confidence, and risk gates. The stored `agent_reports` and reasoning text explain *why*, not just *what*. Because LLM sampling is inherently probabilistic even at fixed settings, exact reasoning-text reproduction is best-effort (mitigated by low/zero temperature and a fixed seed where the provider supports it — see `design.md` §6.5); the *decision* (action/confidence/risk/allocation) remains exactly reproducible because it never depends on live-regenerated LLM text, only on the originally stored analyst outputs and deterministic rules.
- **Testability**: services depend on abstractions (repositories, providers) so unit tests can substitute fakes.
- **No real trading**: enforced at the architecture level — there must be no code path capable of reaching a real broker order endpoint.

## 5. Open Decisions Requiring User Input

OD-1 (LLM provider) is now **resolved**: local Ollama is the default, mandatory-offline AI runtime (see `design.md` §6.5). Remaining open decisions are tracked in `design.md` §10 (auth/multi-user model, deployment target, Upstox credential availability, intraday vs daily cycles).
