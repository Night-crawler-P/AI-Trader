# AI Indian Stock Market Paper Trading Platform

This repository is being built from `design.md` + `requirements.md` (Milestones M0 → M1 → ...).

## Quick start (after M0)

1. Ensure Docker is installed.
2. Copy env:
   - `cp .env.example .env` (or create manually on Windows)
3. Start services:
   - `docker compose up -d`
4. Verify:
   - Backend health at `http://localhost:8000/api/v1/health`

> Note: M0 scaffolding is created progressively. If some endpoints/build steps are not available yet, re-run after the next milestone merge.

