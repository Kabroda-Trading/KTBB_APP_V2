# database.py
from sqlalchemy import create_engine, Column, Integer, String, Float, Boolean, DateTime, Text, text
from sqlalchemy.orm import declarative_base, sessionmaker
import datetime
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./kabroda.db")

# Render sets postgresql:// — SQLAlchemy needs postgresql+psycopg:// for psycopg3
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def init_db():
    Base.metadata.create_all(bind=engine)

    # 2026-12-05 site strip (Andy: "take everything out except the meta signal
    # alerts"): only migrations for the tables the site still uses are kept.
    # Tables of removed systems are no longer defined here, but nothing is
    # dropped -- their rows stay in the database as the record. The full
    # history is at git tag archive/pre-strip-2026-12-05.


    # --- ONE-TIME DATA FIX (idempotent -- matches nothing once corrected) ---
    # 2026-09-05: executor_accounts.margin_mode's default was "ISOLATED"
    # for a short window before being corrected to "ISOLATION" (Bitunix's
    # actual API vocabulary). Andy's real account row was created during
    # that window and needs its stored value corrected, not just new rows
    # going forward -- see the column's own comment for why the string
    # must match exactly.
    try:
        with engine.begin() as conn:
            conn.execute(text("UPDATE executor_accounts SET margin_mode = 'ISOLATION' WHERE margin_mode = 'ISOLATED'"))
    except Exception:
        pass

    # --- USERS TABLE MIGRATIONS (first_name/last_name added in M2 build) ---
    for _col in ["first_name VARCHAR", "last_name VARCHAR"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {_col}"))
        except Exception:
            pass

    # 2026-09-07 stagnant-sweep fix: is_admin/operator_flex were added to
    # the UserModel class directly with no corresponding ALTER TABLE
    # entry, violating this file's own documented convention ("Schema
    # changes are raw ALTER TABLE statements wrapped in try/except inside
    # init_db()"). Only worked on databases created fresh (via
    # Base.metadata.create_all()) AFTER these columns already existed on
    # the class -- any older/existing database (confirmed: this repo's
    # own local dev kabroda.db) crashes on the first admin-gated request
    # with "no such column: users.is_admin". Postgres-safe: BOOLEAN
    # DEFAULT FALSE, never 0/1.
    for _col in ["is_admin BOOLEAN DEFAULT FALSE", "operator_flex BOOLEAN DEFAULT FALSE"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {_col}"))
        except Exception:
            pass

    # 2026-09-07, URGENT same-day fix: removing max_margin_pct_of_balance
    # from the ExecutorAccount CLASS (Andy's explicit call, stagnant sweep
    # item 6) without ALSO dropping the real column broke EVERY new
    # account creation in production. Root cause: this column's original
    # definition was `Column(Float, nullable=False, default=0.80)` --
    # `default=` is a Python/ORM-side value SQLAlchemy fills in at INSERT
    # time, NOT a database-level DEFAULT clause (that requires
    # `server_default=`, never set here). So the real Postgres column has
    # always been NOT NULL with NO database default. As long as the
    # column stayed on the class, every INSERT went through the ORM and
    # always supplied 0.80 automatically -- the instant the column was
    # removed from the class, the ORM stopped supplying ANYTHING for it,
    # and every new row violated the NOT NULL constraint (a hard
    # IntegrityError on every single account-creation attempt, live,
    # caught the same day by Andy/Dawson's own attempts). This is the
    # first DROP in this codebase's migration history -- same raw-SQL-in-
    # try/except pattern as every ADD above, just the opposite direction,
    # which fully honors Andy's original "drop it" decision instead of
    # leaving an orphaned, now-broken column behind.
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE executor_accounts DROP COLUMN max_margin_pct_of_balance"))
    except Exception:
        pass

    # Phase 2 (2026-09-15, CC_WORK_ORDER_PHASE2.md step 1) -- per-account
    # gate/management profile columns. See ExecutorAccount's own comment
    # above for why these are nullable with a code-side (not DB-level)
    # default.
    for _col in ["gate_profile VARCHAR", "mgmt_profile VARCHAR"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_accounts ADD COLUMN {_col}"))
        except Exception:
            pass

    # CME Micro Futures via Tradovate (2026-11-04) -- additive ExecutorAccount
    # columns, same nullable/code-side-default pattern as gate_profile/
    # mgmt_profile above. See ExecutorAccount's own comment block for why.
    for _col in [
        "market_type VARCHAR", "account_category VARCHAR",
        "trailing_drawdown_limit_usd FLOAT", "high_water_mark_usd FLOAT",
        "tradovate_account_id INTEGER", "tradovate_account_name VARCHAR",
        "tradovate_is_demo BOOLEAN",
        "execution_provider VARCHAR", "crosstrade_account_id VARCHAR",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_accounts ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- NOTIFICATION_PREFERENCES.notify_email_enabled (2026-11-12,
    # Andy's own ask) -- added to an already-deployed table, unlike the
    # three original notify_fill/breakeven/exit columns (which shipped
    # with the table itself, no ALTER TABLE needed at the time). See the
    # NotificationPreference class's own docstring for the full reasoning. ---
    for _col in ["notify_email_enabled BOOLEAN DEFAULT TRUE"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE notification_preferences ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- EXECUTOR STAGE 2 MIGRATIONS (2026-09-05 -- live tiny-order
    # mechanism test; see ExecutorGlobalConfig/ExecutorOrder/
    # ExecutorAuditLog's own comments for what each column is) ---
    for _col in [
        "live_orders_enabled BOOLEAN DEFAULT FALSE", "live_orders_enabled_at TIMESTAMP",
        "live_orders_enabled_by VARCHAR", "live_orders_enabled_reason VARCHAR",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_global_config ADD COLUMN {_col}"))
        except Exception:
            pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE executor_audit_log ADD COLUMN executor_mechanism_test_id INTEGER"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE executor_audit_log ADD COLUMN traveler_plan_id INTEGER"))
    except Exception:
        pass

    # --- ONE-TIME BACKFILL: MetaSignalsPaperAccount bankroll raised
    # $500 -> $1,000 (2026-10-13, Andy directive + Study 4 whitelist
    # rewrite). The real production singleton row was already created
    # (by get_or_init_paper_account(), the first time a webhook came in)
    # BEFORE this change -- the ORM column default above only governs
    # brand-new rows, so the already-existing row needs an explicit
    # one-time UPDATE, same pattern as every other one-time fix in this
    # function. Guarded to ONLY touch a row still at the pristine
    # $500.00 starting state (confirmed via the live /api/metasignals/
    # snapshot endpoint before writing this: total_trades=0, cash_
    # balance=500.0, as of this change) -- if real paper trading has
    # already moved the balance away from $500 by the time this runs
    # anywhere else, this must NOT clobber that real (paper) P&L
    # history with a blind overwrite. ---
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE metasignals_paper_accounts SET starting_balance = 1000.0, cash_balance = 1000.0, equity = 1000.0 "
                "WHERE name = 'DEFAULT_PAPER_DESK' AND starting_balance = 500.0 AND cash_balance = 500.0 AND total_trades = 0"
            ))
    except Exception:
        pass

    # --- ONE-TIME SCHEMA HARDENING: one open MetaSignals position per symbol ---
    # 2026-10-16, CC_WORK_ORDER_METASIGNALS_DEDUP_AND_DESK_ALIGNMENT.md. Real
    # production incident, independently verified against the live /api/
    # metasignals/audit + /api/metasignals/snapshot endpoints (not taken on
    # the work order's word): two LINKUSDT plans approved 43ms apart both
    # opened live paper orders, doubling committed risk. The relayed fix's
    # own per-symbol SELECT check in metasignals_triage.evaluate_alert()
    # (added below this same change) CANNOT close that race by itself --
    # several awaited network calls (candle/funding fetches) sit between
    # that SELECT and the eventual order commit, so two near-simultaneous
    # webhooks (exactly what happened) both pass the SELECT before either
    # one's order is visible to the other's query (separate per-request
    # sessions, each committing only once at the very end -- confirmed via
    # get_db()'s own shape). A partial unique index is the actual fix: it
    # makes a second concurrent commit for the same symbol fail at the DB
    # layer regardless of timing or how many worker processes are running,
    # which main.py's ingest handler catches and turns into a clean
    # VETO_ALREADY_OPEN_POSITION response instead of a 500.
    #
    # Will fail harmlessly (caught below, logged, skipped) for as long as
    # more than one open order for the same symbol already exists in the
    # table -- true on production until the admin POST /api/metasignals/
    # orders/<id>/cancel endpoint is used once to void the real duplicate
    # LINK order. That route re-runs init_db() itself right after voiding,
    # so this index gets created in that same request -- no separate
    # deploy or restart needed.
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_metasignals_paper_orders_open_symbol "
                "ON metasignals_paper_orders (symbol) "
                "WHERE state IN ('OPEN', 'HALF_CLOSED_BE', 'PENDING_LIMIT')"
            ))
    except Exception as e:
        print(f">>> METASIGNALS: per-symbol open-order unique index not created yet "
              f"(expected until any existing same-symbol duplicate is cancelled): {e}")


# ---------------------------------------------------------
# EXISTING USER MODEL
# ---------------------------------------------------------
class UserModel(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    username = Column(String)
    first_name = Column(String)
    last_name = Column(String)
    tradingview_id = Column(String)
    tier = Column(String, nullable=False, default="basic")
    session_tz = Column(String, nullable=False, default="UTC")
    
    stripe_customer_id = Column(String)
    stripe_subscription_id = Column(String)
    stripe_price_id = Column(String)
    subscription_status = Column(String, default="inactive")
    
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    
    is_admin = Column(Boolean, default=False)
    operator_flex = Column(Boolean, default=False)




class NotificationPreference(Base):
    """One row per UserModel -- Telegram push build (2026-11-xx). A
    deliberate deviation from AltMatrixConfig/CMEConfig's own account_id-
    scoped shape: a Telegram chat ID and category preferences are facts
    about the PERSON, not any one trading account (one owner's two
    accounts would otherwise need the same chat ID entered twice, with
    real drift risk). First user-scoped (not account-scoped) config table
    in this codebase -- lazy-created on first POST to
    /api/account/notification-preferences, same idiom CMEConfig already
    uses, just keyed by user_id instead of account_id.

    No "problem" (unprotected position / order failed / canceled) column
    on purpose -- that category is always-on whenever telegram_chat_id is
    set, no opt-out, since those are urgent risk alerts, not routine
    noise a trader should be able to silently mute.

    New table -- picked up by Base.metadata.create_all() on deploy. No
    ALTER TABLE needed.

    notify_email_enabled (2026-11-12, Andy's own ask) -- the EMAIL
    counterpart to notify_fill/breakeven/exit above, but a single master
    switch rather than three: Andy's own framing was "I don't really need
    the email... that's why we built the [Telegram] bot," i.e. turn off
    ALL routine trade-flow email for himself, not pick apart which kind.
    Added to an already-deployed table -- DOES need the ALTER TABLE
    pattern below, unlike the three original columns above."""
    __tablename__ = "notification_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, unique=True, index=True)  # users.id
    telegram_chat_id = Column(String, nullable=True)
    notify_fill = Column(Boolean, nullable=False, default=True)
    notify_breakeven = Column(Boolean, nullable=False, default=True)
    notify_email_enabled = Column(Boolean, nullable=False, default=True)   # master switch for ROUTINE (non-"problem") trade-flow email -- see notify.send_account_email()'s own category param
    notify_exit = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




# ---------------------------------------------------------
# EXECUTOR BOT (Stage 1, DRY-RUN only) -- Andy's request, design settled
# over a multi-day conversation with DeepSeek (Kabroda AI Brain repo
# AGENT_LOG.md, 2026-09-04). Converts an already-decided TradePlan FILLED
# row into a real exchange order on Bitunix futures. "Bot = hands, brain
# stays in Kabroda" -- these tables never feed a decision back into
# TradePlan/decision_engine.py, they only record what the executor did
# (or, in Stage 1, would have done) in response to a decision already
# made elsewhere. No ForeignKey() objects used here -- matching this
# file's own established convention (every other *_id column in this
# file is a plain Integer with a comment, not a real FK constraint).
# ---------------------------------------------------------
class ExecutorAccount(Base):
    """One row per real trading account (Andy's own Bitunix account is
    row 1; a second trader's account can be added the same way -- multi-
    account support from day one, not bolted on later). Credentials are
    stored ENCRYPTED (executor_crypto.py's Fernet helper) -- plaintext
    values never touch this table or any log."""
    __tablename__ = "executor_accounts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=False)   # users.id, owner
    label = Column(String, nullable=False)                   # e.g. "andy_bitunix_main"
    exchange = Column(String, nullable=False, default="bitunix")
    mode = Column(String, nullable=False, default="DRY_RUN")  # DRY_RUN | PAPER | LIVE

    api_key_encrypted = Column(Text, nullable=True)
    api_secret_encrypted = Column(Text, nullable=True)
    credential_set_at = Column(DateTime, nullable=True)
    credential_set_by = Column(String, nullable=True)         # admin/owner email

    is_active = Column(Boolean, nullable=False, default=True)
    kill_switch_engaged = Column(Boolean, nullable=False, default=False)
    kill_switch_engaged_at = Column(DateTime, nullable=True)
    kill_switch_engaged_by = Column(String, nullable=True)
    kill_switch_reason = Column(String, nullable=True)

    # "ISOLATION", not "ISOLATED" -- matches Bitunix's own real API
    # vocabulary EXACTLY (their get_leverage_and_margin_mode endpoint's
    # marginMode field returns "ISOLATION"|"CROSS", confirmed against a
    # real account response 2026-09-05). A mismatched string here would
    # make executor_plan_builder.py's real-vs-configured margin-mode
    # check falsely reject every real trade.
    margin_mode = Column(String, nullable=False, default="ISOLATION")
    leverage_baseline = Column(Integer, nullable=False, default=10)
    # Phase 2 (2026-09-15, CC_WORK_ORDER_PHASE2.md step 1): per-account
    # strategy profile -- which D1 gate and D3 management run for this
    # account's real orders. Nullable with a code-side default (see
    # executor_accounts.set_account_profile()'s docstring) rather than a
    # DB-level default, matching this file's own documented lesson from
    # the max_margin_pct_of_balance incident above (a nullable column with
    # no DB default is safe for existing rows; the ORM/call sites treat
    # None as GATE_V2/MGMT_SPLIT explicitly rather than relying on a
    # database default to paper over it). Read AT ORDER TIME
    # (executor_plan_builder.py), not just at go-live -- same pattern as
    # ExecutorSizingPolicy. Existing accounts are unaffected until this is
    # explicitly set: None reads as today's exact v2 behavior.
    gate_profile = Column(String, nullable=True)   # GATE_V2 (default) | GATE_TRAVELER
    mgmt_profile = Column(String, nullable=True)   # MGMT_SPLIT (default) | MGMT_E1_STACK
    # max_margin_pct_of_balance removed 2026-09-07 (stagnant sweep item 6,
    # Andy's explicit call): no route anywhere ever let anyone set it, and
    # no consumer in the real margin/liquidation-safety path ever read it
    # -- it just sat at its hardcoded 0.80 default forever, display-only
    # in the accounts API response and not even rendered in the admin UI.
    # Dropped rather than wired into a real check -- if a real margin-
    # usage cap is wanted later, it can be added fresh alongside an actual
    # UI control and a real consumer, not resurrected from here. Any
    # existing database keeps the orphaned column physically (this
    # codebase has no DROP COLUMN migration precedent, and an unused
    # extra column is harmless) -- this just stops the ORM from ever
    # reading/writing it again.
    # Stage 1 placeholder -- there is no real balance query yet (no
    # exchange calls at all in Stage 1). Admin-edited so the leverage-
    # reduction math (executor_sizing.suggest_leverage()) can be built
    # and tested end to end now rather than deferred to Stage 2.
    assumed_balance_usd = Column(Float, nullable=True)

    # 2026-11-04 (CME Micro Futures via Tradovate, CC_INTERFACE.md Brain repo
    # §8C) -- additive-only columns on the shared account table, same pattern
    # as gate_profile/mgmt_profile above. `exchange` already accepts any
    # string (no validation tuple exists for it) so "tradovate" needs no
    # schema change there. NOT a new gate_profile/mgmt_profile value -- CME,
    # like Alt Matrix before it, stays fully outside that mechanism and gets
    # its own CMEConfig table instead (see that class's own docstring).
    market_type = Column(String, nullable=True, default="CRYPTO_PERP")   # CRYPTO_PERP (default) | CME_FUTURES
    account_category = Column(String, nullable=True, default="PERSONAL")  # PERSONAL | PROP_EVALUATION | PROP_FUNDED
    # VESTIGIAL as of 2026-11-12 -- cme_risk.py no longer reads this column at
    # all (see that file's own header for the real bug this fix closed: the
    # only admin UI that ever existed for "trailing DD" wrote to CMEConfig.
    # trailing_dd_limit_usd, a different column entirely, so this one could
    # never actually be set by anyone). Left in place per this file's own
    # "no migration framework, leave the column" convention, not dropped.
    trailing_drawdown_limit_usd = Column(Float, nullable=True)   # Apex-style trailing DD floor, e.g. 2000.0 -- UNUSED, see comment above
    high_water_mark_usd = Column(Float, nullable=True)           # running peak equity, cme_risk.py's own write path
    tradovate_account_id = Column(Integer, nullable=True)
    tradovate_account_name = Column(String, nullable=True)       # e.g. "APEX6918900000001" -- not a secret, stored plain
    # 2026-11-04 -- found while setting up the first real Tradovate account
    # (MFFU, an evaluation account that trades against Tradovate's demo
    # gateway, not live): cme_executor._client_for() hardcoded is_demo=False
    # on every real order placement, with no account-level way to say
    # otherwise. The diagnostic test-connection/tradovate-accounts routes
    # already had an ad-hoc ?demo= query override, but the real trading path
    # had nothing. This column is the actual, durable answer; the query
    # override still works for one-off diagnostics and takes precedence when
    # explicitly passed.
    tradovate_is_demo = Column(Boolean, nullable=True)
    # 2026-11-04 -- added once a real evaluation account (MFFU) confirmed
    # Tradovate's own documented restriction: unfunded accounts cannot
    # obtain cid/sec API credentials at all (verified against Tradovate's
    # community forum, not just DeepSeek's say-so -- see AGENT_LOG.md).
    # execution_provider lets an account route CME order placement through
    # CrossTrade (crosstrade.io, a Tradovate-sanctioned broker-integration
    # partner that authenticates server-side with its own credentials)
    # instead of direct Tradovate REST -- cme_executor._client_for() is the
    # only place that branches on this. None/"tradovate" (default) keeps
    # the original direct path; "crosstrade" switches providers. Reuses
    # api_key_encrypted for the CrossTrade Bearer token (api_secret_
    # encrypted is unused for this provider -- see cme_crosstrade_client.py's
    # own header for why it still needs a non-empty placeholder there).
    execution_provider = Column(String, nullable=True)
    crosstrade_account_id = Column(String, nullable=True)   # CrossTrade's own account identifier, e.g. "DEMO12345678" -- not a secret

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class ExecutorAuditLog(Base):
    """Append-only (insert-only by code convention -- never UPDATE/DELETE
    a row here). Every real decision point the executor makes, Stage 1 or
    later: would-place, rejected, kill-switch changes, credential changes,
    account changes. Andy's own standing rule for this project: every new
    mechanism ships with full audit tracking from day one."""
    __tablename__ = "executor_audit_log"

    id = Column(Integer, primary_key=True, index=True)
    occurred_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    account_id = Column(Integer, nullable=True, index=True)      # executor_accounts.id
    trade_plan_id = Column(Integer, nullable=True)                # trade_plans.id
    traveler_plan_id = Column(Integer, nullable=True)              # traveler_plans.id (Phase 2, 2026-09-15)
    executor_order_id = Column(Integer, nullable=True)            # executor_orders.id
    executor_mechanism_test_id = Column(Integer, nullable=True)   # executor_mechanism_tests.id

    # ORDER_WOULD_PLACE | ORDER_PLACED | ORDER_REJECTED | LIQUIDATION_CHECK_FAILED
    # | T1_PARTIAL_DETECTED | SL_MOVED_TO_BREAKEVEN | KILL_SWITCH_ENGAGED
    # | KILL_SWITCH_RELEASED | RISK_STATE_UPDATED | CREDENTIAL_SET
    # | CREDENTIAL_ROTATED | ACCOUNT_CREATED | ACCOUNT_DEACTIVATED
    # | MODE_CHANGED | PROFILE_CHANGED | ERROR | LIVE_ORDERS_ENABLED | LIVE_ORDERS_DISABLED
    # | RISK_STATE_RESET_ON_LIVE_FLIP (2026-09-16, DeepSeek's ruling on the
    # simulation-inflated-ledger risk flagged in Ruling D)
    # | ASSUMED_BALANCE_SET (2026-09-16, CC_WORK_ORDER_ASSUMED_BALANCE.md)
    # | ORDER_CANCELLED_ON_EXPIRY (2026-09-19, CC_WORK_ORDER_LIVE_DAY_2026-09-19.md P0-1)
    # | TEST_MECHANISM_STARTED | TEST_MECHANISM_BLOCKED | TEST_ORDER_PLACED
    # | TEST_ORDER_FILL_CONFIRMED | TEST_INITIAL_TPSL_SET | TEST_PARTIAL_CLOSED
    # | TEST_SL_MOVED_TO_BREAKEVEN | TEST_POSITION_FLASH_CLOSED
    # | TEST_MECHANISM_FAILED | POSITION_CLOSED (reserved, future real Stage 3 close)
    # Stage 1 code only ever writes a subset of these -- the rest exist
    # now for forward schema compatibility with Stage 2/3, not dead weight.
    # The TEST_* values (2026-09-05) are deliberately distinct from the
    # real-production placeholders ORDER_PLACED/T1_PARTIAL_DETECTED/
    # SL_MOVED_TO_BREAKEVEN -- those stay reserved, untouched, for a real
    # future feature; every event the tiny mechanism test writes is
    # TEST_-prefixed so it can never be confused with one in this log.
    event_type = Column(String, nullable=False, index=True)
    actor = Column(String, nullable=True)   # "system" for bot-driven rows, an email for human-driven ones
    detail_json = Column(Text, nullable=True)
    message = Column(String, nullable=True)




class ExecutorGlobalConfig(Base):
    """Singleton row (config_key='executor_global'), MonitorConfig-shaped.
    The GLOBAL kill switch -- ANDed with each account's own kill_switch_
    engaged flag in executor_accounts.is_account_tradeable(); both must
    be clear for the bot to act on any account."""
    __tablename__ = "executor_global_config"

    id = Column(Integer, primary_key=True, index=True)
    config_key = Column(String, unique=True, nullable=False)

    global_kill_switch_engaged = Column(Boolean, nullable=False, default=False)
    global_kill_switch_engaged_at = Column(DateTime, nullable=True)
    global_kill_switch_engaged_by = Column(String, nullable=True)
    global_kill_switch_reason = Column(String, nullable=True)

    # 2026-09-05 -- persistent, default-OFF gate on real order placement
    # (Stage 2's tiny mechanism test and any future live trading). Same
    # shape/polarity as the kill switch above but the OPPOSITE meaning:
    # kill switch blocks trading when ON, this flag PERMITS real-money
    # order placement only when ON. Both this flag AND the kill switch
    # must independently allow an action for it to proceed -- see
    # executor_control.py/executor_mechanism_test.py.
    live_orders_enabled = Column(Boolean, nullable=False, default=False)
    live_orders_enabled_at = Column(DateTime, nullable=True)
    live_orders_enabled_by = Column(String, nullable=True)
    live_orders_enabled_reason = Column(String, nullable=True)

    stage_default_mode = Column(String, nullable=False, default="DRY_RUN")

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class EmailSubscriber(Base):
    """Admin-manageable recipients for Kabroda's RADAR-class emails only
    (session lock, plan-level ARMED/DONE transitions, pipeline-health
    alerts) -- 2026-09-23, part of the strategic site audit's radar-
    rebuild-around-Traveler-communication work. Additive to notify.py's
    existing SMTP_DEST env var, not a replacement -- notify.send_admin_
    email() sends to the UNION of both, deduped, so Andy's own env-var
    address keeps receiving mail with zero config change, and anyone
    added here rides along on the exact same emails without needing a
    site login (this is a distribution list, not a UserModel account --
    deliberately no FK to users.id, since someone can be on this list
    without ever logging into the site, and a site login carries no
    email-list membership either way).

    2026-09-28 correction (Andy's L4 ruling, CC_INTERFACE.md): this
    docstring used to also claim the D3 management-event (fill/close)
    emails -- wrong as of this date. Every per-account trade-execution
    email (fills/opens/closes/cancels/errors/risk$) now routes through
    notify.send_account_email() instead, straight to that specific
    ExecutorAccount's own owner (executor_accounts.user_id -> users.email)
    -- this table is never consulted for those. A subscriber added here
    (e.g. a newsletter-only, non-trading person) gets radar-style
    notifications only, exactly as Andy intended -- never another
    person's real trading activity."""
    __tablename__ = "email_subscribers"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, nullable=False, unique=True, index=True)
    label = Column(String, nullable=True)          # optional display name, e.g. "Dawson"
    is_active = Column(Boolean, nullable=False, default=True)   # soft-disable without losing the row
    added_by = Column(String, nullable=True)         # admin's own email, audit trail
    added_at = Column(DateTime, default=datetime.datetime.utcnow)




# New table -- picked up by Base.metadata.create_all() on deploy. No ALTER
# TABLE migration needed.
# ---------------------------------------------------------
class EmailSendLog(Base):
    """Audit trail for every email notify.py sends or attempts -- 2026-09-27
    (Andy ruling 14:55 CT, TRAVELER_D1_D2_D3_SPEC.md ONE-TRUTH RULE: "every
    send lands in newsletter_log"). NOT the retired NewsletterLog table
    (database.py's own comment on that table: removed 2026-08-30, its own
    writer/reader both archived along with the old Content Publishing
    Engine) -- that table's name/shape belonged to a completely different
    concept (published newsletters), and repurposing a retired table for
    an unrelated purpose would be its own source of confusion later. A
    fresh, purpose-built table instead. Written from notify.py's shared
    _send()/_log_send() core -- 2026-09-28: this used to say "the ONE
    function every email routes through," true when there was only
    send_admin_email(); the L4 email-routing split added send_account_
    email() as a second public entry point, but both still funnel through
    the same internal _send() -> _log_send() core, so this table still
    logs literally every email this codebase sends, radar-class and
    per-account-class alike, with zero gap. Logs every outcome, not only
    successful sends: a skip (no SMTP config, no recipients, or -- for
    the per-account class -- no resolvable account owner) or an SMTP
    failure are exactly the states this audit trail exists to make
    visible -- Andy's own real question ("did today's emails actually
    send?") is unanswerable from an empty log either way."""
    __tablename__ = "email_send_log"

    id = Column(Integer, primary_key=True, index=True)
    sent_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    subject = Column(String, nullable=False)
    body = Column(String, nullable=True)
    recipients = Column(String, nullable=True)   # comma-separated, audit only -- never used for delivery
    outcome = Column(String, nullable=False)      # "SENT" | "SKIPPED" | "FAILED"
    detail = Column(String, nullable=True)        # skip reason or exception text, when applicable




# ---------------------------------------------------------
# CORE SWITCH (2026-12-05) -- the long-term BTC track, a fully isolated
# subsystem (Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md). Once a day at
# the 00:00 UTC close: BTC close vs its 50-day average decides UP (1x long
# BTCUSDT perp) or FLAT. Futures-only edition on day one because
# executor_bitunix_client.py is futures-only. Same no-ForeignKey,
# plain-Integer-id convention as Alt Matrix / CME; create_all()-provisioned.
# ---------------------------------------------------------
class CoreSwitchConfig(Base):
    """One row per Core-Switch-enabled ExecutorAccount. allocation_usd is
    the fixed USDT amount this system trades (never the whole balance).
    book_equity_usd / high_water_usd drive the drawdown pause (spec 6)."""
    __tablename__ = "core_switch_configs"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, unique=True, index=True)
    enabled = Column(Boolean, nullable=False, default=False)
    allocation_usd = Column(Float, nullable=True)
    drawdown_pause_pct = Column(Float, nullable=False, default=0.40)
    paused = Column(Boolean, nullable=False, default=False)
    paused_reason = Column(String, nullable=True)
    paused_at = Column(DateTime, nullable=True)
    book_equity_usd = Column(Float, nullable=True)     # realized book: allocation + closed PnL - fees (sim in DRY_RUN)
    high_water_usd = Column(Float, nullable=True)
    position_qty = Column(Float, nullable=True)        # BTC held long by this system (0/None = flat)
    position_entry_price = Column(Float, nullable=True)
    position_id = Column(String, nullable=True)        # Bitunix positionId (LIVE only)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class CoreSwitchDay(Base):
    """One row per account per UTC day: the signal, the action and its
    result. The Brain compares these rows with its forward log
    (forward_track.py); the mode must match on 100% of days."""
    __tablename__ = "core_switch_days"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, index=True)
    day_key = Column(String, nullable=False, index=True)      # UTC day the mode applies to, "YYYY-MM-DD"
    mode = Column(String, nullable=True)                      # UP | FLAT | None (no signal)
    close_prev = Column(Float, nullable=True)                 # close of day_key - 1
    sma50_prev = Column(Float, nullable=True)                 # 50-day average ending day_key - 1
    prev_mode = Column(String, nullable=True)
    action = Column(String, nullable=True)                    # ENTER_LONG | EXIT_LONG | HOLD | NONE
    status = Column(String, nullable=False, default="PENDING")
    # PENDING | DONE | WAITING_DATA | SKIPPED_NO_DATA | MISSED_WINDOW | BLOCKED | PAUSED | MISMATCH | REFUSED | ERROR
    account_mode = Column(String, nullable=True)              # DRY_RUN | LIVE at decision time
    qty = Column(Float, nullable=True)
    fill_price = Column(Float, nullable=True)
    exchange_order_id = Column(String, nullable=True)
    fee_usd = Column(Float, nullable=True)
    mark_equity_usd = Column(Float, nullable=True)            # book equity marked at close_prev
    attempts = Column(Integer, nullable=False, default=0)
    note = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




# ---------------------------------------------------------
# METASIGNALS REALISTIC PAPER TRADING DESK (2026-10-13) -- Andy directive
# (METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md, authority 2026-10-13 09:34 CT).
# A THIRD, fully isolated subsystem alongside GATE_TRAVELER and Alt Matrix.
# Ingests external Discord alerts (via Andy's Raspberry Pi forwarder) and
# runs them through a 5-pillar YES/NO triage gate against live Bitunix
# data, then paper-trades any approval on an isolated $500 simulated
# bankroll -- zero real capital, zero ExecutorAccount/credentials touched.
# Same no-ForeignKey, plain-Integer-id-with-a-comment convention as the
# Alt Matrix tables above; same reasoning (no FK object needed when
# nothing here is ever deleted out from under a dependent row in a way
# that matters for a paper ledger).
#
# NOTE ON PROVISIONING: the spec's own Section 5 drafted these as raw
# Postgres `CREATE TABLE IF NOT EXISTS` DDL (SERIAL, TIMESTAMP WITH TIME
# ZONE, NUMERIC(16,4)) to be run inside init_db(). That syntax does not
# run on this project's own default dev database (DATABASE_URL defaults
# to sqlite:///./kabroda.db, see this file's own top) and does not match
# this file's own established convention for brand-new tables: every one
# of the four AltMatrixPlan/Order/Transition/Config tables above was
# provisioned as a pure SQLAlchemy ORM model with zero raw SQL at all,
# because init_db()'s very first line is Base.metadata.create_all(bind=
# engine) -- which already creates any model class's table if it
# doesn't exist yet. Raw ALTER TABLE/try-except blocks in this file are
# reserved for ADDING COLUMNS to a table that may already exist in a
# live production database; a brand-new table needs none of that. These
# four models follow the proven AltMatrix precedent instead -- same
# outcome (tables exist, created automatically, idempotent), portable
# across SQLite and Postgres, no new raw-SQL path to maintain. Flagged
# here, not silently swapped, per this project's standing "note a
# deliberate deviation from a work order rather than let a doc quietly
# stop matching reality" discipline.
# ---------------------------------------------------------
class MetaSignalsRawAlert(Base):
    """Immutable audit trail of EVERY incoming webhook POST, saved
    BEFORE any parsing or triage is attempted -- 2026-10-13 schema
    addition (METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md section 5, commit
    `f770ec7`, "align webhook endpoint and raw alert schema with running
    Pi daemon"). The daemon now forwards the raw Discord payload
    (channel/author/content/embeds) and the PARSING moved server-side
    (metasignals_triage.parse_discord_alert()) -- this table exists so a
    parse failure or a future regex change never loses data: the exact
    bytes Discord sent are always recoverable here regardless of whether
    metasignals_triage.py understood them. embeds_json is a JSON-
    serialized string, not a native JSON/JSONB column -- this file has
    no Postgres-specific column types anywhere else (see the Alt Matrix
    tables' own header) and SQLite has no JSONB at all; portable text
    storage costs nothing here since nothing queries inside it."""
    __tablename__ = "metasignals_raw_alerts"

    id = Column(Integer, primary_key=True, index=True)
    channel_id = Column(String, nullable=True)
    channel_name = Column(String, nullable=True)
    message_id = Column(String, nullable=True)
    author = Column(String, nullable=True)
    content = Column(Text, nullable=True)
    embeds_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)




class MetaSignalsPaperAccount(Base):
    """Singleton paper-trading bankroll -- realistically exactly one row
    ever exists (name='DEFAULT_PAPER_DESK'), created on first use by
    metasignals_paper_engine.get_or_init_paper_account(), never by any
    user-facing route. $1,000 starting bankroll (raised from $500,
    2026-10-13 same day as the Study 4 whitelist rewrite -- see
    init_db()'s own one-time backfill comment for the already-existing
    production row), $50 fixed risk per trade, 5% of bankroll
    (METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md section 4A, updated same
    day). cash_balance is a pure running P&L ledger (every fee and
    every realized P&L event adjusts it directly) -- this paper desk has
    no margin/leverage mechanics to simulate, only the fixed-dollar-risk
    sizing and fee accounting the spec actually describes. equity is
    cash_balance plus any currently-open position's unrealized P&L,
    refreshed every 30s by metasignals_watcher.py so Andy can watch it
    move in real time (section 4A.4).

    execution_mode/linked_account_id (2026-10-13 addition, spec section
    6C): PAPER | SUBACCOUNT_DRY_RUN | SUBACCOUNT_LIVE, settable via POST
    /api/metasignals/config. IMPORTANT -- read metasignals_paper_engine.
    py's own header before assuming this toggle does what its name
    implies: as of this addition, every execution mode still simulates
    as pure paper underneath. The DROPDOWN is real and persists; actual
    order routing to a linked ExecutorAccount's real Bitunix credentials
    is NOT wired yet (the spec's own section 1.5 calls this a "dormant
    switch," and Andy's own directive was "paper trading desk FIRST" --
    wiring SUBACCOUNT_LIVE to place real orders off a 5-pillar gate that
    has never been backtested against real outcomes, the way Traveler
    and Alt Matrix both were before going live, is a separate, far
    higher-stakes build that needs its own explicit authorization and
    smoke-test pass, not something to silently bundle into a UI toggle)."""
    __tablename__ = "metasignals_paper_accounts"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, default="DEFAULT_PAPER_DESK", unique=True)
    execution_mode = Column(String, nullable=False, default="PAPER")   # PAPER | SUBACCOUNT_DRY_RUN | SUBACCOUNT_LIVE -- see class docstring, NOT yet wired to real execution
    linked_account_id = Column(Integer, nullable=True)   # an ExecutorAccount.id, plain int (no FK object, matching this file's convention) -- display/config only today
    starting_balance = Column(Float, nullable=False, default=1000.0)
    cash_balance = Column(Float, nullable=False, default=1000.0)
    equity = Column(Float, nullable=False, default=1000.0)
    risk_unit_usd = Column(Float, nullable=False, default=50.0)
    total_trades = Column(Integer, nullable=False, default=0)
    winning_trades = Column(Integer, nullable=False, default=0)
    losing_trades = Column(Integer, nullable=False, default=0)
    total_realized_pnl = Column(Float, nullable=False, default=0.0)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class MetaSignalsPlan(Base):
    """One row per ingested alert, win or veto alike -- same "always
    write a row, even on a no" convention as AltMatrixPlan/ExecutorOrder.
    status tracks the TRIAGE/PLAN lifecycle only (REJECTED | APPROVED |
    ERROR); the resulting position's own lifecycle lives entirely on
    MetaSignalsPaperOrder.state, matching the established Plan-vs-Order
    split. alert_* fields preserve exactly what the Pi sent, unmodified,
    for audit -- hard_stop/position_size/tp1_price below are this gate's
    own COMPUTED geometry (METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md
    section 3), which can differ from the alert's own stated soft_stop/
    tp1, never overwriting the original."""
    __tablename__ = "metasignals_plans"

    id = Column(Integer, primary_key=True, index=True)
    raw_alert_id = Column(Integer, nullable=True, index=True)   # links back to MetaSignalsRawAlert.id when this plan came from the webhook's own parser
    symbol = Column(String, index=True, nullable=False)   # "SOLUSDT" as received, not slash-normalized -- this subsystem never writes to session_locks/traveler_plans
    side = Column(String, nullable=False, default="BUY")
    strategy = Column(String, nullable=True)
    timeframe = Column(String, nullable=True)
    raw_text = Column(Text, nullable=True)

    alert_price = Column(Float, nullable=False)
    alert_soft_stop = Column(Float, nullable=False)
    alert_tp1 = Column(Float, nullable=True)
    alert_tp2 = Column(Float, nullable=True)
    alert_tp3 = Column(Float, nullable=True)
    alert_timestamp = Column(String, nullable=True)   # ISO string as received, stored verbatim

    # Pillar readouts (every field populated regardless of verdict, for audit)
    btc_daily_close = Column(Float, nullable=True)
    btc_sma200 = Column(Float, nullable=True)
    asset_daily_close = Column(Float, nullable=True)
    asset_sma200 = Column(Float, nullable=True)
    asset_ema55 = Column(Float, nullable=True)
    rsi_4h = Column(Float, nullable=True)
    live_price_at_alert = Column(Float, nullable=True)   # Bitunix markPrice read at evaluation time
    extension_r = Column(Float, nullable=True)
    funding_rate = Column(Float, nullable=True)
    atr14_4h = Column(Float, nullable=True)

    # Computed geometry (only meaningful when triage_verdict == "YES")
    entry_mode = Column(String, nullable=True)   # "MARKET" | "LIMIT"
    hard_stop = Column(Float, nullable=True)
    risk_usd = Column(Float, nullable=False, default=50.0)
    position_size = Column(Float, nullable=True)
    tp1_price = Column(Float, nullable=True)   # computed: entry +/- 1.0 * |entry-hard_stop|
    tp2_price = Column(Float, nullable=True)   # = alert_tp2 verbatim (no EMA-trail variant built -- see metasignals_triage.py header)

    triage_verdict = Column(String, nullable=False)   # "YES" | "NO"
    triage_reason = Column(String, nullable=False)    # "APPROVED" or a named VETO_* reason
    status = Column(String, nullable=False, default="PENDING")   # "REJECTED" | "APPROVED" | "ERROR"

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class MetaSignalsPaperOrder(Base):
    """One row per APPROVED MetaSignalsPlan -- the simulated position
    itself. Unlike AltMatrixOrder there is no per-account fan-out (one
    singleton MetaSignalsPaperAccount for the whole subsystem, per the
    spec's own single-bankroll design), but plan_id/account_id are kept
    as plain int columns (no ForeignKey object, matching this file's own
    convention) rather than collapsing this into MetaSignalsPlan itself,
    for the same reason Alt Matrix keeps Plan and Order separate: the
    signal/gate decision and the resulting position's own lifecycle are
    genuinely different things with different update cadences (the plan
    is written once; the order is mutated every watcher tick)."""
    __tablename__ = "metasignals_paper_orders"

    id = Column(Integer, primary_key=True, index=True)
    plan_id = Column(Integer, nullable=False, index=True, unique=True)   # one order per plan
    account_id = Column(Integer, nullable=False, index=True)
    symbol = Column(String, nullable=False)
    side = Column(String, nullable=False, default="BUY")
    entry_mode = Column(String, nullable=False)   # "MARKET" | "LIMIT"

    entry_price = Column(Float, nullable=True)   # fill price -- set once the order actually fills (immediately for MARKET, on touch for LIMIT)
    hard_stop_initial = Column(Float, nullable=False)
    current_stop = Column(Float, nullable=False)   # mirrors hard_stop_initial until the TP1 breakeven ratchet
    tp1_price = Column(Float, nullable=False)
    tp2_price = Column(Float, nullable=False)

    initial_qty = Column(Float, nullable=False)
    remaining_qty = Column(Float, nullable=False)

    # Display-only, persisted every watcher tick regardless of whether a
    # state transition fired -- same "cheap, already-fresh value for the
    # radar to show without a second live fetch" convention as
    # AltMatrixOrder.mfe_r/mfe_price (alt_matrix_engine.py's own header).
    # Never read by any decision logic -- advance_order() takes the
    # tick's mark price as a direct argument, not from these columns.
    last_mark_price = Column(Float, nullable=True)
    unrealized_pnl = Column(Float, nullable=True)

    # PENDING_LIMIT (resting, not yet touched) | OPEN (filled, full size) |
    # HALF_CLOSED_BE (TP1 taken, stop ratcheted to breakeven) |
    # CLOSED_STOP | CLOSED_TP2 -- exactly the spec's own state list
    # (section 5) plus PENDING_LIMIT, which the spec's state list omitted
    # but pillar 3's own LIMIT-entry path requires (a resting order that
    # has not yet touched the alert price is not yet "OPEN").
    state = Column(String, nullable=False, default="OPEN")
    exit_price = Column(Float, nullable=True)   # the ACTUAL fill level a closing leg executed at (the stop or TP price) -- NOT last_mark_price, which is just the last polled price and can differ from a real fill
    realized_pnl = Column(Float, nullable=False, default=0.0)
    fees_paid = Column(Float, nullable=False, default=0.0)

    opened_at = Column(DateTime, default=datetime.datetime.utcnow)
    filled_at = Column(DateTime, nullable=True)
    closed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)




class MetaSignalsPaperLedger(Base):
    """Append-only balance/audit ledger -- every fee deduction, TP1
    fill, stop fill, and final exit writes a row here, matching the
    spec's own section 4B ("Andy can see the exact equity curve in real
    time"). plan_id/order_id links added beyond the spec's own raw-SQL
    draft (which had no such columns) -- a deliberate, additive
    strengthening for real debuggability, same reasoning as AltMatrix
    Transition's own richer linking; without it, a ledger row is an
    unexplained number with no way to trace back to the trade that
    caused it. equity_after is likewise added: section 4B's own prose
    explicitly says each row carries "balance_after, equity_after, and
    notes," but the spec's own raw SQL block omitted equity_after --
    an internal inconsistency in the spec resolved in favor of the
    richer, explicitly-requested field."""
    __tablename__ = "metasignals_paper_ledger"

    id = Column(Integer, primary_key=True, index=True)
    plan_id = Column(Integer, nullable=True, index=True)
    order_id = Column(Integer, nullable=True, index=True)
    event_type = Column(String, nullable=False)   # "INITIAL_DEPOSIT" | "ENTRY_FEE" | "TP1_FILL" | "STOP_FILL" | "EXIT"
    amount = Column(Float, nullable=False)
    cash_balance_after = Column(Float, nullable=False)
    equity_after = Column(Float, nullable=True)
    notes = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


# ---------------------------------------------------------
# KB Alerts (2026-12-05, Andy: "a cleaner way to get alerts... kabroda.com could have a scan page with clean alerts and
# details of the type of alert it is"). One row per TradingView webhook POST to /api/kb/alerts/in/<token>, saved before
# anything else is done with it. New table, picked up by create_all(); every column is nullable or has a Python
# default only on a new table, so there's no old-row problem. Code: kb_alerts.py.
# ---------------------------------------------------------
class KbAlert(Base):
    __tablename__ = "kb_alerts"

    id = Column(Integer, primary_key=True, index=True)
    received_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False, index=True)
    kind = Column(String, nullable=True)          # "kb" (JSON from a KB indicator) | "text" (any other alert)
    setup = Column(String, nullable=True)         # card code, e.g. "NM1"; None when no card matches
    side = Column(String, nullable=True)          # "long" | "short" | None
    symbol = Column(String, nullable=True)
    timeframe = Column(String, nullable=True)
    price = Column(Float, nullable=True)
    stop = Column(Float, nullable=True)
    target = Column(Float, nullable=True)
    title = Column(String, nullable=True)         # one line for the list
    raw = Column(Text, nullable=True)             # the exact body TradingView sent
    telegram_sent = Column(Boolean, nullable=True)
