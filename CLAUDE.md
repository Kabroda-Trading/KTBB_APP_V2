# CLAUDE.md

Guidance for Claude Code in this repo (kabroda.com). Rewritten 2026-12-05 after the site strip; the earlier 290-line
version described systems that are gone (Traveler, V2 Crown, Gravity Map, Alt Matrix, CME). Every removed file is
recoverable from git tag `archive/pre-strip-2026-12-05`.

## What the site is (Andy, 2026-12-05)
kabroda.com runs three things, no more:
1. **Core Switch:** the long-term BTC track, fully automated. Each day it's either 1× long BTCUSDT perp on Bitunix
   (UP: yesterday's daily close above the 50-day average) or flat. Files: `core_switch_signal.py` (rule),
   `core_switch_market.py` (daily candles), `core_switch_executor.py` (Bitunix calls), `core_switch_engine.py`
   (daily loop, one `CoreSwitchDay` row per account per UTC day). Spec of record:
   `Kabroda AI Brain/ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md`.
2. **MetaSignals alerts:** Raspberry Pi (`scripts/raspberry_pi_alert_forwarder.py`, runs on the Pi, not here) →
   `POST /api/metasignals/alert` → triage (`metasignals_triage.py`) → paper desk (`metasignals_paper_engine.py`,
   `metasignals_watcher.py`, `metasignals_radar.py`). Paper only; never touches real capital. Spec:
   `METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md` and the `CC_WORK_ORDER_METASIGNALS_*.md` files.
3. **KB Alerts** (Andy, 2026-12-05, reversing the same day's "no alert receiver here"): TradingView alerts (Webhook URL
   `https://<site>/api/kb/alerts/in/<KB_ALERTS_TOKEN>`) -> saved `KbAlert` row -> one Telegram message (background) ->
   admin page `/alerts` with a tap-for-details card per setup. Code: `kb_alerts.py` (setup cards, parsing), routes in
   `main.py`, `templates/kb_alerts.html`; cards for other alert types come from the optional `kb_alert_cards.json`
   (written by Andy's other project; a bad entry is skipped). Short-term trading itself stays in TradingView; the site only collects and
   explains the alerts. TradingView needs an answer within 3 s, so the route saves and answers before the phone message.

Plumbing they share: login/users (`auth.py`), accounts + API keys + DRY_RUN/LIVE + kill switches
(`executor_accounts.py`, `executor_control.py`, `executor_crypto.py`, `executor_bitunix_client.py`,
`executor_sizing.py`), email/Telegram (`notify.py`), Bitunix public candles (`market_data.py`), the Brain's read-only
API (`brain_readonly_api.py`, `GET /api/brain/v1/*`). The execution-side files still carry code for the old systems;
cleaning them up is a planned later pass (Andy, 2026-12-05).

## Rules
- **Nothing deploys without Andy's explicit go** (Render manual deploy). Work on a branch, with tests. Process:
  `Kabroda AI Brain/kabroda_org/80_engineering/SITE_BRIDGE.md`.
- No CME and no other systems here unless Andy rules otherwise.
- Never enter or print credentials. API keys are entered by the account owner on the site.

## Run and test
```bash
pip install -r requirements.txt
python -m uvicorn main:app --port 8000      # run from the repo root (templates path is relative)
python -m pytest -q                          # 485 tests as of 2026-12-05
```
Pages: `/login`, `/alerts` (admin, KB Alerts), `/admin/executor` (ACCOUNTS & CORE SWITCH), `/admin/metasignals` (admin), `/account`, `/admin`.
`/` sends admins to the MetaSignals desk and everyone else to the accounts page.

## Environment variables
`DATABASE_URL` (default sqlite; prod Postgres), `SESSION_SECRET`, `PUBLIC_BASE_URL`, `ADMIN_EMAIL`/`ADMIN_PASSWORD`
(bootstrap admin), `EXECUTOR_CREDENTIAL_KEY` (Fernet key for stored exchange keys; required for credentials),
`BRAIN_READONLY_API_KEY`, `KB_ALERTS_TOKEN` (KB Alerts webhook secret; optional `KB_ALERTS_TELEGRAM=0` to stop phone
messages, `KB_ALERTS_TELEGRAM_CHAT_ID` to send them somewhere other than `TELEGRAM_CHAT_ID`), `METASIGNALS_SECRET_KEY` (or `METASIGNALS_INGEST_SECRET`),
`METASIGNALS_MAX_CONCURRENT_POSITIONS`, `SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASS`/`SMTP_DEST`,
`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`, `RENDER_GIT_COMMIT` (set by Render). `ANTHROPIC_API_KEY` is no longer read.

## Background tasks
Started in `lifespan()` in `main.py`: the Core Switch daily loop and the MetaSignals watch loop. Nothing else.

## Database
- No migration framework. `init_db()` runs `create_all` plus raw `ALTER TABLE` patches in `try/except`; add new
  columns the same way.
- **Never remove a column from a kept model.** A column defined `nullable=False, default=...` has no database
  default; once the ORM stops supplying it, every insert fails (this broke account creation in production on
  2026-09-07). Remove only whole unused models.
- Tables of removed systems are no longer defined in `database.py`, but they're never dropped; their rows stay in
  the production database as the record.

## Public endpoints (no login)
`/health`, `/sw.js`, `GET /api/metasignals/snapshot`, `GET /api/metasignals/audit` (paper-desk data only). The
MetaSignals ingest routes need the `X-Kabroda-Secret` header. `POST /api/kb/alerts/in/<token>` needs the KB Alerts token in
the path (TradingView can't send headers); fails closed when unset. The Brain API needs `X-API-Key`. Don't add account
or user data to any public response.

## Reading DeepSeek/Antigravity's history
Transcripts: `C:\Users\Shadow\.gemini\antigravity\brain\<conversationId>\.system_generated\logs\transcript_full.jsonl`;
find the conversation via `C:\Users\Shadow\Workspace\claude-antigravity-bridge\state\registry.json`
(`workspacePaths`). They're large and noisy, so give a subagent a narrow brief.

## Cross-Agent Handoff
This project uses AGENT_LOG.md for asynchronous handoff notes between Claude Code and DeepSeek/Antigravity. Read it
before starting work; append entries, never edit past ones. Full convention: ~/.claude/CLAUDE.md (global).
