# database.py
from sqlalchemy import create_engine, Column, Integer, String, Float, Boolean, DateTime, Text, text, UniqueConstraint, Index, inspect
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

def _fix_cme_zero_r_artifacts() -> int:
    """Lane H C2.5 (see init_db). Returns the number of rows corrected."""
    from sqlalchemy.orm import Session as _Session
    fixed = 0
    with _Session(engine) as s:
        rows = s.query(CMEOrder).filter(
            CMEOrder.mode == "LIVE", CMEOrder.exit_price.isnot(None),
            CMEOrder.entry_fill_price.isnot(None), CMEOrder.exit_price == CMEOrder.entry_fill_price,
            CMEOrder.exit_price_source.is_(None),
        ).all()
        for o in rows:
            has_approx_exit = s.query(CMETransition).filter(
                CMETransition.cme_order_id == o.id, CMETransition.to_state == o.management_state,
                CMETransition.detail_json.like('%"approximated": true%'),
            ).first() is not None
            if not has_approx_exit:
                continue
            s.add(ExecutorAuditLog(
                account_id=o.account_id, event_type="DATA_FIX", actor="system",
                message=(f"Lane H C2.5: CME order {o.id} exit_price {o.exit_price} was the entry price (artifact, not a fill); "
                         f"set exit_price/realized_pnl_r/dollar_pnl NULL, exit_price_source UNKNOWN"),
            ))
            o.exit_price, o.realized_pnl_r, o.dollar_pnl = None, None, None
            o.exit_price_source = "UNKNOWN"
            fixed += 1
        s.commit()
    if fixed:
        print(f"Lane H C2.5: marked {fixed} historical CME zero-R artifact row(s) UNKNOWN")
    return fixed


def init_db():
    Base.metadata.create_all(bind=engine)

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

    # 2026-09-28: executor_live_e1_engine.py's CLOSED_ENTRY_CANCELED path
    # (added same day) originally set management_state/close_reason but
    # not exit_reason -- the specific field traveler_radar.py's own
    # _mgmt_fields() exposes, and the field the admin panel's display
    # logic branches on to decide "closed" vs "position open (LIVE)".
    # Real rows written by that code before the fix (2026-09-27's two
    # canceled entry orders, caught live by Andy on the radar screen)
    # already have management_state="CLOSED_ENTRY_CANCELED" -- a genuine
    # terminal state that _E1_LIVE_TERMINAL_STATES correctly stops the
    # poll loop from ever revisiting, so those specific rows would never
    # self-correct just by deploying the code fix. One-time backfill so
    # the historical display corrects on this boot, not never.
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE executor_orders SET exit_reason = 'ENTRY_CANCELED' "
                "WHERE management_state = 'CLOSED_ENTRY_CANCELED' AND exit_reason IS NULL"
            ))
    except Exception:
        pass

    # 2026-10-01 (Andy's own ruling -- "let's just go with 1"): traveler_
    # plans.id=14 (the 2026-09-30 session) can never resolve on its own.
    # The 2026-09-30 traveler-engine hang (site commit 9368030) meant
    # nothing was polling when a real 5m close printed above that
    # session's breakout_trigger at 13:05 UTC that day; gate_traveler.py's
    # own cross check (_confirmed_side()) only evaluates the LATEST
    # confirmed close, not a scan of history, so by the time polling
    # resumed and price had moved back inside the range, the missed cross
    # could never be retroactively caught -- confirmed live (2026-10-01):
    # price $83,720 sits between that session's bd $82,937.15 and bo
    # $85,491.00. Zero live exposure either way -- WAITING_CROSS never
    # reaches the executor, no order was ever placed for this journey.
    # Narrowly scoped to this one id (not a general "close stale
    # WAITING_CROSS rows" rule -- that would be a real behavior change to
    # the gate itself, not ordered), and idempotent -- matches nothing
    # once corrected, same convention as the other one-time fixes above.
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE traveler_plans SET status = 'DONE', "
                "last_transition_reason = 'Closed out manually 2026-10-01 -- missed cross "
                "(2026-09-30 traveler-engine hang, site commit 9368030); price moved back "
                "inside the range before polling resumed and could not be retroactively "
                "caught. No order was ever placed; zero live exposure.' "
                "WHERE id = 14 AND status = 'WAITING_CROSS'"
            ))
    except Exception:
        pass

    # --- MIGRATION PATCHES (POSTGRESQL SAFE) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN activated_at TIMESTAMP"))
    except Exception:
        pass 

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN closed_at TIMESTAMP"))
    except Exception:
        pass 
        
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN diagnostic_data TEXT"))
    except Exception:
        pass 

    # --- MAS UPGRADE MIGRATIONS ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN mas_executive_brief TEXT"))
    except Exception:
        pass 

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN mas_approval_status VARCHAR DEFAULT 'PENDING'"))
    except Exception:
        pass 

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN formatted_newsletter TEXT"))
    except Exception:
        pass

    # --- PHASE 4 LOCK-IN (2026-08-27) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN conviction VARCHAR"))
    except Exception:
        pass

    # --- CALIBRATED GATE REBUILD (2026-08-30) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN tier VARCHAR"))
    except Exception:
        pass

    # --- DECISION JOURNAL OUTCOME MIGRATIONS (filled later by the 4H auditor task) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN outcome_price_4h FLOAT"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN outcome_pct_move_4h FLOAT"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN outcome_direction_correct BOOLEAN"))
    except Exception:
        pass

    # --- PHASE 3B SPECIALIST AUDIT TRAIL ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE macro_narrative_log ADD COLUMN wave_status TEXT"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE macro_narrative_log ADD COLUMN wave_reasoning TEXT"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE macro_narrative_log ADD COLUMN confirmation_condition TEXT"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE system_audit_log ADD COLUMN ran_successfully BOOLEAN DEFAULT TRUE"))
    except Exception:
        pass

    # --- FIX 1 — Outcome tracker backfill ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN target_hit VARCHAR"))
    except Exception:
        pass

    # --- TRADE STRUCTURE ANALYST audit trail ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN structure_reasoning TEXT"))
    except Exception:
        pass

    # --- FIX 2 — kinematic_grade on decision_journal ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN kinematic_grade VARCHAR"))
    except Exception:
        pass

    # --- W-9 TRADE-LIFECYCLE MONITOR SCHEMA ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN entry_filled_at TIMESTAMP"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN session_expires_at TIMESTAMP"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN max_target_reached VARCHAR"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN t2_reached BOOLEAN DEFAULT FALSE"))
    except Exception:
        pass

    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN t3_reached BOOLEAN DEFAULT FALSE"))
    except Exception:
        pass

    # --- CANONICAL RECORD SEPARATION ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN is_canonical BOOLEAN DEFAULT FALSE"))
    except Exception:
        pass

    # --- JOB 2 / PHASE A — DecisionJournal ↔ InterpreterLog join key ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN session_id VARCHAR"))
    except Exception:
        pass

    # --- W-11 — DecisionJournal source column + historical backfill ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE decision_journal ADD COLUMN source VARCHAR"))
    except Exception:
        pass

    # Backfill source for pre-W-11 rows (idempotent — WHERE source IS NULL).
    # Production snapshot 2026-06-13: 30 MAS rows (MAS_APPROVED / MAS_REJECTED),
    # 393 radar rows (STAND_DOWN / GRADE_A / GRADE_B), 0 NULLs in decision_type.
    # Without this backfill, switching the auditor filter to source == "mas_flow"
    # would orphan all 423 historical rows (NULL source after ALTER TABLE).
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE decision_journal SET source = 'mas_flow' "
                "WHERE source IS NULL "
                "AND decision_type IN ('MAS_APPROVED', 'MAS_REJECTED')"
            ))
            conn.execute(text(
                "UPDATE decision_journal SET source = 'market_radar' "
                "WHERE source IS NULL "
                "AND decision_type IN ('GRADE_A', 'GRADE_B', 'STAND_DOWN')"
            ))
    except Exception:
        pass

    # --- INTRADAY MONITOR — micro_state at lock time (backfills condition re-derivation) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE session_audit_log ADD COLUMN micro_state_lock VARCHAR"))
    except Exception:
        pass

    # --- MTF STRUCTURAL SNAPSHOT PHASE 1 — new capture columns ---
    for _col in [
        "daily_21ema_direction VARCHAR",
        "daily_21ema_position VARCHAR",
        "daily_21ema_distance_pct FLOAT",
        "tf4h_200sma_position VARCHAR",
        "tf4h_200sma_distance_pct FLOAT",
        "tf1h_200sma_position VARCHAR",
        "tf1h_200sma_distance_pct FLOAT",
        "weekly_200sma_position VARCHAR",
        "weekly_200sma_distance_pct FLOAT",
        "weekly_200sma_test_count INTEGER",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE session_audit_log ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- CAMPAIGN LOGS — session_timeframe (4H/1H system support) ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE campaign_logs ADD COLUMN session_timeframe VARCHAR DEFAULT '15M'"))
    except Exception:
        pass

    # --- TARGET LOGIC v2 — audit fields on campaign_logs ---
    for _col in [
        "target_logic_version VARCHAR DEFAULT 'v1'",
        "target_too_small_flag BOOLEAN DEFAULT FALSE",
        "htf_anchor_type VARCHAR",
        "htf_anchor_price FLOAT",
        "energy_grade VARCHAR",
        "kinematic_grade VARCHAR",
        "macro_bias VARCHAR",
        "weekly_200sma_position VARCHAR",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- RUNNER MECHANIC (SHADOW MODE) — 15M-only, record-only T1-runner tracking ---
    for _col in [
        "shadow_runner_active BOOLEAN DEFAULT FALSE",
        "shadow_runner_stop FLOAT",
        "shadow_runner_ema21 FLOAT",
        "shadow_runner_bucket_ts TIMESTAMP",
        "shadow_runner_bucket_close FLOAT",
        "shadow_runner_last_scan_ts TIMESTAMP",
        "shadow_runner_closed_at TIMESTAMP",
        "shadow_runner_exit_reason VARCHAR",
        "shadow_runner_leg2_r FLOAT",
        "shadow_runner_blended_r FLOAT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- RUNNER MECHANIC (LIVE) — 15M-only, the 30%-at-T1 / fixed-
    # runner-stop / 70%-to-T3 rule (KABRODA_REBUILD_SPEC.md SS6),
    # authoritative 2026-08-30 through 2026-09-06. DEPRECATED as of
    # 2026-09-07 -- the real audit (CLEAN_REPORT.md, Kabroda AI Brain
    # repo) validated a different, tier-differentiated 50/50 rule
    # instead (see ExecutorOrder's t1_leg_r/runner_r comment and
    # executor_live_engine.py, which implements it for real money).
    # These CampaignLog columns still exist and are still written by
    # ledger_closing_engine.py (now marked deprecated in its own module
    # header) -- kept for schema/history continuity, not the source of
    # truth for the management rule anymore.
    for _col in [
        "runner_active BOOLEAN DEFAULT FALSE",
        "runner_stop FLOAT",
        "runner_started_at TIMESTAMP",
        "t1_leg_r FLOAT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- MTF CONFLUENCE CAPTURE — dominant_direction/confluence_score on campaign_logs ---
    for _col in [
        "dominant_direction VARCHAR",
        "confluence_score INTEGER",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- REVIN SUITE (R-SQUARED) — record-only Revin fields on campaign_logs ---
    # Added 2026-07-15 alongside Phase 1b gravity_engine.py wiring.
    # RECORD-ONLY — feeds audit_ai.py's Revin alignment hypothesis, does not
    # gate candidate creation. NULL on 15M rows.
    for _col in [
        "revin_ribbon_zone VARCHAR",
        "revin_midline_price FLOAT",
        "rmo_score FLOAT",
        "rmo_state VARCHAR",
        "rwp_squeeze BOOLEAN DEFAULT FALSE",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- TARGET LOGIC v3 — t2/t3 made nullable for single-target 4H/1H candidates ---
    # v3 rows write t2=None/t3=None by design (see database.py CampaignLog comment).
    # Column was still NOT NULL at the DB level, so every v3 4H/1H INSERT was failing
    # and rolling back silently (NotNullViolation) since the single-target deploy —
    # zero 4H/1H candidates recorded until this fix. v1/v2 rows are unaffected.
    for _col in ["t2", "t3"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE campaign_logs ALTER COLUMN {_col} DROP NOT NULL"))
        except Exception:
            pass

    # --- GRAVITY MEMORY — zone strength fields ---
    for _col in [
        "departure_move_pct FLOAT",
        "touch_count INTEGER DEFAULT 0",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE gravity_memory ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- COMPONENT 0 EXTENSION — additional audit fields ---
    for _col in [
        "macro_structure_json TEXT",
        "tf1h_trend VARCHAR",
        "tf1h_rsi FLOAT",
        "tf1h_adx_strength VARCHAR",
        "tf4h_trend VARCHAR",
        "tf4h_rsi FLOAT",
        "tf4h_adx_strength VARCHAR",
        "tf4h_macd_hist FLOAT",
        "daily_200sma_position VARCHAR",
        "daily_200sma_distance_pct FLOAT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE session_audit_log ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- CROWN SURGERY CUT 4 — BBWP/PMARP recording + RSI divergence placeholder ---
    for _col in [
        "bbwp_15m FLOAT",
        "bbwp_state VARCHAR",
        "pmarp_15m FLOAT",
        "pmarp_state VARCHAR",
        "rsi_divergence_type VARCHAR DEFAULT 'NONE'",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE session_audit_log ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- PHASE 3C JEWEL SPECIALIST — top-level scanner context columns ---
    for col_def in [
        "confluence_score INTEGER",
        "dominant_direction TEXT",
        "conviction TEXT",
        "any_tf_compressed BOOLEAN",
        "any_tf_overextended BOOLEAN",
        "any_tf_divergence BOOLEAN",
        "jewel_gate_open BOOLEAN",
        "jewel_conviction TEXT",
        "jewel_exit_warning BOOLEAN",
        "jewel_divergence_warning BOOLEAN",
        "jewel_signal_summary TEXT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE jewel_snapshot_log ADD COLUMN {col_def}"))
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

    # Lane H C2.5 (SPEC-H-20261114, 2026-11-14): exit/entry price-source
    # columns on an already-deployed table -- same ADD COLUMN idiom as above.
    for _col in ["exit_price_source VARCHAR", "entry_price_source VARCHAR"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE cme_orders ADD COLUMN {_col}"))
        except Exception:
            pass

    # Lane H C2.5 one-time, idempotent data fix (Constitution Law 11): before
    # this fix every CME close booked exit_price = entry_fill_price, so those
    # rows carry realized_pnl_r = 0.0, which dashboards count as real 0R
    # trades. They are bookkeeping artifacts, not results: mark them UNKNOWN
    # with NULL price/R/$ and log each id. Matches nothing once corrected.
    try:
        _fix_cme_zero_r_artifacts()
    except Exception as e:
        print(f"cme_orders zero-R artifact fix failed: {e}")
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE cme_orders SET entry_price_source = 'BROKER_POSITION_AVG' "
                "WHERE entry_fill_price IS NOT NULL AND entry_price_source IS NULL"
            ))
    except Exception:
        pass

    # cme_orders unique-constraint fix (2026-11-04) -- the original
    # constraint (cme_plan_id, account_id) was too narrow: the D1 fan-out
    # legitimately writes TWO rows per account per plan (one per
    # direction). SQLite can't ALTER a constraint directly, so if a table
    # already exists with the old 2-column constraint, drop and let
    # create_all() above recreate it with the corrected 3-column one --
    # safe ONLY while the table is empty, which it always has been so far
    # (gated behind cme_market.py's still-open NotImplementedError and,
    # before that, zero CMEConfig rows ever existing). Never drops a
    # non-empty table -- that would be a real data-loss risk instead of a
    # schema fix, so it logs and leaves it alone for a human to handle.
    # REAL PRODUCTION BUG (2026-11-11, found reading a live Render boot log):
    # this used raw SQLite PRAGMA syntax (index_list/index_info)
    # unconditionally -- invalid on PostgreSQL (production's real DB),
    # throwing psycopg.errors.SyntaxError on every single boot. Caught by
    # this block's own except below, so it never crashed the app, but it
    # meant this self-heal had never actually been able to run on
    # production at all -- same bug CLASS as the mas_completed_at DATETIME
    # incident below (SQLite silently accepts something Postgres rejects,
    # invisible in local/CI testing because that only ever runs against
    # SQLite). Fixed with SQLAlchemy's inspector instead, which reflects
    # indexes/constraints portably across both backends -- no new
    # dialect-specific raw-SQL path to get this wrong again.
    try:
        inspector = inspect(engine)
        if "cme_orders" in inspector.get_table_names():
            has_old_constraint = any(
                set(uc["column_names"]) == {"cme_plan_id", "account_id"}
                for uc in inspector.get_unique_constraints("cme_orders")
            )
            if has_old_constraint:
                with engine.connect() as conn:
                    count = conn.execute(text("SELECT COUNT(*) FROM cme_orders")).scalar()
                    if count == 0:
                        conn.execute(text("DROP TABLE cme_orders"))
                        conn.commit()
                        Base.metadata.create_all(bind=engine)
                    else:
                        print(f"WARNING: cme_orders has the old 2-column unique constraint but holds {count} row(s) -- cannot auto-migrate, needs manual review before CME can run")
    except Exception as e:
        print(f"cme_orders constraint migration check failed: {e}")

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

    # --- DESK-PAGE REPORTING BUILD (2026-11-xx) -- dollar P&L + entry-fee
    # parity with CMEOrder/AltMatrixOrder, which already have both.
    # _finalize_traveler_close() (executor_live_e1_engine.py) already
    # COMPUTES pnl_usd -- this just gives it somewhere to live; see that
    # function's own write right after this computes. entry_fee_usd
    # mirrors exit_fee_usd's shape. UPDATE (fee-capture build, 2026-11-xx,
    # same month): both columns on all three order tables (ExecutorOrder/
    # AltMatrixOrder/CMEOrder) now have real writers -- Bitunix's
    # get_history_trades() (executor_bitunix_client.py) for Traveler/Alt
    # Matrix, CrossTrade's get_fills_for_order()/get_fills_history()
    # (cme_crosstrade_client.py) for CME CrossTrade accounts. Direct-
    # Tradovate CME accounts still get no fee data (deferred -- see
    # cme_crosstrade_client.py's own header for why). This comment is
    # kept as the historical record of the gap this build closed, not a
    # live "still NULL" warning. ---
    for _col in ["realized_pnl_usd FLOAT", "entry_fee_usd FLOAT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_orders ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- GATE_LOG SS9a MIGRATIONS (2026-08-31 -- see the GateLog class
    # docstring above for what each column is and why) ---
    for _col in [
        "daily_support FLOAT", "daily_resistance FLOAT",
        "f24_poc FLOAT", "f24_vah FLOAT", "f24_val FLOAT",
        "slope FLOAT", "structure_score FLOAT",
        "execution_entry_mode VARCHAR", "execution_fill_time TIMESTAMP",
        "execution_fill_price FLOAT", "execution_stop_price FLOAT",
        "execution_stop_basis VARCHAR", "execution_stop_dist_atr FLOAT",
        "reentry_used BOOLEAN", "execution_backfilled_at TIMESTAMP",
        "pressure VARCHAR", "would_have_r FLOAT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE gate_log ADD COLUMN {_col}"))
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
            conn.execute(text("ALTER TABLE executor_orders ADD COLUMN maintenance_margin_rate_used FLOAT"))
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

    # --- EXECUTOR STAGE 2 FIX (2026-09-05 -- real diagnostic gap found
    # live: the first three real runs never saved the fill-confirmation
    # check's own raw response, only place_order's) ---
    for _col in ["order_detail_response_json TEXT", "position_check_response_json TEXT",
                 "tpsl_check_response_json TEXT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_mechanism_tests ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- SIZING POLICY WIZARD (2026-09-05) -- ExecutorSizingPolicy itself
    # is a brand-new table, created by create_all() above with zero
    # ALTER TABLE risk. This is the one new column on the EXISTING
    # ExecutorRiskState table. INTEGER, not BOOLEAN -- the earlier
    # `BOOLEAN DEFAULT 0` incident this session doesn't apply here, but
    # Postgres-safe syntax throughout is the standing practice regardless. ---
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE executor_risk_state ADD COLUMN consecutive_losses INTEGER DEFAULT 0"))
    except Exception:
        pass

    # --- LADDER-TEST COMPLETION (2026-09-06) -- position-lifecycle
    # verification (shared by MARKET partial_close() and the new
    # resting-T1-limit path) + the resting reduce-only LIMIT-at-T1 test
    # itself. All nullable, no default-value Postgres traps. ---
    for _col in [
        "position_id_after_partial_close VARCHAR", "qty_after_partial_close FLOAT",
        "partial_close_position_check_response_json TEXT",
        "t1_limit_target_price FLOAT", "t1_limit_qty FLOAT",
        "t1_limit_exchange_order_id VARCHAR", "t1_limit_place_response_json TEXT",
        "t1_limit_check_response_json TEXT", "t1_limit_cancel_response_json TEXT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_mechanism_tests ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- EMAIL ALIGNMENT TIER (2026-09-06) -- persists the lock-time
    # fuel/HTF reading (previously transient-only in trade_plan.py's
    # build_trade_plan()) so it survives on the same TradePlan row from
    # the LOCK email through to the later ARMED email. ---
    for _col in ["fuel_verdict VARCHAR", "htf_aligned INTEGER", "trend_1h VARCHAR", "trend_4h VARCHAR"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE trade_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- v2 GATE: RSI AT LOCK (2026-09-11) -- see TradePlan.rsi_4h_at_lock's
    # own comment. ---
    for _col in ["rsi_4h_at_lock FLOAT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE trade_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- D1 RSI-AT-CROSS (2026-09-21, Andy-approved, CC_WORK_ORDER_D1_RSI_AT_CROSS.md)
    # -- see TravelerPlan.rsi_4h_at_cross's own comment. ---
    for _col in ["rsi_4h_at_cross FLOAT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE traveler_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- TIER-SPECIFIC STOP (2026-09-08) -- see TradePlan.stop_price_r30's
    # own comment for the full mechanism (Andy's explicit decision to ship
    # the backtest finding directly). ---
    for _col in ["stop_price_r30 FLOAT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE trade_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- MULTI-BAND "STAIR-STEP" SIZING (2026-09-10) -- Andy's real sizing
    # rule (the one every Kabroda AI Brain account sim uses). ExecutorSizing
    # Policy is create_all()-managed, which does NOT add columns to an
    # existing prod DB -- these ALTERs do. All nullable FLOAT, no default,
    # Postgres-safe. See ExecutorSizingPolicy.band_step_usd's own comment. ---
    for _col in ["band_step_usd FLOAT", "band_risk_per_step_usd FLOAT",
                 "band_below_pct FLOAT", "band_max_risk_usd FLOAT"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_sizing_policies ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- DOMAIN 2 EXECUTOR (2026-09-07) -- executor_live_engine.py's real,
    # TradePlan-linked managed-trade tracking. See ExecutorOrder's own
    # comments above for what each column is. All nullable/Postgres-safe
    # defaults, no 0/1 booleans. ---
    for _col in [
        "tier VARCHAR", "management_state VARCHAR DEFAULT 'PENDING_ENTRY'",
        "position_id VARCHAR",
        "entry_exchange_order_id VARCHAR", "entry_status VARCHAR",
        "entry_fill_price FLOAT", "entry_fill_time TIMESTAMP",
        "sl_exchange_order_id VARCHAR",
        "sl_price_current FLOAT", "sl_set_at TIMESTAMP", "sl_moved_to_be_at TIMESTAMP",
        "t1_exchange_order_id VARCHAR", "t1_status VARCHAR",
        "t1_fill_price FLOAT", "t1_fill_time TIMESTAMP",
        "t3_exchange_order_id VARCHAR", "t3_status VARCHAR",
        "t3_fill_price FLOAT", "t3_fill_time TIMESTAMP",
        "t1_leg_r FLOAT", "runner_r FLOAT", "realized_pnl_r FLOAT",
        "closed_at TIMESTAMP", "close_reason VARCHAR",
        "t2_touch_time TIMESTAMP", "t2_reval_fuel_verdict VARCHAR", "t2_reval_micro_regime VARCHAR",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_orders ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- PHASE 2 (2026-09-15, CC_WORK_ORDER_PHASE2.md steps 1+6) -- profile
    # snapshot + MGMT_E1_STACK exit-trigger-state ingestion columns. See
    # ExecutorOrder's own comments above for what each column is. ---
    for _col in [
        "gate_profile_used VARCHAR", "mgmt_profile_used VARCHAR", "sizing_multiplier_used FLOAT",
        "exit_reason VARCHAR", "exit_price FLOAT", "exit_time TIMESTAMP", "exit_fee_usd FLOAT",
        "c5_fired BOOLEAN", "bbwp_fired BOOLEAN", "traveler_plan_id INTEGER",
        # NOTE: the (traveler_plan_id, account_id) UNIQUE constraint declared
        # on the ORM model is NOT retroactively added to an existing table by
        # this simple ADD COLUMN pattern (same gap as every other column
        # added here since the table's original create -- this codebase has
        # no ALTER TABLE ADD CONSTRAINT precedent). Enforced for any brand-
        # new database created via create_all(); on an existing production
        # DB the idempotency check in executor_plan_builder.py's own
        # duplicate-order query is what actually matters at runtime.
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_orders ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- DOMAIN 2 PRE-FLIGHT (2026-09-07) -- the concurrent T1+T3 resting-
    # limit verification step, see ExecutorMechanismTest's own comments
    # above and place_concurrent_t1_t3_limits()'s docstring. ---
    for _col in [
        "t3_limit_target_price FLOAT", "t3_limit_qty FLOAT",
        "t3_limit_exchange_order_id VARCHAR",
        "t3_limit_place_response_json TEXT", "t3_limit_check_response_json TEXT",
        "t3_limit_cancel_response_json TEXT",
        "tpsl_check_after_leg_fill_response_json TEXT",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_mechanism_tests ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- SESSION-LOCK DEDUP FIX (2026-09-24, V2 Crown retirement) --
    # see SessionLock.mas_completed_at's own comment for the full
    # reasoning.
    #
    # REAL PRODUCTION INCIDENT (2026-09-26): this originally read
    # "mas_completed_at DATETIME" -- DATETIME is a SQLite type name, not
    # valid PostgreSQL (production's real DB). Every local/CI test run
    # only ever exercised this against SQLite, which accepts the bogus
    # type name silently (loose type affinity), so the bug was invisible
    # until it hit production -- where this ALTER TABLE failed on every
    # single boot, was swallowed by the bare except below (this file's
    # own established, intentional "safe to re-run" convention), and the
    # column was never actually created. Every query touching SessionLock
    # -- reads AND writes -- then failed with psycopg.errors.
    # UndefinedColumn in production: the public Market Radar page 500'd,
    # and battlebox_pipeline.py's own SessionLock INSERT for the day's
    # session failed too (caught non-fatally there, but the row never
    # persisted -- see that file's own lock-write try/except). Fixed to
    # `TIMESTAMP`, the exact type name already used by every other
    # DateTime column migration in this same file (see campaign_logs'
    # activated_at/closed_at/entry_filled_at/session_expires_at above) --
    # not a new guess, the established correct pattern this one deviated
    # from. Safe to re-run: the next boot's ALTER TABLE will now actually
    # succeed since the column still doesn't exist in production.
    for _col in ["mas_completed_at TIMESTAMP"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE session_locks ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- R1 RE-ARM (2026-10-06, Andy ruling 15:24 CT) -- see TravelerPlan's
    # own rearm_* field comments above and ExecutorOrder.is_rearm's own
    # comment for what each column is. Note (confirmed by reading the
    # existing traveler_plan_id/account_id migration above, 2026-09-15):
    # the UniqueConstraint declared on the ExecutorOrder ORM model was
    # NEVER actually retroactively added to the real production table by
    # any ADD COLUMN-style migration -- that constraint only ever took
    # effect on a brand-new database built via create_all(); in production
    # the real enforcement has always been executor_plan_builder.py's own
    # application-level duplicate-order query. So this is a plain ADD
    # COLUMN, same as every other column here -- there is no existing
    # live constraint to drop/recreate. is_rearm defaults FALSE so every
    # pre-existing order (all of them primary, re-arm didn't exist before
    # today) backfills correctly without a separate UPDATE. ---
    for _col in ["is_rearm BOOLEAN DEFAULT FALSE"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE executor_orders ADD COLUMN {_col}"))
        except Exception:
            pass

    for _col in [
        "rearm_status VARCHAR", "rearm_cross_time TIMESTAMP", "rearm_cross_price FLOAT",
        "rearm_rsi_4h_at_cross FLOAT", "rearm_tercile_skipped BOOLEAN",
        "rearm_fill_time TIMESTAMP", "rearm_fill_price FLOAT",
        "rearm_entry_expires_at TIMESTAMP", "rearm_last_transition_reason VARCHAR",
    ]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE traveler_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- WAITING_CROSS SESSION EXPIRATION (2026-10-07, Andy directive 08:28
    # CT) -- see TravelerPlan.session_expires_at's own comment for the full
    # "why". TIMESTAMP, never DATETIME -- see the mas_completed_at comment
    # above for the real production incident that convention exists to
    # prevent. ---
    for _col in ["session_expires_at TIMESTAMP"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE traveler_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- REARM_WATCH DEADLINE (2026-10-11, real production incident) --
    # see TravelerPlan.rearm_watch_deadline's own comment for the full
    # root cause (the deadline was recomputed fresh every poll instead of
    # once at entry, so it functionally never expired). ---
    for _col in ["rearm_watch_deadline TIMESTAMP"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE traveler_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- PRIMARY EXIT TIME (2026-11-08, Antigravity ruling AGENT_LOG
    # Session 4 Item 2) -- see TravelerPlan.primary_exit_time's own comment.
    # The re-arm exhaustion-cleared check must anchor to the PRIMARY
    # journey's C5_EXIT close (not the entry fill), because the primary's
    # own pre-exit depressed RSI is exactly the state that must be allowed
    # to clear. TIMESTAMP, same convention as rearm_watch_deadline above. ---
    for _col in ["primary_exit_time TIMESTAMP"]:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE traveler_plans ADD COLUMN {_col}"))
        except Exception:
            pass

    # --- ONE-TIME BACKFILL: WAITING_CROSS/WAITING_TOUCH rows that predate
    # the session_expires_at column above (2026-10-07). Unlike the id=14
    # close-out further up this function (explicitly scoped to one id,
    # "not ordered" as a general rule, 2026-10-01), THIS one is deliberately
    # general -- Andy's 2026-10-07 directive explicitly orders the general
    # behavior change this time, so that earlier scope objection no longer
    # applies. Must run via the ORM (not raw SQL): the computation needs
    # per-row logic (each row joined to its OWN SessionLock, then run
    # through session_manager.next_lock_utc()'s real DST-correct math) that
    # SQLite/Postgres don't share a portable datetime-arithmetic dialect
    # for. Only populates the column -- deliberately does NOT flip `status`
    # directly; any row this touches is still WAITING_CROSS/WAITING_TOUCH,
    # still inside run_traveler_plan_loop()'s own query scope, and will
    # correctly self-resolve to DONE on its very next real poll now that
    # session_expires_at is populated (gate_traveler.py::advance_waiting_
    # cross() does that check). traveler_plans.id=16, the row that actually
    # caused the 2026-10-07 incident, was already closed out directly in
    # prod by DeepSeek before this shipped -- this backfill is insurance
    # for any OTHER already-stuck row, not a re-fix of #16. Query scoped to
    # IS NULL so this is naturally idempotent and self-terminating (zero
    # rows match once every row has been backfilled or has since resolved
    # through the normal engine). A row whose own SessionLock can't be
    # found (shouldn't happen -- the lock always commits before the plan
    # row per battlebox_pipeline.py's own ordering -- but never assumed)
    # is left alone, NULL, same as today's existing non-regressing
    # behavior for that one row, rather than fabricating a boundary. ---
    try:
        import session_manager
        _backfill_db = SessionLocal()
        try:
            _stuck_rows = _backfill_db.query(TravelerPlan).filter(
                TravelerPlan.status.in_(["WAITING_CROSS", "WAITING_TOUCH"]),
                TravelerPlan.session_expires_at.is_(None),
            ).all()
            for _row in _stuck_rows:
                try:
                    _lock = _backfill_db.query(SessionLock).filter_by(
                        symbol=_row.symbol, session_id=_row.session_id, date_key=_row.date_key,
                    ).first()
                    if _lock is None:
                        continue
                    _lock_dt = datetime.datetime.fromtimestamp(_lock.lock_time, tz=datetime.timezone.utc)
                    _row.session_expires_at = session_manager.next_lock_utc(_lock_dt, _row.session_id)
                except Exception:
                    continue
            _backfill_db.commit()
        finally:
            _backfill_db.close()
    except Exception:
        pass

    # --- ONE-TIME BACKFILL: REARM_WATCH rows that predate the
    # rearm_watch_deadline column above (2026-10-11). Unlike the
    # session_expires_at backfill above, there is no stored "REARM_WATCH
    # entered at" timestamp to recompute an accurate historical deadline
    # from (rearm_cross_time/rearm_fill_time are only ever set once the
    # watch actually transitions OUT of REARM_WATCH) -- fabricating one
    # would violate this project's own "never guess a historical value"
    # discipline. Instead, any row still stuck in REARM_WATCH with no
    # deadline gets ONE real day from the moment this fix actually runs
    # (next_lock_utc() from right now) -- safe, honest, and lets the row
    # self-resolve through the normal engine on its very next poll now
    # that the field is populated and the polling call sites read it
    # instead of recomputing. Deliberately does NOT touch rearm_status --
    # same "only populate the new field, let the real engine resolve it"
    # convention the session_expires_at backfill above already uses. ---
    try:
        import session_manager
        _backfill_db2 = SessionLocal()
        try:
            _stuck_rearm_rows = _backfill_db2.query(TravelerPlan).filter(
                TravelerPlan.rearm_status == "REARM_WATCH",
                TravelerPlan.rearm_watch_deadline.is_(None),
            ).all()
            _now = datetime.datetime.now(datetime.timezone.utc)
            for _row in _stuck_rearm_rows:
                try:
                    _row.rearm_watch_deadline = session_manager.next_lock_utc(_now, _row.session_id)
                except Exception:
                    continue
            _backfill_db2.commit()
        finally:
            _backfill_db2.close()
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
# EXISTING: GRAVITY GRID MEMORY VAULT
# ---------------------------------------------------------
class GravityMemory(Base):
    __tablename__ = "gravity_memory"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    timestamp = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    
    source = Column(String, nullable=False)      
    level_type = Column(String, nullable=False)  
    price = Column(Float, nullable=False)
    
    permanence_class = Column(Integer, nullable=False)
    heat_multiplier = Column(Float, default=1.0)
    active = Column(Boolean, default=True)

    # Zone strength fields (v2 target logic)
    departure_move_pct = Column(Float, nullable=True)   # % price moved away in 3 bars after zone formation
    touch_count = Column(Integer, default=0)             # times price revisited this zone without breaking through

# ---------------------------------------------------------
# EXISTING: PERMANENT SESSION LOCKS
# ---------------------------------------------------------
class SessionLock(Base):
    __tablename__ = "session_locks"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    session_id = Column(String, index=True, nullable=False)
    date_key = Column(String, index=True, nullable=False)
    lock_time = Column(Integer, nullable=False)

    packet_data = Column(String, nullable=False)

    # 2026-09-24 (V2 Crown retirement) -- the real completion-marker
    # main.py's session-lock scheduler dedup check needs. NULL until
    # kabroda_mas_flow.py::run_mas_analysis() runs to completion for this
    # row's (symbol, session_id, date_key); set unconditionally at the
    # end of that function, independent of whether a tradeable plan was
    # actually produced. Deliberately NOT the same signal as "this row
    # exists" -- SessionLock is created by battlebox_pipeline.py BEFORE
    # run_mas_analysis() is even invoked, so existence alone can't tell
    # the restart-recovery logic "was this locked" from "did the
    # analysis pipeline finish" (see main.py's dedup call sites for the
    # full reasoning -- this replaced a CampaignLog.is_canonical check
    # that stopped being valid once CampaignLog's own writer, V2's
    # decision_engine.py, was retired).
    mas_completed_at = Column(DateTime, nullable=True)

# ---------------------------------------------------------
# MISSION LEDGER (AUTOMATED TRADE TRACKER + MAS ORCHESTRATION)
# ---------------------------------------------------------
class CampaignLog(Base):
    __tablename__ = "campaign_logs"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    date_key = Column(String, index=True, nullable=False)
    session_id = Column(String, nullable=False)

    bias = Column(String, nullable=False)     
    grade = Column(String, nullable=False)    

    entry_price = Column(Float, nullable=False)
    stop_loss = Column(Float, nullable=False)
    t1 = Column(Float, nullable=False)
    # t2/t3 nullable: v3 single-target 4H/1H candidates write NULL for both by design
    # (see TARGET LOGIC AUDIT FIELDS comment below). v1/v2 rows still populate all three.
    t2 = Column(Float, nullable=True)
    t3 = Column(Float, nullable=True)

    total_contracts = Column(Float, nullable=False)

    status = Column(String, default="PENDING", nullable=False) 
    realized_pnl = Column(Float, default=0.0)

    activated_at = Column(DateTime, nullable=True) 
    closed_at = Column(DateTime, nullable=True)    

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
    
    diagnostic_data = Column(String, nullable=True)

    # --- MAS UPGRADE COLUMNS ---
    mas_executive_brief = Column(String, nullable=True)
    mas_approval_status = Column(String, default="PENDING", nullable=False)
    # conviction: TAKE/PASS -- the calibrated gate's real state (decision_
    # engine.py, v2 rebuild 2026-09-11). Rows written before that rebuild may
    # still hold the old TAKE_PREMIUM/TAKE_STANDARD/PASS values (v1's
    # committed historical record, evaluated as-is rather than migrated --
    # see CANON.md/AGENT_LOG.md, Kabroda AI Brain repo, 2026-09-15). mas_
    # approval_status alone (APPROVED/STAND_DOWN) collapses either tier value
    # into the same value; this is the finer read, needed by anything (the
    # Brain project's read API) that wants the real state, not just approved-
    # or-not.
    conviction = Column(String, nullable=True)
    tier = Column(String, nullable=True)  # always None now (v2 retired tiers, 2026-09-11); older rows may hold PREMIUM | STANDARD
    formatted_newsletter = Column(String, nullable=True)
    target_hit = Column(String, nullable=True)   # T1 | T2 | T3 | STOP — the target the trade CLOSED AT
    structure_reasoning = Column(String, nullable=True)  # JSON: Trade Structure Analyst audit trail

    # --- W-9 TRADE-LIFECYCLE MONITOR COLUMNS ---
    # entry_filled_at: timestamp when price crossed entry_price during the session window.
    #   NULL = price never reached entry — this setup is a candidate for EXPIRED status.
    #   (activated_at exists as an orphaned column from an earlier design; never used — left alone)
    entry_filled_at = Column(DateTime, nullable=True)

    # session_expires_at: end of the valid NY Futures session window (8:30 AM – ~3:00 PM ET).
    #   A setup not filled by this time → status = EXPIRED, realized_pnl = null.
    session_expires_at = Column(DateTime, nullable=True)

    # max_target_reached: the FURTHEST price target ever touched, even after the trade was exited.
    #   Distinct from target_hit (which is the exit target). Used for target-optimization data:
    #   "system exited at T1 but price reached T3 on 80% of those sessions."
    #   Values: NONE | T1 | T2 | T3. NULL on open/expired trades.
    max_target_reached = Column(String, nullable=True)

    # t2_reached / t3_reached: persistent observation flags for target-optimization analysis.
    #   Set TRUE when price reaches T2 or T3 even if the trade was already closed at T1.
    #   Allows the auditor to ask: "how often does price continue past the exit target?"
    t2_reached = Column(Boolean, default=False, nullable=False, server_default="0")
    t3_reached = Column(Boolean, default=False, nullable=False, server_default="0")

    # is_canonical: TRUE = production-quality BTC/USDT record from 2026-05-27 onward.
    #   All dashboard / auditor / performance / lifecycle queries filter to is_canonical=TRUE.
    #   FALSE = legacy data (multi-symbol era, placeholder PnL, pre-track-record rows).
    #   Auto-set TRUE at creation for any BTC/USDT record. Historical set: IDs 74–90 (13 rows).
    is_canonical = Column(Boolean, default=False, nullable=False, server_default="0")

    # session_timeframe: which system generated this record.
    #   "15M" (default) = standard NY-session 15M system via MAS.
    #   "4H" = 4H BOS candidate detected by gravity engine.
    #   "1H" = 1H BOS candidate detected by gravity engine.
    session_timeframe = Column(String, nullable=True, default="15M")

    # --- TARGET LOGIC AUDIT FIELDS ---
    # These fields are written only by the corrected target/stop construction (v2+).
    # v1 rows have NULL on all of these. Audit-AI must filter on the exact version tag —
    # v2/v3/v4 rows have DIFFERENT SHAPES and must never be pooled together:
    #   'v1' = original broken (Class 0 / DAILY_PIVOT cascade targets) — excluded from all audit.
    #   'v2' = corrected equal-leg staged targets (T1/T2/T3 all populated). Legacy rows only,
    #          frozen at the 2026-07-01 single-target cutover — no new v2 rows written.
    #   'v3' = single structural target (T1 populated, T2/T3 always NULL by design — this
    #          was the v3 shape, not missing data). Legacy rows only, frozen at the 2026-07-04
    #          v4 cutover (stop-selection confirmed broken via real 2026-07-03 examples;
    #          see WORK_LOG.md) — no new v3 rows written.
    #   'v4' = windowed nearest-pivot stop (recency-bounded to a per-TF window empirically
    #          chosen via mtf_backtest_lab.py --window-test: 5 calendar days for 4H, 2 for 1H;
    #          no heat/touch/departure strength gate) + Fibonacci-staged T1/T2/T3
    #          (1.0x/1.618x/2.618x of the entry-to-stop leg). T2/T3 ALWAYS populated
    #          (unlike v3). htf_anchor_type/htf_anchor_price now describe the STOP's pivot
    #          source (STOP_PIVOT | ATR_FALLBACK), not a target-side opposing zone as in v2/v3.
    #          Current logic as of 2026-07-04.
    target_logic_version = Column(String, nullable=True, default="v1")
    target_too_small_flag = Column(Boolean, default=False)               # audit-only; T1 < 1.5x ATR — never gates trade
    htf_anchor_type = Column(String, nullable=True)                      # e.g. 'BULL_WAVE_3', 'DAILY_PIVOT', 'FIB_FALLBACK'
    htf_anchor_price = Column(Float, nullable=True)                      # price of the higher-TF level that set the target
    energy_grade = Column(String, nullable=True)                         # STRONG/MODERATE/WEAK at detection time

    # kinematic_grade: PRIMED/TANGLED/OVEREXTENDED, the 15M JEWEL's own market-state formula
    # (BBWP/PMARP/EMA9-55 ribbon based), ported to 4H/1H as a SECOND, purely observational
    # signal alongside energy_grade. RECORD-ONLY (2026-07-05 decision) -- neither this nor
    # energy_grade gates candidate creation. Backtested against v4-consistent trade
    # construction (N=167 1H, N=177 4H): no clean, reliable signal at current sample sizes
    # on either formula for either timeframe (kinematic_grade is actually backwards on 4H --
    # OVEREXTENDED outperforms PRIMED). Revisit enforcement only once real production data
    # clears N>=30 per timeframe with a stable signal -- see WORK_LOG.md 2026-07-05 entry.
    # NULL on 15M rows (they don't go through the 4H/1H detectors that compute this).
    kinematic_grade = Column(String, nullable=True)

    # macro_bias: BULLISH/BEARISH/NEUTRAL, battlebox_pipeline._calculate_weekly_force()
    # (21-day vs 7-day daily SMA crossover), reused directly from the 15M system.
    # Backtested (2026-07-06, v4-consistent construction): 1H aligned-with-bias signals
    # clearly outperform counter-trend (58.3%/+0.257R vs 46.4%/-0.028R, N=84/69) -- HARD
    # GATE on 1H: counter-trend candidates are never written. 4H is INVERTED in the same
    # backtest (counter-trend outperforms aligned) -- record-only, NOT enforced, since
    # blocking would remove the currently-winning subset. See WORK_LOG.md 2026-07-06.
    macro_bias = Column(String, nullable=True)

    # weekly_200sma_position: ABOVE/BELOW/AT, battlebox_pipeline._fetch_weekly_200sma()
    # + the same +-0.5% threshold _compute_mtf_structural_snapshot() already uses.
    # RECORD-ONLY on both 4H/1H -- not independently backtested (would need ~1400+ days
    # of daily history to test rigorously); revisit once real production data accumulates.
    weekly_200sma_position = Column(String, nullable=True)

    # --- RUNNER MECHANIC (SHADOW MODE, 2026-07-06) -- 15M ONLY, RECORD-ONLY ---
    # At a real T1 close, ledger_closing_engine.py's Phase 2 also seeds these fields
    # and Phase 3B ("Shadow Runner Tracking") continues walking 1m candles forward,
    # trailing a stop toward a 15m EMA21 (never loosening past breakeven) and
    # resolving against a STOP touch, T3 touch, or a 5-day time cap. The REAL
    # status/realized_pnl/closed_at fields are never touched by this -- shadow_runner_*
    # only models what a "close 50% at T1, run the rest" mechanic would have produced,
    # for comparison against the real, already-recorded T1 outcome before ever
    # considering flipping this live. NULL/False on every row until its own T1 hits
    # after this feature's deploy (no backfill of pre-existing T1 rows).
    shadow_runner_active = Column(Boolean, default=False, server_default="0")
    shadow_runner_stop = Column(Float, nullable=True)
    shadow_runner_ema21 = Column(Float, nullable=True)
    shadow_runner_bucket_ts = Column(DateTime, nullable=True)
    shadow_runner_bucket_close = Column(Float, nullable=True)
    shadow_runner_last_scan_ts = Column(DateTime, nullable=True)
    shadow_runner_closed_at = Column(DateTime, nullable=True)
    shadow_runner_exit_reason = Column(String, nullable=True)  # STOP | T3 | TIME_CAP
    shadow_runner_leg2_r = Column(Float, nullable=True)
    shadow_runner_blended_r = Column(Float, nullable=True)

    # --- RUNNER MECHANIC (LIVE, 2026-08-30) -- 15M ONLY. SUPERSEDED
    # 2026-09-07 -- see the DEPRECATED note at this migration's ALTER
    # TABLE block above; CLEAN_REPORT.md's later, real audit validated a
    # different, tier-differentiated 50/50 rule instead, now the source
    # of truth (executor_live_engine.py). Historical record below is
    # accurate for what WAS validated at the time, kept for context. ---
    # The shadow_runner_* columns above modeled "close 50% at T1, run the
    # rest" (2026-07-06) as a record-only comparison against a real ledger
    # that closed 100% at T1 -- KABRODA_REBUILD_SPEC.md SS6 later validated a
    # DIFFERENT split (30% at T1, fixed runner-stop, 70% to T3) as the actual
    # winning management rule, beating both 50/50 and 100%-at-T1 in the
    # calibration backtest. Found 2026-08-30: the real status/realized_pnl
    # fields were still closing 100% at T1 -- the rejected alternative, not
    # the validated rule -- with the shadow tracker still only modeling the
    # OTHER rejected alternative. Neither matched what was actually
    # validated. These columns make the validated rule the real, live
    # mechanic: ledger_closing_engine.py's Phase 2 sets them at a T1 touch
    # and status/realized_pnl/closed_at are now only set when the runner leg
    # itself resolves (runner_stop touch, T3 touch, or session-open time cap).
    # shadow_runner_* above is left in place (legacy rows still resolve via
    # Phase 3B) but no longer seeded at new T1 touches -- superseded, not
    # deleted.
    runner_active = Column(Boolean, default=False, server_default="0")
    runner_stop = Column(Float, nullable=True)          # fixed level: entry -+ 0.15*box, set once at T1
    runner_started_at = Column(DateTime, nullable=True)  # candle ts of the T1 touch that opened the runner leg
    t1_leg_r = Column(Float, nullable=True)              # 0.30 * (T1's R relative to the original stop) -- the locked-in leg

    # --- MTF CONFLUENCE CAPTURE (2026-07-09) -- 4H/1H ONLY, RECORD-ONLY ---
    # At candidate-creation time, gravity_engine.py's two detectors call
    # mtf_confluence_scanner.run_mtf_confluence_scan() once and stash the live
    # 5-TF read here -- the same function that already powers Market Radar's
    # bundled scan and the new standalone /api/confluence view. Answers "did
    # the wider confluence read agree or oppose this specific candidate's
    # bias" for audit_ai.py's H10_TF_AGREEMENT hypothesis. NULL on 15M rows.
    dominant_direction = Column(String, nullable=True)   # BULLISH / BEARISH / NEUTRAL, from the scanner at fire time
    confluence_score = Column(Integer, nullable=True)    # 0-5 timeframes aligned, from the scanner at fire time

    # --- REVIN SUITE CAPTURE (2026-07-15) -- 4H/1H ONLY, RECORD-ONLY ---
    # Extracted from the same mtf_confluence_scanner run that populates
    # dominant_direction/confluence_score above. Uses the candidate's own
    # timeframe's Revin data (4H for 4H candidates, 1H for 1H candidates).
    # RECORD-ONLY -- feeds audit_ai.py's Revin alignment hypothesis, does
    # not gate candidate creation. NULL on 15M rows.
    revin_ribbon_zone = Column(String, nullable=True)     # ABOVE_MIDLINE / BELOW_MIDLINE / AT_BAND / UNKNOWN
    revin_midline_price = Column(Float, nullable=True)     # Revin Ribbons midline price (S/R level)
    rmo_score = Column(Float, nullable=True)               # RMO momentum score (-100 to +100)
    rmo_state = Column(String, nullable=True)              # BULLISH / BEARISH / NEUTRAL
    rwp_squeeze = Column(Boolean, nullable=True)           # RWP squeeze active (confirms compression)

# MtfReading ("Morning Brief" history) removed 2026-08-30 -- its only writer
# was market_radar.py's scan_sector(), which stopped populating it alongside
# the rest of the old confluence vote-tally purge. Zero readers anywhere
# (grepped). The underlying mtf_readings SQLite table is left in place (no
# migration framework -- see the "Database Schema Notes" section of
# CLAUDE.md), just unmapped.

# ---------------------------------------------------------
# TRADE PLAN (KABRODA_COM_TRADE_PLAN_SPEC.md SS3/SS5, 2026-08-31)
# One plan per session, generated once at the 8:00 CT (13:00 UTC) lock,
# never re-generated intraday -- the anti-flip-flop rule (SS1). State
# transitions are one-way. This is a NEW, additive object: it does not
# replace or feed CampaignLog.stop_loss / any R-multiple math (see
# stop_planner.py's header and docs/STOP_BASIS_ANSWER.md in the Kabroda AI
# Brain repo -- confirmed directly with Andy, 2026-08-31, before this table
# existed). management describes the VALIDATED rule already running in
# ledger_closing_engine.py (30% at T1, fixed runner-stop, 70% to T3, same
# both tiers) -- the spec's own first draft said something different
# (tier-dependent, stop-to-breakeven); caught as a real spec/code mismatch
# and corrected in the Brain repo (commit d8a33ce) rather than silently
# picking one. This table's own status vocabulary — NO_PLAN | WAITING |
# ARMED | VETOED | FILLED | STOPPED | DONE (REENTRY_ARMED retired 2026-09-15,
# unreachable since the SS8 re-entry chain was deleted) — is unrelated
# to CampaignLog.status (PENDING/CLOSED_WIN/CLOSED_LOSS/...); don't conflate
# the two state machines.
# ---------------------------------------------------------
class TradePlan(Base):
    __tablename__ = "trade_plans"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    date_key = Column(String, index=True, nullable=False)
    session_id = Column(String, nullable=False)

    status = Column(String, default="NO_PLAN", nullable=False)
    direction = Column(String, nullable=True)     # LONG | SHORT | None (NO_PLAN)
    tier = Column(String, nullable=True)           # always None now (v2 retired tiers, 2026-09-11); older rows may hold PREMIUM | STANDARD

    # 2026-09-06 (DeepSeek's queued ask, Kabroda AI Brain repo AGENT_LOG.md,
    # 12:45 CT): persists the SAME lock-time gate reading GateLog.fuel_state/
    # htf_aligned already capture (decision_dict["fuel_verdict"]/
    # ["htf_aligned"], set once at session lock by run_mas_analysis() --
    # NOT recomputed at the later real cross, which is a genuinely
    # different moment handled separately by fuel_at_cross above).
    # Persisting these (previously transient-only, see trade_plan.py's
    # build_trade_plan()) is what lets classify_alignment()'s email line
    # survive from the LOCK email through to the ARMED email via the same
    # TradePlan row -- deliberately the LOCK-time value, not a fresh cross-
    # time one, because DeepSeek's own T3-correlation numbers (36.4% fully-
    # aligned vs 20.8% partial) were computed against this exact lock-time
    # field; a fresher cross-time reading would show a number whose
    # relationship to T3 outcomes has never actually been validated.
    fuel_verdict = Column(String, nullable=True)   # FUELED | CONFLICTED | NO_FUEL | NO_PUSH | UNKNOWN | None
    htf_aligned = Column(Integer, nullable=True)   # 0-2, count of {1H, 4H} trends agreeing with direction
    # Same lock-time snapshot, same reasoning -- Andy's wording spec for
    # the email (DeepSeek relay, 2026-09-06 15:30 CT) shows the actual
    # trend reads, not just the aligned count.
    trend_1h = Column(String, nullable=True)       # BULLISH | BEARISH | None
    trend_4h = Column(String, nullable=True)
    # v2 gate (2026-09-11): the 4H RSI(14) Wilder value frozen at THIS
    # session's lock (battlebox_pipeline.py's "RSI AT LOCK" capture) --
    # same lock-time-snapshot reasoning as fuel_verdict/htf_aligned/trend_1h/
    # trend_4h above, and the same reason it must be persisted here rather
    # than recomputed later: advance_waiting_plan() needs THIS value, not a
    # fresh one, when the real cross confirms a side and re-checks the gate
    # (decision_engine.py's own gate reads it from levels["rsi_4h_at_lock"]
    # at the moment of the cross for the same reason -- see that file's
    # header comment on why RSI is frozen-at-lock while Krown Cross is not).
    rsi_4h_at_lock = Column(Float, nullable=True)

    entry_mode = Column(String, nullable=True)     # TRIGGER_AT_LEVEL | RETEST_LIMIT_AT_LINE, set at commit
    trigger_price = Column(Float, nullable=True)
    commit_after = Column(DateTime, nullable=True)  # anchor_time + 45min (08:45 CT / 09:45 ET open-window rule)

    # Execution stop. v1 (2026-09-08 through 2026-09-11) had this TIER-
    # SPECIFIC: PREMIUM used stop_planner.py's 24h core-zone stop, STANDARD
    # used decision_engine.py's r30-based formula as a real execution stop.
    # v2 (2026-09-11 rebuild) retired the tier split entirely -- ONE stop
    # formula for every trade now (r30 edge -+ STOP_BUFFER_BOX*box), the
    # same one that used to be STANDARD-only; stop_planner.py's plan_stop()
    # (the zone stop) has zero real call sites left anywhere in the codebase
    # (confirmed 2026-09-15). NOT CampaignLog.stop_loss (a third, separate,
    # unchanged r30-based field -- see the table docstring above).
    stop_price = Column(Float, nullable=True)
    stop_basis = Column(String, nullable=True)
    stop_dist_atr = Column(Float, nullable=True)
    # v2: identical to stop_price now (both are the same r30-based formula) --
    # kept as its own column for audit/comparison purposes and because it's
    # still computed and returned separately by trade_plan.py's _build_
    # waiting_plan()/advance_waiting_plan(). Predates v2: under v1 this was
    # the candidate that got swapped into stop_price only if the real cross
    # confirmed STANDARD (tier unknown at generation); no longer a
    # meaningful distinction now that there's only one formula.
    stop_price_r30 = Column(Float, nullable=True)

    t1 = Column(Float, nullable=True)
    t2 = Column(Float, nullable=True)
    t3 = Column(Float, nullable=True)
    management = Column(String, nullable=True)      # human-readable rule text for the brief

    fuel_requirement = Column(String, nullable=True)
    rr_floor_ok = Column(Boolean, nullable=True)
    rr_ratio = Column(Float, nullable=True)

    no_plan_reason = Column(String, nullable=True)   # populated when status == NO_PLAN
    plan_text = Column(String, nullable=True)         # the rendered pre-commit brief (SS4)

    # --- intraday state, set by one-way transitions only (SS5) ---
    cross_time = Column(DateTime, nullable=True)
    fuel_at_cross = Column(String, nullable=True)    # FUELED | CONFLICTED | NO_FUEL
    fill_time = Column(DateTime, nullable=True)
    fill_price = Column(Float, nullable=True)
    faked_first = Column(Boolean, nullable=True)
    stopped_time = Column(DateTime, nullable=True)

    reentry_used = Column(Boolean, default=False, nullable=False, server_default="0")
    reentry_cross_time = Column(DateTime, nullable=True)
    reentry_fill_price = Column(Float, nullable=True)

    # The site displays THIS, not a new opinion (SS5) -- every transition
    # writes a plain-English reason here.
    last_transition_reason = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


# ---------------------------------------------------------
# TRAVELER PLAN (Phase 2, 2026-09-15, CC_WORK_ORDER_PHASE2.md) -- GATE_
# TRAVELER's own D1/D2 plan object, the parallel to TradePlan above for the
# traveler-candidate lineage. Created alongside TradePlan at the SAME
# session lock (kabroda_mas_flow.py), watching the SAME BO/BD/r30/rsi-at-
# lock levels, but with GATE_TRAVELER's own taken-gate (trigger-touch-fill +
# tercile-skip on RSI-4h-at-cross -- CC_HANDOFF_SITE_INTEGRATION.md §2-D1,
# rulings logged fcfb19a/74344cd in the Kabroda AI Brain repo; D2 restored
# 2026-09-22, CC_WORK_ORDER_D2_RESTORE_TRIGGER_LIMIT.md, see gate_traveler.py's
# own header) instead of v1/v2's Krown-Cross/RSI-zone/fuel gate.
#
# A SEPARATE table and a SEPARATE polling loop (traveler_plan_engine.py,
# not trade_plan_engine.py) on purpose, not a mode flag bolted onto
# TradePlan: (1) the fill mechanism is genuinely different -- a resting
# limit sits AT THE TRIGGER after the cross and fills on ANY SUBSEQUENT
# WICK TOUCH (gate_traveler.py::advance_waiting_touch(), restored 2026-09-22
# to match the measured basis, TF_CROSS +0.1160R taken-only/PASS 5/5); (2) the
# taken/journey-end window can span MULTIPLE DAYS (opposite-trigger confirmed
# close or cross+7d, journey_recipes.py:190,225-226) -- unlike TradePlan,
# which is scoped to and expires with its own single session, a
# WAITING_TOUCH row here must keep being polled across session/day
# boundaries until the trigger touch fills, the opposite trigger breaks, or
# the 7-day cap passes. date_key/session_id below are for
# audit/join back to the SAME SessionLock/TradePlan row this was created
# alongside -- the polling loop itself does NOT scope by "is this session
# still today," only by this row's own status and journey_cap_at/
# opposite_trigger fields.
# ---------------------------------------------------------
class TravelerPlan(Base):
    __tablename__ = "traveler_plans"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    date_key = Column(String, index=True, nullable=False)
    session_id = Column(String, nullable=False)

    # WAITING_CROSS -> TERCILE_SKIPPED (terminal) | WAITING_TOUCH
    #               -> FILLED -> STOPPED | DONE (terminal)
    #               -> DONE (terminal -- journey ended with no trigger touch fill)
    # See traveler_plan_engine.py for the full transition table.
    status = Column(String, default="WAITING_CROSS", nullable=False)
    direction = Column(String, nullable=True)          # LONG | SHORT, set at the cross

    breakout_trigger = Column(Float, nullable=True)
    breakdown_trigger = Column(Float, nullable=True)
    r30_high = Column(Float, nullable=True)              # needed at the cross to compute the r30-edge stop
    r30_low = Column(Float, nullable=True)
    box = Column(Float, nullable=True)                  # bo - bd, frozen at lock
    stop_price = Column(Float, nullable=True)           # r30 edge -+ 0.12*box -- SAME formula as v1/v2 (decision_engine.STOP_BUFFER_BOX)
    t1_price = Column(Float, nullable=True)             # trigger +- 1.0*box -- E1's full-exit target
    rsi_4h_at_lock = Column(Float, nullable=True)        # same frozen lock-time value TradePlan.rsi_4h_at_lock carries -- audit/display only, NOT read by the skip or F_A (see rsi_4h_at_cross)
    rsi_4h_at_cross = Column(Float, nullable=True)       # 2026-09-21: closed-4H-bars-at-the-cross RSI, the actual DP0/measured-basis value -- gate_traveler.py::rsi_at_cross(). The tercile skip and F_A read THIS field, not rsi_4h_at_lock (CC_WORK_ORDER_D1_RSI_AT_CROSS.md)

    # 2026-10-07 P0 fix (Andy directive 08:28 CT, Kabroda AI Brain AGENT_LOG.md
    # commit 6676c1c): WAITING_CROSS previously had NO expiration at all --
    # a plan created at one day's lock would sit in WAITING_CROSS forever if
    # price never crossed, and a LATER day's price action could "cross" its
    # own stale, days-old frozen levels (the real 2026-10-02 -> 2026-10-07
    # incident, traveler_plans.id=16). Frozen ONCE at creation (kabroda_mas_
    # flow.py::_inject_traveler_plan_to_database()) from that session's own
    # real SessionLock.lock_time via session_manager.next_lock_utc() -- the
    # next real 13:00/14:00 UTC lock, DST-correct, NOT a naive lock_time +
    # 24h (those differ by an hour on the two DST-transition days/year).
    # gate_traveler.py::advance_waiting_cross() reads this; once a plan
    # actually crosses (WAITING_TOUCH), this field no longer governs anything
    # -- journey_cap_at below (cross_time + 7d) takes over for the post-fill
    # D3 window, same "two different boundaries for two different phases"
    # split R1 re-arm's own rearm_entry_expires_at/journey_cap_at pair uses.
    # NOTE: CampaignLog.session_expires_at (a different table, dead V2-
    # retirement-era field, NY-equity-close semantics) is unrelated -- same
    # column name, different table, different meaning. Don't confuse them.
    session_expires_at = Column(DateTime, nullable=True)

    cross_time = Column(DateTime, nullable=True)
    cross_price = Column(Float, nullable=True)           # the confirmed cross bar's own close (audit only -- NOT the fill price)
    tercile_skipped = Column(Boolean, nullable=True)     # the HARD taken-gate filter -- see gate_traveler.py::tercile_skip()

    fill_time = Column(DateTime, nullable=True)
    fill_price = Column(Float, nullable=True)            # the resting limit's own trigger price -- the real GATE_TRAVELER fill price

    journey_cap_at = Column(DateTime, nullable=True)     # cross_time + 7d (journey_recipes.py JOURNEY_CAP)
    opposite_trigger = Column(Float, nullable=True)      # the untaken side's trigger -- a confirmed close through it ends the journey early

    last_transition_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # --- R1 RE-ARM (2026-10-06, Andy ruling 15:24 CT, Kabroda AI Brain repo
    # TRAVELER_D1_D2_D3_SPEC.md "R1 RE-ARM AMENDMENT" -- Arm A, same-lock-day
    # only; Arm B, the 7-day-journey-cap window, was measured but SHELVED,
    # not built). Fires only off a primary ExecutorOrder closing with
    # exit_reason=="C5_EXIT" specifically (not STOP/T1/TIME/BBWP_EXIT -- the
    # study's own population was C5_EXIT journeys only). A SEPARATE field
    # set, never overwriting the primary leg's own cross_time/fill_price/
    # etc. above -- those stay exactly what they were at the primary fill,
    # permanently, the historical record of that first trade. Own status
    # vocabulary (REARM_WATCH/REARM_TERCILE_SKIPPED/REARM_WAITING_TOUCH/
    # REARM_FILLED/REARM_EXPIRED/REARM_WINDOW_CLOSED), deliberately NOT the
    # primary's bare WAITING_TOUCH/FILLED strings reused on the same
    # `status` column -- same "distinct causes get distinct names"
    # convention this file already uses elsewhere (CLOSED_EXPIRED vs
    # CLOSED_ENTRY_CANCELED on ExecutorOrder, see that class's own history).
    rearm_status = Column(String, nullable=True)         # NULL until a primary C5_EXIT close fires REARM_WATCH
    # The REARM_WATCH window's own closing boundary (2026-10-11 fix, real
    # production incident -- see this file's own init_db() comment on the
    # backfill below for the full root cause). MUST be computed ONCE, at
    # the exact moment REARM_WATCH is entered (mgmt_e1_stack.start_rearm_
    # watch_if_eligible()), and read back here on every poll -- NEVER
    # recomputed fresh from session_manager.next_lock_utc(now_utc) on each
    # poll, which is what both polling call sites did before this fix. That
    # bug made the deadline a moving target (next_lock_utc() always returns
    # a point ~1 day ahead of whatever "now" it's given), so the check
    # inside gate_traveler.advance_rearm_watch() could never actually fire
    # -- REARM_WATCH stayed open indefinitely until a real re-cross
    # happened, instead of closing at the next lock as designed.
    rearm_watch_deadline = Column(DateTime, nullable=True)
    # The PRIMARY journey's own C5_EXIT close time, persisted at the moment
    # REARM_WATCH is entered (start_rearm_watch_if_eligible()), so the
    # re-arm's exhaustion-cleared check can anchor to it. Added 2026-11-08
    # per Antigravity's ruling (AGENT_LOG Session 4 Item 2): the clearing
    # check must evaluate only 1H/4H bars whose confirmed close is STRICTLY
    # AFTER the primary exit -- the primary's own pre-exit depressed RSI is
    # exactly the exhaustion state that must be allowed to clear. Same
    # "compute once at entry, read back every poll, never recompute" pattern
    # as rearm_watch_deadline immediately above (and the same 2026-10-11
    # production-incident lesson that pattern encodes). NULL until set.
    primary_exit_time = Column(DateTime, nullable=True)
    rearm_cross_time = Column(DateTime, nullable=True)
    rearm_cross_price = Column(Float, nullable=True)
    rearm_rsi_4h_at_cross = Column(Float, nullable=True)  # RE-CROSS RSI, NOT the primary's own rsi_4h_at_cross above -- F_A and the tercile re-check both read THIS value for the re-arm leg
    rearm_tercile_skipped = Column(Boolean, nullable=True)
    rearm_fill_time = Column(DateTime, nullable=True)
    rearm_fill_price = Column(Float, nullable=True)
    # The re-arm's OWN waiting-for-touch boundary -- 90 confirmed 5m bars
    # (7.5h) from rearm_cross_time, computed as wall-clock arithmetic the
    # same way journey_cap_at above is (cross_time + JOURNEY_CAP_SECONDS),
    # NOT a reuse of journey_cap_at itself -- a materially different, much
    # tighter window. See gate_traveler.py::REARM_TOUCH_CAP_SECONDS. A
    # filled re-arm trade's own D3 TIME exit still uses the ORIGINAL
    # journey_cap_at above, unchanged -- these are two different boundaries
    # for two different things, see TRAVELER_D1_D2_D3_SPEC.md's own
    # "re-anchored to re-fill... TIME = journey cap" wording.
    rearm_entry_expires_at = Column(DateTime, nullable=True)
    rearm_last_transition_reason = Column(String, nullable=True)


# ---------------------------------------------------------
# DECISION JOURNAL (PERFORMANCE AUDITOR FOUNDATION — DATA COLLECTION ONLY)
# ---------------------------------------------------------
class DecisionJournal(Base):
    __tablename__ = "decision_journal"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)
    timestamp = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    # MAS flow:      MAS_APPROVED / MAS_REJECTED / MAS_STAND_DOWN / MAS_WAITING
    # Market Radar:  GRADE_A / GRADE_B / STAND_DOWN
    decision_type = Column(String, nullable=False)

    confluence_score = Column(Integer, nullable=True, default=0)
    confluence_direction = Column(String, nullable=True, default="NEUTRAL")
    energy_status = Column(String, nullable=True, default="BUILDING")
    kinematic_grade = Column(String, nullable=True)   # PRIMED | OVEREXTENDED | TANGLED | UNKNOWN

    bo_price = Column(Float, nullable=True)
    bd_price = Column(Float, nullable=True)
    asset_price = Column(Float, nullable=True)

    session_date = Column(String, nullable=True)
    session_id   = Column(String, nullable=True)   # e.g. "us_ny_futures" — session TYPE label, not unique run id
    source       = Column(String, nullable=True)   # "mas_flow" | "market_radar"
    decision_reason = Column(String, nullable=True)

    # Outcome fields — null at creation, filled by the 4H gravity-engine task.
    outcome_price_4h = Column(Float, nullable=True)
    outcome_pct_move_4h = Column(Float, nullable=True)
    outcome_direction_correct = Column(Boolean, nullable=True)

    full_context_json = Column(String, nullable=True)


# ---------------------------------------------------------
# AGENT RUN LOG (PHASE 1 — COST INFRASTRUCTURE)
# Tracks every agent invocation: tokens, cost, status.
# Budget gate reads this table before any agent fires.
# ---------------------------------------------------------
class AgentRunLog(Base):
    __tablename__ = "agent_run_log"

    id = Column(Integer, primary_key=True, index=True)
    agent_name = Column(String, nullable=False, index=True)
    model = Column(String, nullable=False, default="claude-sonnet-4-6")
    triggered_by = Column(String, nullable=False)

    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    cache_read_tokens = Column(Integer, default=0)
    cache_write_tokens = Column(Integer, default=0)

    estimated_cost_usd = Column(Float, default=0.0)

    # SUCCESS | ERROR | BUDGET_BLOCKED
    status = Column(String, nullable=False)
    error_message = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# MACRO NARRATIVE LOG (PHASE 2 — CROSS-DAY NARRATIVE MEMORY)
# Stores the Elliott Wave structural context and the Senior
# Analyst's daily brief text. Tomorrow's Senior Analyst reads
# yesterday's row before writing, creating genuine continuity.
#
# Writers:
#   elliott_wave_specialist — updates wave parameters Sunday
#   senior_analyst          — writes narrative_text + tactical_text daily
#   performance_auditor     — writes performance_note Sunday
# ---------------------------------------------------------
class MacroNarrativeLog(Base):
    __tablename__ = "macro_narrative_log"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, nullable=False, index=True, default="BTC/USDT")
    date_key = Column(String, nullable=False, index=True)

    # "elliott_wave_specialist" | "senior_analyst"
    authored_by = Column(String, nullable=False)

    # Elliott Wave parameters — written by Elliott Wave Specialist
    wave_label = Column(String, nullable=True)           # e.g. "BEAR_WAVE_4_BOUNCE"
    wave_origin_date = Column(String, nullable=True)     # e.g. "2026-02-05"
    wave_origin_price = Column(Float, nullable=True)     # e.g. 60055.00
    wave_target_price = Column(Float, nullable=True)     # e.g. 80632.00
    wave_day_count = Column(Integer, nullable=True)      # days since wave_origin_date
    completion_pct = Column(Float, nullable=True)        # % to wave_target_price
    invalidation_price = Column(Float, nullable=True)    # where this wave count dies

    # Specialist reasoning — written by Elliott Wave Specialist
    wave_status = Column(String, nullable=True)          # IN_PROGRESS | CONFIRMED | PENDING | QUESTIONABLE
    wave_reasoning = Column(String, nullable=True)       # Full EWT structural analysis with rule citations
    confirmation_condition = Column(String, nullable=True)  # Price events that confirm wave completion

    # Brief text — written by Senior Analyst
    narrative_text = Column(String, nullable=True)       # Part 1: the paragraph
    tactical_text = Column(String, nullable=True)        # Part 2: structured setup

    # Corrections — written by Performance Auditor
    performance_note = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# JewelSnapshotLog removed 2026-08-30 -- its only writer (jewel_specialist.py)
# is archived, and its only reader (main.py's /api/dashboard/jewel,
# /api/radar/snapshot, /api/narrative/latest jewel fields, kabroda_mas_flow.py's
# Senior Analyst context reader) are all removed alongside the jewel/confluence
# purge (grepped, zero live references left). The underlying jewel_snapshot_log
# SQLite table is left in place (no migration framework), just unmapped.

# NewsletterLog removed 2026-08-30 -- its only writer (publisher_crew.py) was
# archived when the Content Publishing Engine (Step 8 of the old MAS flow) was
# retired; the graded coded decision layer generates no newsletter. Its only
# reader (main.py's /api/dashboard/newsletters) is removed too. The underlying
# newsletter_log SQLite table is left in place, just unmapped.

# ---------------------------------------------------------
# SYSTEM AUDIT LOG (PERFORMANCE AUDITOR VAULT)
# Permanent home for weekly Performance Auditor output.
# Decoupled from MacroNarrativeLog — no dependency on a
# senior_analyst row existing. New table; created by
# Base.metadata.create_all(), no ALTER TABLE needed.
# ---------------------------------------------------------
class SystemAuditLog(Base):
    __tablename__ = "system_audit_log"

    id         = Column(Integer, primary_key=True, index=True)
    symbol     = Column(String,  index=True, nullable=False)
    date_key   = Column(String,  index=True, nullable=False)
    audit_md   = Column(String,  nullable=False)
    ran_successfully = Column(Boolean, default=True, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# INTERPRETER LOG (AUDITABILITY COVENANT)
# Persists every Bucket B interpreter's full output text,
# keyed to the session so it can be joined to CampaignLog
# and DecisionJournal for per-domain calibration queries.
#
# Writer: kabroda_mas_flow._log_interpreter() — called
#   immediately after each interpreter returns, fail-safe.
#   A row is written even on fail-open (output_text=None,
#   ran_successfully=False) so absences are visible.
#
# New table — picked up by Base.metadata.create_all() on
# deploy. No ALTER TABLE migration needed.
# ---------------------------------------------------------
class InterpreterLog(Base):
    __tablename__ = "interpreter_log"

    id               = Column(Integer, primary_key=True, index=True)
    symbol           = Column(String,  index=True, nullable=False)
    session_date     = Column(String,  index=True, nullable=False)  # date_key "YYYY-MM-DD"
    session_id       = Column(String,  index=True, nullable=False)  # e.g. "us_ny_futures"
    interpreter_name = Column(String,  index=True, nullable=False)  # "mtf_interpreter" | "gravity_interpreter"
    output_text      = Column(String,  nullable=True)               # Full prose — null if fail-opened
    ran_successfully = Column(Boolean, nullable=False, default=False)
    created_at       = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# KULTI LONG-TERM INVESTING MODULE (2026-07-07)
# Separate, advisory-only module -- BTC monthly-cadence buy-and-hold framework
# (Eric Crown's "KULTI" course, see WORK_LOG.md for full design rationale).
# Never auto-executes anything; "the framework flags WHEN, you decide HOW MUCH."
# ---------------------------------------------------------
class LtiCheckpoint(Base):
    """
    One frozen row per monthly LTI audit -- append-only, same write-once
    discipline as MacroNarrativeLog/InterpreterLog/SessionAuditLog. Never
    updated after creation.
    """
    __tablename__ = "lti_checkpoints"

    id         = Column(Integer, primary_key=True, index=True)
    symbol     = Column(String, nullable=False, default="BTC/USDT", index=True)
    date_key   = Column(String, nullable=False, index=True)  # "YYYY-MM" month key
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    # Raw component readings (Crown's 11-component KULTI stack, minus the
    # meta "Strong Buy Filter" which is the confluence count itself)
    bbwp                = Column(Float, nullable=True)
    bbwp_state          = Column(String, nullable=True)
    pmarp               = Column(Float, nullable=True)
    pmarp_state         = Column(String, nullable=True)
    rsi_weekly          = Column(Float, nullable=True)
    pct_below_high      = Column(Float, nullable=True)
    krown_cross_state   = Column(String, nullable=True)   # BULLISH_EXPANDING etc (JEWEL-style label)
    weekly_ema_trend    = Column(String, nullable=True)
    low_month_day_flag  = Column(Boolean, default=False)
    moon_phase_flag     = Column(Boolean, default=False)
    moon_phase_label    = Column(String, nullable=True)
    hash_ribbons_state  = Column(String, nullable=True)   # CAPITULATION | RECOVERY | NEUTRAL | UNAVAILABLE
    fear_greed_value    = Column(Integer, nullable=True)  # Pesto F&G proxy
    fear_greed_label    = Column(String, nullable=True)

    # Confluence engine output (Crown's Conviction Scale)
    accumulation_signals_firing = Column(Integer, default=0)
    distribution_signals_firing = Column(Integer, default=0)
    conviction_label            = Column(String, nullable=True)  # NO_ACTION|WATCH|EXECUTE|VERY_HIGH|GENERATIONAL

    # Kabroda-native additions (not in Crown's original course)
    wave_label_snapshot   = Column(String, nullable=True)   # from MacroNarrativeLog at audit time
    gravity_cross_confirm = Column(Boolean, default=False)
    nearest_macro_level   = Column(Float, nullable=True)


class LtiProtocol(Base):
    """
    The user's editable "One-Page Protocol" (Crown's 5-component + 3-rule
    checklist artifact) -- a mutable single row, matching how every other
    user-editable setting in this codebase works (e.g. UserModel via
    POST /account/settings), not an append-only log.
    """
    __tablename__ = "lti_protocol"

    id                 = Column(Integer, primary_key=True, index=True)
    universe           = Column(String, nullable=True, default="BTC")
    conviction_threshold = Column(Integer, default=4)   # user-chosen 3 / 4 / 5+
    drawdown_protocol  = Column(String, nullable=True)
    cash_floor_pct     = Column(Float, default=5.0)      # Crown's "Never-Fully-Out" floor
    residual_trim_pct  = Column(Float, default=15.0)     # Crown's "15% Residual Rule"
    updated_at         = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


# ---------------------------------------------------------
# COMPONENT 6 EXTENSION — DAILY PER-TRADE "WHY" DIGEST (2026-07-08)
# Pure deterministic fact-surfacing (Bucket A -- no LLM, no agent_core
# dependency, no cost). Companion to the ALREADY-EXISTING Audit-AI hypothesis
# ledger (harness/audit_runner.py + AuditSuggestionLog below, near
# SessionAuditLog) -- that engine checks aggregate statistical hypotheses
# (H1-H6) against SessionAuditLog (15M-only). This table covers the
# complementary need: a per-trade "why did this specific trade fire" record
# across ALL THREE timeframes (15M/1H/4H), reusing CampaignLog fields that
# already exist -- nothing invented, only surfaced and formatted.
# audit_ai.py has no import of anything that mutates trade construction, so
# it cannot touch a live parameter even by accident.
# ---------------------------------------------------------
class DailyAuditLog(Base):
    """
    One row per day. digest_json surfaces, per trade across 15M/1H/4H, WHY
    it fired (reusing already-populated fields -- mas_executive_brief/
    structure_reasoning for 15M; macro_bias/kinematic_grade/energy_grade/
    htf_anchor_type/htf_anchor_price for 4H/1H) -- nothing here is invented,
    only surfaced and formatted from what already exists on CampaignLog.
    """
    __tablename__ = "daily_audit_log"

    id                  = Column(Integer, primary_key=True, index=True)
    date_key            = Column(String, nullable=False, index=True)  # "YYYY-MM-DD"
    digest_json         = Column(String, nullable=False)
    trades_covered_15m  = Column(Integer, default=0)
    trades_covered_1h   = Column(Integer, default=0)
    trades_covered_4h   = Column(Integer, default=0)
    created_at          = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# SESSION AUDIT LOG (FORWARD-AUDIT LOOP — CANONICAL AUDIT RECORD)
# One row per MAS session decision. Write-once discipline:
#   - Frozen-at-decision columns set once when decision is made; never overwritten.
#   - Outcome columns (outcome_*) set once when trade resolves; never overwritten.
#   - outcome_set_at timestamps the back-fill.
#
# No hash chain (Adj. 2): single-operator system with no external auditor requiring
# cryptographic tamper evidence. The write-once column discipline is sufficient.
#
# Write paths:
#   - harness/audit_writer.write_decision_record()  — called from kabroda_mas_flow.py
#   - harness/audit_writer.backfill_outcome()       — called from ledger_closing_engine.py
#
# Both wrap their DB calls in try/except — a failed audit write never blocks the
# decision or close path. See Adjustment 3.
# ---------------------------------------------------------
class SessionAuditLog(Base):
    __tablename__ = "session_audit_log"

    id         = Column(Integer, primary_key=True, index=True)
    symbol     = Column(String, index=True, nullable=False)       # "BTC/USDT"
    date_key   = Column(String, index=True, nullable=False)       # "YYYY-MM-DD"
    session_id = Column(String, nullable=False)                   # "us_ny_futures"

    # Links to existing tables (soft FK — no ORM relationship declared)
    campaign_log_id      = Column(Integer, nullable=True)         # campaign_logs.id
    decision_journal_id  = Column(Integer, nullable=True)         # decision_journal.id
    jewel_snapshot_id    = Column(Integer, nullable=True)         # jewel_snapshot_log.id

    # ── FROZEN AT DECISION TIME (write-once; never overwritten after creation) ──
    decision_timestamp_utc = Column(DateTime, nullable=True)      # exact UTC moment MAS verdict produced
    approval_status        = Column(String,   nullable=True)      # APPROVED / STAND_DOWN / REJECTED / WAITING_FOR_15M
    bias                   = Column(String,   nullable=True)      # LONG / SHORT / NEUTRAL
    bo_trigger             = Column(Float,    nullable=True)      # breakout trigger at lock time
    bd_trigger             = Column(Float,    nullable=True)      # breakdown trigger at lock time
    box_size_pct           = Column(Float,    nullable=True)      # (bo - bd) / bo * 100, computed at decision time
    energy_status          = Column(String,   nullable=True)      # 1h_fuel_status at decision time
    kinematic_grade        = Column(String,   nullable=True)      # 15M JEWEL kinematic_grade
    jewel_gate_open        = Column(Boolean,  nullable=True)      # NY_OPEN JEWEL gate state
    jewel_conviction       = Column(String,   nullable=True)      # STRONG / MODERATE / WEAK
    kde_peaks_json         = Column(String,   nullable=True)      # kde_peaks list as presented to MAS (JSON)
    rag_memory_snapshot    = Column(String,   nullable=True)      # exact _fetch_cro_memory() return value — reused
                                                                  # reference, NOT a re-fetch. See audit_writer.py.
    agent_chain_json       = Column(String,   nullable=True)      # {"senior_analyst": <response text that passed JSON parse>}
    model_version          = Column(String,   nullable=True)      # model ID string at decision time
    entry_price            = Column(Float,    nullable=True)
    stop_loss              = Column(Float,    nullable=True)
    t1                     = Column(Float,    nullable=True)
    t2                     = Column(Float,    nullable=True)
    t3                     = Column(Float,    nullable=True)

    # ── BACK-FILLED AT RESOLUTION (write-once at resolution time; NULL until then) ──
    outcome_resolved_at_utc  = Column(DateTime, nullable=True)
    outcome_type             = Column(String,   nullable=True)    # CLOSED_WIN / CLOSED_LOSS / NO_TRIGGER /
                                                                  # EXPIRED / STAND_DOWN_SAVED /
                                                                  # STAND_DOWN_OVERCAUTIOUS / STAND_DOWN_UNRESOLVED
    outcome_direction_correct = Column(Boolean, nullable=True)    # True = price moved in declared direction
    realized_pnl_r           = Column(Float,   nullable=True)    # PnL in R units; NULL for stand-downs
    resolution_notes         = Column(String,  nullable=True)    # anomalies: manual close, slippage, etc.
    outcome_set_at           = Column(DateTime, nullable=True)   # when back-fill was written

    # ── INTRADAY MONITOR EXTENSION ──
    micro_state_lock = Column(String, nullable=True)  # micro_state (SWEET_ZONE/HOSTILE_CEILING/etc.) at decision time

    # ── MULTI-TF STRUCTURAL SNAPSHOT (Phase 1 — frozen at lock time; capture only) ──
    daily_21ema_direction      = Column(String,  nullable=True)  # SLOPING_UP / FLAT / SLOPING_DOWN
    daily_21ema_position       = Column(String,  nullable=True)  # ABOVE / AT / BELOW
    daily_21ema_distance_pct   = Column(Float,   nullable=True)  # (price - ema21) / ema21 * 100
    tf4h_200sma_position       = Column(String,  nullable=True)  # ABOVE / AT / BELOW (4H 200 SMA)
    tf4h_200sma_distance_pct   = Column(Float,   nullable=True)
    tf1h_200sma_position       = Column(String,  nullable=True)  # ABOVE / AT / BELOW (1H 200 SMA)
    tf1h_200sma_distance_pct   = Column(Float,   nullable=True)
    weekly_200sma_position     = Column(String,  nullable=True)  # ABOVE / AT / BELOW (weekly 200 SMA)
    weekly_200sma_distance_pct = Column(Float,   nullable=True)
    weekly_200sma_test_count   = Column(Integer, nullable=True)  # consecutive completed daily closes within 1% of weekly 200 SMA

    # ── COMPONENT 0 EXTENSION — additional audit fields frozen at decision time ──
    macro_structure_json      = Column(String,  nullable=True)  # JSON array of Elliott Wave label strings
    tf1h_trend                = Column(String,  nullable=True)  # BULLISH / BEARISH / NEUTRAL
    tf1h_rsi                  = Column(Float,   nullable=True)
    tf1h_adx_strength         = Column(String,  nullable=True)  # STRONG / MODERATE / WEAK
    tf4h_trend                = Column(String,  nullable=True)  # BULLISH / BEARISH / NEUTRAL
    tf4h_rsi                  = Column(Float,   nullable=True)
    tf4h_adx_strength         = Column(String,  nullable=True)  # STRONG / MODERATE / WEAK
    tf4h_macd_hist            = Column(Float,   nullable=True)
    daily_200sma_position     = Column(String,  nullable=True)  # ABOVE / AT / BELOW
    daily_200sma_distance_pct = Column(Float,   nullable=True)

    # ── CROWN SURGERY CUT 4 — BBWP/PMARP at decision time + RSI divergence placeholder ──
    bbwp_15m            = Column(Float,  nullable=True)   # BBWP percentile on 15M candles at lock time (0-100)
    bbwp_state          = Column(String, nullable=True)   # EXTREME_COMPRESSION / MODERATE_COMPRESSION / NEUTRAL / HIGH_EXPANSION / EXTREME_EXPANSION
    pmarp_15m           = Column(Float,  nullable=True)   # PMARP percentile on 15M candles at lock time (0-100)
    pmarp_state         = Column(String, nullable=True)   # EXTREME_DEPRESSED / MODERATE_DEPRESSED / NORMAL_DEVIATION / MODERATE_OVEREXTENDED / EXTREME_OVEREXTENDED
    rsi_divergence_type = Column(String, nullable=True, default="NONE")  # Phase 2 placeholder: NONE / HIDDEN_BULLISH / HIDDEN_BEARISH / REGULAR_BULLISH / REGULAR_BEARISH

    # ── AUDIT METADATA ──
    label_tier = Column(String, nullable=True)  # four-tier label at record time; updated at N milestones
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# TRIALS LOG (FORWARD-AUDIT LOOP — COMPARISONS-EVALUATED COUNTER)
# One row per replay, backtest, or binomial checkpoint run.
# This is the "trials spent" ledger. SELECT COUNT(*) WHERE
# against_n <= current_n gives the comparisons denominator
# for any multiple-comparisons correction.
#
# The hypothesis column is required for evidentiary integrity.
# An empty or NULL hypothesis auto-labels the row DATA_MINED —
# recording THAT a hypothesis was stated before testing, not
# that it was genuinely written before results were seen.
# Honesty is a human discipline this field cannot enforce. (Adj. 4)
#
# Write path: harness/binomial_checkpoint.py and any harness
# module that replays parameters against historical data.
# ---------------------------------------------------------
class TrialsLog(Base):
    __tablename__ = "trials_log"

    id            = Column(Integer, primary_key=True, index=True)
    logged_at_utc = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    # REPLAY / PARAMETER_SWEEP / BINOMIAL_CHECKPOINT / ABLATION / MANUAL
    test_type  = Column(String, nullable=False)

    # Written before looking at results. NULL/empty → candidate_status auto-set DATA_MINED.
    # This records existence of a stated hypothesis, not that it preceded result inspection.
    hypothesis = Column(String, nullable=True)

    config_json        = Column(String,  nullable=True)   # complete parameter set tested (JSON)
    against_n          = Column(Integer, nullable=True)   # resolved observations in dataset at test time
    against_date_range = Column(String,  nullable=True)   # "YYYY-MM-DD → YYYY-MM-DD"

    result_summary      = Column(String,  nullable=True)  # findings with N on every percentage
    result_accuracy_pct = Column(Float,   nullable=True)  # extracted numeric for querying
    result_n            = Column(Integer, nullable=True)

    # UNDER_REVIEW / ACTIVE_CANDIDATE / FORWARD_WATCH / PROMOTED / REJECTED / SUPERSEDED / DATA_MINED
    candidate_status = Column(String, nullable=True, default="UNDER_REVIEW")

    notes                  = Column(String,  nullable=True)
    promoted_at_utc        = Column(DateTime, nullable=True)
    promotion_forward_n    = Column(Integer,  nullable=True)  # forward sessions confirmed before promotion


# ---------------------------------------------------------
# MONITOR EVENT LOG (INTRADAY SESSION MONITOR — v1)
# One row per 15-minute poll during the active session window
# (lock_time → 4:00 PM ET). Observe-and-log only.
#
# Hard wall: no FK to session_locks or campaign_logs.
# No write to any live column. Every write is wrapped in
# try/except — a failed row never stops the monitor loop.
#
# New table — picked up by Base.metadata.create_all() on
# deploy. No ALTER TABLE migration needed.
# ---------------------------------------------------------
class MonitorEventLog(Base):
    __tablename__ = "monitor_event_log"

    id            = Column(Integer, primary_key=True, index=True)
    symbol        = Column(String,  index=True, nullable=False)  # "BTC/USDT"
    session_date  = Column(String,  index=True, nullable=False)  # "YYYY-MM-DD"
    session_id    = Column(String,  nullable=False)              # "us_ny_futures"
    poll_sequence = Column(Integer, nullable=False)              # monotonic 1 → ~28

    poll_timestamp = Column(DateTime, nullable=False)
    btc_price      = Column(Float,   nullable=True)
    pct_from_bo    = Column(Float,   nullable=True)   # ((price - bo) / bo) * 100
    pct_from_bd    = Column(Float,   nullable=True)   # ((price - bd) / bd) * 100
    mas_verdict    = Column(String,  nullable=True)   # STAND_DOWN / APPROVED / PENDING / UNKNOWN

    # Full computed state snapshot at this poll (JSON)
    state_snapshot_json = Column(String, nullable=True)

    # Transition events vs previous poll: [{variable, prior_state, new_state}, ...]
    transitions_json = Column(String,  nullable=True)
    any_transition   = Column(Boolean, default=False, nullable=False)
    transition_count = Column(Integer, default=0,     nullable=False)

    # Blocking condition state — re-derived at session start from session_audit_log
    conditions_active_json     = Column(String,  nullable=True)   # {cond_1, cond_2, cond_3, any_active}
    stand_down_conds_all_clear = Column(Boolean, default=False, nullable=False)
    consecutive_clears         = Column(Integer, default=0,     nullable=False)
    notification_sent          = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# ---------------------------------------------------------
# MONITOR CONFIG (NOTIFICATION GATE — v1)
# One row per monitored instrument (currently BTC only).
# Three gates must ALL clear before notifications can fire:
#   Gate A: 30+ resolved transition events (evidence threshold)
#   Gate B: human harness review confirms signal plausibility
#   Gate C: explicit human notification_enabled flag flip
# The monitor cannot enable itself. All three require human action.
#
# New table — picked up by Base.metadata.create_all() on
# deploy. No ALTER TABLE migration needed.
# ---------------------------------------------------------
class MonitorConfig(Base):
    __tablename__ = "monitor_config"

    id         = Column(Integer, primary_key=True, index=True)
    config_key = Column(String, unique=True, nullable=False)   # "btc_session_monitor"

    # Gate A: minimum resolved-session transition events before notifications unlock
    gate_a_min_events = Column(Integer, default=30, nullable=False)

    # Gate B: human harness review confirming signal quality
    gate_b_harness_reviewed = Column(Boolean, default=False, nullable=False)
    gate_b_reviewed_at      = Column(DateTime, nullable=True)
    gate_b_reviewed_by      = Column(String,   nullable=True)

    # Gate C: explicit human enable
    notification_enabled = Column(Boolean, default=False, nullable=False)
    enabled_at           = Column(DateTime, nullable=True)
    enabled_by           = Column(String,   nullable=True)

    # Notification behaviour
    confirmation_polls        = Column(Integer,  default=2,  nullable=False)  # 2 consecutive clean polls required
    cooldown_hours            = Column(Integer,  default=4,  nullable=False)  # max 1 notification per N hours
    last_notification_sent_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


# ---------------------------------------------------------
# AUDIT SUGGESTION LOG (AUDIT-AI WEEKLY LEDGER)
# Stores hypothesis-level suggestions generated by harness/audit_runner.py.
# Written only when N_supporting >= 30 for a given hypothesis.
# Never modifies live parameters — observe and suggest only.
# Authority cap: harness/audit_runner.py WRITES HERE ONLY.
# New table — picked up by Base.metadata.create_all() on deploy.
# ---------------------------------------------------------
class AuditSuggestionLog(Base):
    __tablename__ = "audit_suggestion_log"

    id                        = Column(Integer, primary_key=True, index=True)
    logged_at                 = Column(DateTime, nullable=False)
    sessions_analyzed_n       = Column(Integer, nullable=False)
    sessions_with_outcomes_n  = Column(Integer, nullable=False)
    hypothesis_id             = Column(String, nullable=False, index=True)   # H1–H6
    hypothesis_text           = Column(String, nullable=False)
    current_param_label       = Column(String, nullable=True)
    tested_param_label        = Column(String, nullable=True)
    actual_win_rate           = Column(Float,  nullable=True)
    counterfactual_win_rate   = Column(Float,  nullable=True)
    relative_improvement_pct  = Column(Float,  nullable=True)
    tier_label                = Column(String, nullable=False)
    n_supporting              = Column(Integer, nullable=False)
    suggestion_text           = Column(String, nullable=False)
    consecutive_runs_surfaced = Column(Integer, default=1, nullable=False)
    status                    = Column(String, default="OPEN", nullable=False)  # OPEN / OWNER_REVIEWED / ACTED_ON / DISMISSED


class SystemAnalysisReport(Base):
    __tablename__ = "system_analysis_reports"
    id = Column(Integer, primary_key=True, index=True)
    analysis_id = Column(String, unique=True, index=True, nullable=False)
    query = Column(String, nullable=False)
    status = Column(String, default="PENDING", nullable=False)
    report_json = Column(String, nullable=True)
    error_message = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


# SignalAccuracyLog, SystemAlertLog, SignalHealthLog, SignalWeight,
# AccuracyReport removed 2026-08-28 -- confirmed zero references anywhere in
# the live app (writer scripts, e.g. signal_accuracy_tracker.py, were already
# archived 2026-08-17; nothing ever read these tables either). Andy's call:
# "safe to pull out and get out of the way." No data existed to lose --
# tables were never written to in production.


class SignalPerformanceLog(Base):
    """Full indicator state snapshot at signal time, with outcome tracking.

    One row per signal analyzed. The indicator_snapshot column stores the
    complete multi-TF indicator state as JSON. Individual columns (confluence_score,
    jewel_gate_open, etc.) are extracted for queryable analysis.

    Idempotency: (source, symbol, direction, signal_timestamp) is unique.
    Duplicate POSTs with the same values silently return the existing row.
    """
    __tablename__ = "signal_performance_log"

    id = Column(Integer, primary_key=True, index=True)

    # Signal identity
    source = Column(String, nullable=False)             # "meta_signals" | "kabroda_radar"
    symbol = Column(String, nullable=False, index=True) # "BTC/USDT" (normalized)
    direction = Column(String, nullable=False)          # "LONG" | "SHORT"
    entry_price = Column(Float, nullable=True)
    stop_price = Column(Float, nullable=True)
    tp1_price = Column(Float, nullable=True)
    tp2_price = Column(Float, nullable=True)
    tp3_price = Column(Float, nullable=True)
    signal_timeframe = Column(String, nullable=True)    # "15M" | "1H" | "4H" | etc.

    # Price action regime at signal time
    price_action_regime = Column(String, nullable=True)  # TRENDING | RANGING | COMPRESSING | EXPANDING

    # Full indicator state (JSON blob — all TFs, all indicators)
    indicator_snapshot = Column(Text, nullable=True)

    # Composite signals (extracted for queryable analysis)
    confluence_score = Column(Integer, nullable=True)
    dominant_direction = Column(String, nullable=True)
    conviction = Column(String, nullable=True)
    jewel_gate_open = Column(Boolean, nullable=True)
    jewel_direction = Column(String, nullable=True)
    jewel_conviction = Column(String, nullable=True)
    jewel_summary = Column(String, nullable=True)

    # Gravity (for BTC)
    nearest_support = Column(Float, nullable=True)
    nearest_resistance = Column(Float, nullable=True)

    # Kabroda read / analysis text
    kabroda_read = Column(Text, nullable=True)

    # Outcome (set after the move plays out)
    outcome_tp1_hit = Column(Boolean, nullable=True)
    outcome_tp2_hit = Column(Boolean, nullable=True)
    outcome_tp3_hit = Column(Boolean, nullable=True)
    outcome_stop_hit = Column(Boolean, nullable=True)
    outcome_max_favorable_pct = Column(Float, nullable=True)
    outcome_max_adverse_pct = Column(Float, nullable=True)
    outcome_price_action = Column(String, nullable=True)  # "UP" | "DOWN" | "SIDEWAYS"
    outcome_checked_at = Column(DateTime, nullable=True)

    # Post-mortem
    post_mortem = Column(Text, nullable=True)

    # Timestamps
    signal_timestamp = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


# ---------------------------------------------------------
# UNIFIED AUDIT SYSTEM (2026-07-18) -- Phase 1
# candle_history / decision_log / decision_gauge_reading
#
# Full design history in UNIFIED_AUDIT_SYSTEM_PLAN.md (v1.0-v1.6). Dual-write:
# these tables are additive and run alongside session_audit_log/campaign_logs,
# which remain the source of truth until Phase 3. Nothing here changes any
# live behavior -- write-only, no code anywhere reads these tables to gate
# a decision. New tables, no ALTER TABLE migration needed.
#
# Soft FKs only (campaign_log_id, session_audit_log_id, decision_id) --
# no ORM relationship declared, matching SessionAuditLog's own established
# convention in this file.
# ---------------------------------------------------------
class CandleHistory(Base):
    """Every candle the system actually fetched, persisted for replay/audit.
    Upsert hook lives in market_data.py's fetch_live_* functions. Retention:
    keep forever -- BTC-only, ~35k rows/year even at 15M granularity (see
    UNIFIED_AUDIT_SYSTEM_PLAN.md v1.1 Q4)."""
    __tablename__ = "candle_history"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, nullable=False, index=True)       # "BTC/USDT"
    timeframe = Column(String, nullable=False, index=True)    # "5M"/"15M"/"1H"/"4H"/"1D"
    timestamp = Column(DateTime, nullable=False, index=True)  # candle open time, UTC
    open = Column(Float, nullable=True)
    high = Column(Float, nullable=True)
    low = Column(Float, nullable=True)
    close = Column(Float, nullable=True)
    volume = Column(Float, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "timestamp", name="uq_candle_history_symbol_tf_ts"),
    )


class DecisionLog(Base):
    """One row per decision across 15M/1H/4H -- TRADE or STAND_DOWN. See
    UNIFIED_AUDIT_SYSTEM_PLAN.md v1.6 for the decision_type mapping per
    timeframe (15M's approval_status has 4 real values, not 2 -- APPROVED /
    STAND_DOWN / REJECTED / WAITING_FOR_15M; WAITING_FOR_15M is excluded
    entirely, REJECTED maps to STAND_DOWN with stand_down_reason=CRO_REJECTED)."""
    __tablename__ = "decision_log"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, nullable=False, index=True)
    decision_timeframe = Column(String, nullable=False, index=True)  # "15M"/"1H"/"4H"
    decision_type = Column(String, nullable=False, index=True)       # "TRADE"/"STAND_DOWN"
    session_id = Column(String, nullable=True)
    date_key = Column(String, nullable=False, index=True)
    decided_at = Column(DateTime, nullable=False)

    bias = Column(String, nullable=True)
    entry_price = Column(Float, nullable=True)
    stop_loss = Column(Float, nullable=True)
    t1 = Column(Float, nullable=True)
    t2 = Column(Float, nullable=True)
    t3 = Column(Float, nullable=True)
    stop_distance_pct = Column(Float, nullable=True)      # computed at write time
    target_distance_pct = Column(Float, nullable=True)    # computed at write time
    atr_pct_at_decision = Column(Float, nullable=True)    # NULL on 15M for now -- see v1.6

    outcome_status = Column(String, nullable=True)   # backfilled at resolution, mirrors campaign_logs.status /
                                                       # session_audit_log.outcome_type vocabulary per timeframe
    realized_r = Column(Float, nullable=True)

    # STAND_DOWN: fixed lookback = the raw candle range the detector evaluated
    # (4H: 50x4h, 1H: 200x1h, 15M: session_open->lock_time). TRADE: the trade's
    # own lifetime, backfilled at close. See v1.6 for the corrected 1H number.
    candle_window_start = Column(DateTime, nullable=True)
    candle_window_end = Column(DateTime, nullable=True)

    # NO_ZONES / NO_BOS / MACRO_BIAS_CONFLICT (4H/1H, code-verified branches) or
    # CRO_REJECTED (15M only). NULL for 15M's own STAND_DOWN verdict -- that
    # reasoning is LLM-authored prose (mas_executive_brief), not a coded branch.
    stand_down_reason = Column(String, nullable=True)

    # Soft FKs back to the still-authoritative source row this was dual-written from.
    campaign_log_id = Column(Integer, nullable=True)
    session_audit_log_id = Column(Integer, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DecisionGaugeReading(Base):
    """One row per (decision, timeframe, gauge) -- normalized, so a new
    indicator is a new row, never a schema migration. gauge_name reuses the
    exact source field names already established in the codebase (see
    UNIFIED_AUDIT_SYSTEM_PLAN.md v1.6's mapping table) -- 15M and 4H/1H each
    have their own distinct gauge set and are NEVER coalesced under a shared
    name unless the underlying computation really is identical (kinematic_grade,
    weekly_200sma_position are the only two that are)."""
    __tablename__ = "decision_gauge_reading"

    id = Column(Integer, primary_key=True, index=True)
    decision_id = Column(Integer, nullable=False, index=True)  # soft FK -> decision_log.id
    timeframe = Column(String, nullable=False)      # "15M"/"1H"/"4H"/"Daily"/"Weekly"
    gauge_name = Column(String, nullable=False, index=True)
    value_numeric = Column(Float, nullable=True)
    value_label = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("decision_id", "timeframe", "gauge_name", name="uq_decision_gauge_reading"),
    )


class GateLog(Base):
    """The calibrated-gate forward-incubation record — KABRODA_REBUILD_SPEC.md
    §9. One row per gate evaluation (every trigger-break, TAKE or PASS alike),
    logged at the break; backfilled with the real outcome after 24h. This IS
    the beta-phase track record the Kabroda AI Brain reads to confirm forward
    performance matches the backtest and propose calibration tweaks. Andy's
    explicit call, 2026-08-30: log every detail, no exceptions."""
    __tablename__ = "gate_log"

    id = Column(Integer, primary_key=True, index=True)

    # --- at the break ---
    date_key = Column(String, index=True, nullable=False)
    lock_ts = Column(DateTime, nullable=True)
    symbol = Column(String, index=True, nullable=False)
    side = Column(String, nullable=True)          # LONG | SHORT | None (no trigger yet)
    breakout_trigger = Column(Float, nullable=True)
    breakdown_trigger = Column(Float, nullable=True)
    box = Column(Float, nullable=True)
    anchor = Column(Float, nullable=True)
    range30m_high = Column(Float, nullable=True)
    range30m_low = Column(Float, nullable=True)
    daily_atr14 = Column(Float, nullable=True)
    box_atr_ratio = Column(Float, nullable=True)
    trigger_hour_utc = Column(Integer, nullable=True)
    push_vol_ratio = Column(Float, nullable=True)
    fuel_state = Column(String, nullable=True)     # FUELED | CONFLICTED | NO_FUEL | NO_PUSH | UNKNOWN
    trend_1h = Column(String, nullable=True)
    trend_4h = Column(String, nullable=True)
    htf_aligned = Column(Integer, nullable=True)
    htf_opposed = Column(Integer, nullable=True)
    hour_ok = Column(Boolean, nullable=True)
    daily_regime_table = Column(String, nullable=True)
    daily_regime_quality = Column(String, nullable=True)
    micro_regime = Column(String, nullable=True)
    veto = Column(String, nullable=True)           # which hard veto fired, if any
    gate_pass = Column(Boolean, nullable=True)
    gate_tier = Column(String, nullable=True)       # always None now (v2 retired tiers); older rows may hold PREMIUM | STANDARD
    state = Column(String, nullable=False)          # TAKE | PASS now (v2); older rows may hold TAKE_PREMIUM | TAKE_STANDARD | PASS
    headline = Column(String, nullable=True)
    entry = Column(Float, nullable=True)
    stop = Column(Float, nullable=True)
    t1 = Column(Float, nullable=True)
    t2 = Column(Float, nullable=True)
    t3 = Column(Float, nullable=True)
    subtrig_stop = Column(Float, nullable=True)
    gate_detail_json = Column(String, nullable=True)   # full gate dict, for audit

    # --- backfilled after 24h (ledger_closing_engine.py, TODO: wire the fill) ---
    first_target_hit = Column(String, nullable=True)    # T1 | T2 | T3 | none
    stopped_first = Column(Boolean, nullable=True)
    faked_first = Column(Boolean, nullable=True)
    bars_to_t1 = Column(Integer, nullable=True)
    bars_to_t2 = Column(Integer, nullable=True)
    bars_to_t3 = Column(Integer, nullable=True)
    r_t1only = Column(Float, nullable=True)
    r_runner = Column(Float, nullable=True)
    mfe_r = Column(Float, nullable=True)
    mgmt_label = Column(String, nullable=True)
    backfilled_at = Column(DateTime, nullable=True)

    # --- SS9a locked-level columns (2026-08-31, KABRODA_COM_TRADE_PLAN_
    # SPEC.md) -- captured verbatim from the 8:00 lock, same as the rest of
    # this table's "at the break" section above; genuinely available in
    # sse_engine.py's levels dict, just not previously wired here. ---
    daily_support = Column(Float, nullable=True)
    daily_resistance = Column(Float, nullable=True)
    f24_poc = Column(Float, nullable=True)
    f24_vah = Column(Float, nullable=True)
    f24_val = Column(Float, nullable=True)
    slope = Column(Float, nullable=True)
    structure_score = Column(Float, nullable=True)

    # --- SS9a execution columns -- TradePlan's additive execution layer
    # (stop_planner.py's core-zone stop, NOT this table's own `stop`
    # above, which is the r30-based analysis stop). Backfilled by a
    # SEPARATE pass (_backfill_gate_log_execution(), ledger_closing_
    # engine.py) once the matching TradePlan row itself reaches DONE --
    # decoupled from `backfilled_at` above (CampaignLog-sourced fields)
    # because a TradePlan row, especially one that goes through re-entry,
    # can easily still be open when CampaignLog has already resolved, and
    # the reverse. Two independent writers, two independent flags. ---
    execution_entry_mode = Column(String, nullable=True)
    execution_fill_time = Column(DateTime, nullable=True)
    execution_fill_price = Column(Float, nullable=True)
    execution_stop_price = Column(Float, nullable=True)
    execution_stop_basis = Column(String, nullable=True)
    execution_stop_dist_atr = Column(Float, nullable=True)
    reentry_used = Column(Boolean, nullable=True)
    execution_backfilled_at = Column(DateTime, nullable=True)

    # --- SS9a columns that are genuine, documented gaps -- present in the
    # schema (the spec names both) but never populated by any write path
    # yet. NULL here means "not yet computed," never a guess:
    #   pressure: brain/engine's pressure_checklist.py (pre-move energy
    #     scoring) has not been ported to kabroda.com at all.
    #   would_have_r: the counterfactual R a skipped (NO_PLAN/VETOED-done)
    #     day would have produced needs a real candle-level simulation
    #     against decision_engine.py's own theoretical entry/stop/targets
    #     -- not built. decision_engine.py currently zeroes entry/stop/t1/
    #     t2/t3 for non-TAKE states (see evaluate_15m_decision()'s
    #     _result()), so even the raw levels to simulate against don't
    #     exist yet without a further, deliberate change there. ---
    pressure = Column(String, nullable=True)
    would_have_r = Column(Float, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    __table_args__ = (
        Index("ix_gate_log_symbol_date", "symbol", "date_key"),
    )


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


class ExecutorRiskState(Base):
    """Persistent, restart-surviving compounding state -- one row per
    account (unique account_id). Andy's rule: risk_next = min(max(
    risk_last + compounding_factor*last_trade_pnl, floor), cap)."""
    __tablename__ = "executor_risk_state"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, unique=True, index=True)  # executor_accounts.id

    risk_last_usd = Column(Float, nullable=False, default=100.0)
    risk_floor_usd = Column(Float, nullable=False, default=100.0)
    risk_cap_usd = Column(Float, nullable=False, default=1000.0)
    compounding_factor = Column(Float, nullable=False, default=0.10)
    last_trade_pnl_usd = Column(Float, nullable=True)
    last_updated_from_trade_plan_id = Column(Integer, nullable=True)  # trade_plans.id, traceability only
    # 2026-09-05 -- Sizing Policy Wizard: tracks a losing streak for the
    # optional derisk-on-loss modifier. Reset to 0 on a win, incremented
    # on a loss, both via executor_accounts.record_trade_result() (the
    # ONLY write path -- see that function's own docstring for why this
    # is a manual stopgap today, not yet fed by a real closed-position
    # detector).
    consecutive_losses = Column(Integer, nullable=False, default=0)

    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class ExecutorAccountBalanceSnapshot(Base):
    """Periodic real-balance/equity history for ANY ExecutorAccount --
    Traveler+Alt Matrix (which share one physical Bitunix account) and CME
    (its own Tradovate/CrossTrade account) alike; account_id alone
    disambiguates which subsystem via ExecutorAccount.exchange/market_type,
    so this is ONE generic table, not one per desk -- Traveler/Alt Matrix
    share one real account_id, so a split table would double-write the
    same real dollar figure under two names every tick. Populated by
    account_balance_snapshot.py's background loop, reusing each engine's
    own already-existing balance-query functions (no new exchange-call
    code). MetaSignals is deliberately excluded: MetaSignalsPaperLedger
    already IS a real append-only balance/equity history table (per-event,
    not periodic) -- a second one here would be a duplicate source of
    truth for it.

    New table -- picked up by Base.metadata.create_all() on deploy. No
    ALTER TABLE needed."""
    __tablename__ = "executor_account_balance_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, index=True)  # executor_accounts.id
    captured_at = Column(DateTime, nullable=False, default=datetime.datetime.utcnow, index=True)
    balance_usd = Column(Float, nullable=True)
    equity_usd = Column(Float, nullable=True)
    # "SNAPSHOT_LOOP" | "MANUAL" -- mirrors _query_real_balance()'s own
    # "source" string (e.g. an unverified-fallback label) so a reader can
    # tell a real queried figure from an assumed one, same discipline as
    # that function's own docstring.
    source = Column(String, nullable=True)
    detail = Column(Text, nullable=True)  # optional raw balance-query response, audit only

    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class ExecutorSizingPolicy(Base):
    """The Sizing Policy Wizard's CONFIG layer (2026-09-05) -- one row per
    account, paired with ExecutorRiskState's STATE layer (risk_last_usd,
    consecutive_losses) above. This table answers "what rule did the
    trader choose"; ExecutorRiskState answers "what does that rule
    currently compute to, given what's happened so far." Deliberately
    ONE table for every preset (FIXED/ROLLING/TIERED + the optional
    derisk modifier) rather than a table-per-mode -- see executor_sizing.
    compute_stake()'s own header for why: every preset is just which of
    these fields is non-NULL, never a separate code path."""
    __tablename__ = "executor_sizing_policies"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, unique=True, index=True)  # executor_accounts.id

    # Display-only label for which wizard preset produced this config --
    # "conservative" | "steady_grow" | "scale_with_account" | "custom".
    # Never read by compute_stake() itself; the actual behavior is
    # entirely determined by the fields below.
    preset_name = Column(String, nullable=True)

    # Q1 -- exactly one of these two should be set (enforced in
    # executor_accounts._validate_sizing_policy(), not at the DB level).
    base_risk_usd = Column(Float, nullable=True)   # fixed-dollar stake
    base_risk_pct = Column(Float, nullable=True)   # % of live account balance

    # Q2 -- Andy's rolling model. When set, record_trade_result() rolls
    # risk_last_usd forward via the existing, previously-orphaned
    # executor_sizing.compute_next_risk().
    roll_in_pct = Column(Float, nullable=True)

    # Q3 -- dual caps (the real-world slippage-ceiling constraint Andy
    # added this session). compute_stake() takes the minimum of whichever
    # are set.
    cap_abs_usd = Column(Float, nullable=True)
    cap_pct = Column(Float, nullable=True)

    # Q4 -- the tiered "friend's rule": flat tier_flat_usd once the live
    # balance reaches tier_threshold_usd, reverting to the base rule
    # below it. Evaluated fresh against the live balance every call --
    # no stored "am I currently tiered" flag exists or is needed.
    tier_threshold_usd = Column(Float, nullable=True)
    tier_flat_usd = Column(Float, nullable=True)

    # Q6 (2026-09-10) -- Andy's multi-band "stair-step" schedule, the rule
    # every Kabroda AI Brain account simulation uses (account_sim_banded.py).
    # When band_step_usd AND band_risk_per_step_usd are both set, the stake
    # base is executor_sizing.banded_risk(live_balance, ...): below the first
    # step -> band_below_pct of balance; at/above it -> floor(balance/step) *
    # risk_per_step, clamped to band_max_risk_usd. Recomputed from the CURRENT
    # balance every call (steps back down on a drawdown -- not a ratchet).
    # Mutually exclusive with tier_threshold_usd/tier_flat_usd.
    band_step_usd = Column(Float, nullable=True)
    band_risk_per_step_usd = Column(Float, nullable=True)
    band_below_pct = Column(Float, nullable=True)      # default 0.10 in compute_stake if unset
    band_max_risk_usd = Column(Float, nullable=True)

    # Q5 -- optional, explicitly under-specified by design (needs
    # confirming before real use): once consecutive_losses >= derisk_n,
    # multiply the stake by derisk_factor (a single-step shrink, not
    # compounding per additional loss beyond N).
    derisk_n = Column(Integer, nullable=True)
    derisk_factor = Column(Float, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class ExecutorOrder(Base):
    """The 'would-place' record in Stage 1 (mode=DRY_RUN always here);
    becomes the real order record in Stage 2/3 without a schema change.
    One row per (TradePlan FILLED event) x (account that acted on it).
    entry/stop/t1/t2/t3 here are a DENORMALIZED SNAPSHOT for audit
    immutability -- TradePlan stays the one authoritative source, this
    table never overrides or feeds back into it."""
    __tablename__ = "executor_orders"

    id = Column(Integer, primary_key=True, index=True)
    trade_plan_id = Column(Integer, nullable=False, index=True)   # trade_plans.id
    # Phase 2 (2026-09-15): set only for a GATE_TRAVELER-sourced order --
    # trade_plan_id above is STILL populated too, pointing at the SAME-
    # session TradePlan row TravelerPlan was created alongside (audit/join
    # convenience across GateLog/TradePlan-keyed reporting), even though
    # that TradePlan's own v2 gate is not what decided this order. NULL for
    # every v1/v2 order (the entire pre-Phase-2 population) -- the
    # (traveler_plan_id, account_id) unique constraint below is a no-op for
    # those rows (NULLs are never equal to each other in a unique index).
    traveler_plan_id = Column(Integer, nullable=True, index=True)   # traveler_plans.id
    # 2026-10-06 (R1 re-arm, Andy ruling 15:24 CT): distinguishes a re-arm
    # order from the primary order for the SAME (traveler_plan_id,
    # account_id) pair -- see the updated unique constraint below. Always
    # explicitly False/True, never NULL, for any GATE_TRAVELER order (the
    # NULL-uniqueness quirk the comment above describes only matters for
    # legacy v1/v2 rows, which have traveler_plan_id NULL regardless and
    # are already a no-op under either constraint).
    is_rearm = Column(Boolean, nullable=False, default=False)
    account_id = Column(Integer, nullable=False, index=True)      # executor_accounts.id
    mode = Column(String, nullable=False)   # snapshot of account.mode at decision time

    symbol = Column(String, nullable=True)
    direction = Column(String, nullable=True)   # LONG | SHORT
    entry_price = Column(Float, nullable=True)
    stop_price = Column(Float, nullable=True)
    t1_price = Column(Float, nullable=True)
    t2_price = Column(Float, nullable=True)
    t3_price = Column(Float, nullable=True)

    risk_dollars_used = Column(Float, nullable=True)
    stop_distance = Column(Float, nullable=True)
    qty = Column(Float, nullable=True)
    leverage_used = Column(Integer, nullable=True)
    margin_required_usd = Column(Float, nullable=True)
    liquidation_price_estimate = Column(Float, nullable=True)
    liquidation_check_passed = Column(Boolean, nullable=True)
    liquidation_check_detail = Column(String, nullable=True)
    # 2026-09-05 -- the real maintenance margin rate queried live from
    # Bitunix's get_position_tiers at decision time (never a hardcoded
    # table), folded into liquidation_price_estimate above. See
    # executor_sizing.py/executor_plan_builder.py's own headers.
    maintenance_margin_rate_used = Column(Float, nullable=True)

    # Phase 2 (2026-09-15, CC_WORK_ORDER_PHASE2.md steps 1+6) -- snapshot of
    # the account's profile AT ORDER TIME (executor_accounts.gate_profile_of()/
    # mgmt_profile_of()), same denormalized-audit-snapshot treatment as every
    # other field on this row -- the account's live setting can change later,
    # this row records what actually decided THIS order. sizing_multiplier_
    # used records F_A (or 1.0 for MGMT_SPLIT orders, which don't have one) --
    # the ingestion spec's "profile labels + sizing preset actually used."
    gate_profile_used = Column(String, nullable=True)
    mgmt_profile_used = Column(String, nullable=True)
    sizing_multiplier_used = Column(Float, nullable=True)
    # MGMT_E1_STACK exit-trigger-state-at-exit (ingestion spec step 6) --
    # raw facts only, no R/avgR computed here (the Brain computes that from
    # these + the price/timestamp fields already above). exit_reason in
    # (STOP, C5_EXIT, BBWP_EXIT, T1, TIME) -- see executor_live_engine.py's
    # MGMT_E1_STACK branch for the exact per-bar walk that sets these.
    exit_reason = Column(String, nullable=True)
    exit_price = Column(Float, nullable=True)
    exit_time = Column(DateTime, nullable=True)
    exit_fee_usd = Column(Float, nullable=True)
    c5_fired = Column(Boolean, nullable=True)
    bbwp_fired = Column(Boolean, nullable=True)

    # WOULD_PLACE | REJECTED | SKIPPED_KILL_SWITCH | SKIPPED_ACCOUNT_INACTIVE
    # | SKIPPED_ALREADY_IN_TRADE | ERROR
    decision = Column(String, nullable=False)
    decision_reason = Column(String, nullable=True)

    # Always NULL in Stage 1 -- populated once Stage 2/3 places real orders.
    exchange_order_id = Column(String, nullable=True)
    exchange_response_json = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    # --- STAGE 2/3 REAL EXECUTION (2026-09-07) -- executor_live_engine.py.
    # tier/management_state didn't exist before this: Stage 1 never needed
    # to track a real managed trade end-to-end. Copied off TradePlan.tier at
    # entry placement (TradePlan stays authoritative -- see class docstring
    # above). v2 (2026-09-11): TradePlan.tier is always None now (tiers
    # retired), so this always copies None too. RESOLVED 2026-09-15
    # (CC_QUESTION_T2_BREAKEVEN.md, Kabroda AI Brain repo -- DeepSeek's
    # ruling "delete outright"): the PREMIUM-only break-even-at-T2 branch
    # this fed (management_state == "T1_FILLED_BE_PENDING") is deleted from
    # executor_live_engine.py -- the stop never moves for anyone under v2 or
    # the traveler candidate (CC_PACKAGE.md §1: "stop never moves... NO BE
    # stop (measured harmful)"). `tier` itself is left in the schema
    # (always None going forward) rather than dropped -- no live callers
    # left, informational only.
    tier = Column(String, nullable=True)
    # PENDING_ENTRY | ENTRY_FILLED_ORDERS_PLACED | T1_FILLED |
    # CLOSED_STOP_BEFORE_T1 | CLOSED_RUNNER_STOP | CLOSED_T3 | CLOSED_ERROR
    # (T1_FILLED_BE_PENDING | BE_MOVED retired 2026-09-15 with the PREMIUM
    # BE-move branch above -- see that comment)
    management_state = Column(String, nullable=True, default="PENDING_ENTRY")
    position_id = Column(String, nullable=True)   # Bitunix position id, read off get_position after entry fill

    entry_exchange_order_id = Column(String, nullable=True)
    entry_status = Column(String, nullable=True)
    entry_fill_price = Column(Float, nullable=True)
    entry_fill_time = Column(DateTime, nullable=True)

    sl_exchange_order_id = Column(String, nullable=True)   # set_position_tpsl's own orderId; re-set on the BE move
    sl_price_current = Column(Float, nullable=True)
    sl_set_at = Column(DateTime, nullable=True)
    sl_moved_to_be_at = Column(DateTime, nullable=True)   # always None now -- the PREMIUM BE-move that set this was deleted 2026-09-15 (CC_QUESTION_T2_BREAKEVEN.md); older rows may still hold a real timestamp

    t1_exchange_order_id = Column(String, nullable=True)
    t1_status = Column(String, nullable=True)
    t1_fill_price = Column(Float, nullable=True)
    t1_fill_time = Column(DateTime, nullable=True)

    t3_exchange_order_id = Column(String, nullable=True)
    t3_status = Column(String, nullable=True)
    t3_fill_price = Column(Float, nullable=True)
    t3_fill_time = Column(DateTime, nullable=True)

    # Same blended-R vocabulary as CampaignLog's own t1_leg_r/realized_pnl,
    # recomputed for the audited 50/50 split (not CampaignLog's stale 30/70
    # -- see ledger_closing_engine.py's own deprecated-marker comment).
    t1_leg_r = Column(Float, nullable=True)
    runner_r = Column(Float, nullable=True)
    realized_pnl_r = Column(Float, nullable=True)
    # Desk-page build (2026-11-xx) -- dollar P&L + entry fee parity with
    # CMEOrder.dollar_pnl/AltMatrixOrder.realized_pnl_usd, which already
    # had both. _finalize_traveler_close() (executor_live_e1_engine.py)
    # already computes pnl_usd -- this just gives it somewhere to live.
    # entry_fee_usd mirrors exit_fee_usd's shape. Fee-capture build
    # (2026-11-xx, same month): both now have real writers via Bitunix's
    # get_history_trades() -- see executor_live_e1_engine.py's
    # _fetch_traveler_entry_fee()/_fetch_traveler_exit_fee().
    realized_pnl_usd = Column(Float, nullable=True)
    entry_fee_usd = Column(Float, nullable=True)

    closed_at = Column(DateTime, nullable=True)
    close_reason = Column(String, nullable=True)   # STOP_BEFORE_T1 | RUNNER_STOP | T3 | MANUAL | EXPIRED (2026-09-19, P0-1)

    # Live-audit-loop OBSERVATION ONLY (GATE_REBUILD_SPEC.md §3 item 3 /
    # AskUserQuestion resolution, 2026-09-06): logged at the real T2 touch
    # for PREMIUM trades so the Brain repo can eventually validate a real
    # "pull early if dead" rule against real outcomes -- never read by any
    # decision logic in this build. RETIRED 2026-09-15 along with the
    # PREMIUM BE-move branch that was the only thing that ever wrote these
    # (CC_QUESTION_T2_BREAKEVEN.md, Kabroda AI Brain repo -- DeepSeek's
    # ruling: "they're part of the same dead branch... they go with it").
    # Always None for any trade going forward; a future T2-reval-observation
    # feature, if wanted, is a fresh design decision through the study
    # chain, not a resurrection of this code.
    t2_touch_time = Column(DateTime, nullable=True)
    t2_reval_fuel_verdict = Column(String, nullable=True)
    t2_reval_micro_regime = Column(String, nullable=True)

    # 2026-10-06 (R1 re-arm): BOTH constraints below now include is_rearm --
    # a re-arm order for a GATE_TRAVELER account has the SAME trade_plan_id
    # AND the SAME traveler_plan_id as its own primary order (the comment
    # above: trade_plan_id "is STILL populated too, pointing at the SAME-
    # session TradePlan row TravelerPlan was created alongside"), so without
    # this fix the FIRST constraint alone would still reject a legitimate
    # second (re-arm) order even after the second constraint was fixed.
    # Preserves the exact original idempotency guarantee for each leg
    # independently -- still impossible to double-place the same leg twice
    # -- while allowing exactly one primary (is_rearm=False) and one re-arm
    # (is_rearm=True) row per (plan, account). is_rearm is non-nullable
    # (always False/True, never NULL) for any row where trade_plan_id/
    # traveler_plan_id are populated, so this is a real, enforced
    # constraint for those rows, not a NULL-uniqueness no-op.
    __table_args__ = (
        UniqueConstraint("trade_plan_id", "account_id", "is_rearm", name="uq_executor_order_plan_account"),
        # Phase 2: same idempotency guarantee for GATE_TRAVELER orders, keyed
        # off traveler_plan_id instead -- a no-op constraint for every row
        # where traveler_plan_id is NULL (all v1/v2 orders).
        UniqueConstraint("traveler_plan_id", "account_id", "is_rearm", name="uq_executor_order_traveler_account"),
    )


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


class ExecutorMechanismTest(Base):
    """Isolated lifecycle record for a manually-triggered, REAL-MONEY
    mechanism test of the order-placing/closing chain (Stage 2,
    2026-09-05) -- NOT a real trading decision. Deliberately has NO
    trade_plan_id and no relationship to ExecutorOrder/TradePlan at all
    (no shared unique constraint, no shared FK) -- structurally
    impossible for any existing dashboard/report that reads TradePlan/
    ExecutorOrder to ever pick this up as if it were a real trade.
    Always BTCUSDT/LONG -- this proves the mechanism, not a trading
    thesis. See executor_mechanism_test.py for the orchestration logic
    that writes these rows."""
    __tablename__ = "executor_mechanism_tests"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, index=True)   # executor_accounts.id

    symbol = Column(String, nullable=False, default="BTCUSDT")
    direction = Column(String, nullable=False, default="LONG")

    # STARTED | ORDER_PLACED | FILL_CONFIRMED | TPSL_SET | T1_LIMIT_PLACED
    # | PARTIAL_CLOSED | SL_MOVED_BREAKEVEN | FULLY_CLOSED | FAILED
    # T1_LIMIT_PLACED (2026-09-06) is an interim status only reachable
    # from TPSL_SET via place_resting_t1_limit() -- a resting reduce-
    # only LIMIT order may sit unfilled for a long time, so unlike every
    # other step in this ladder this one does NOT poll to a terminal
    # status before returning. It resolves to PARTIAL_CLOSED (via
    # check_resting_t1_limit_status() or cancel_resting_t1_limit()
    # detecting a fill) or back to TPSL_SET (cancel with nothing
    # filled) -- see executor_mechanism_test.py.
    status = Column(String, nullable=False, index=True)

    min_trade_volume = Column(Float, nullable=True)     # snapshot from get_trading_pairs
    base_precision = Column(Integer, nullable=True)
    # Captured once at test start, not re-queried per step -- a symbol's
    # tick size doesn't legitimately drift mid-test the way leverage/
    # margin-mode/MMR can (those ARE re-queried live every time
    # elsewhere in this codebase; this is a deliberately different case).
    quote_precision = Column(Integer, nullable=True)
    qty = Column(Float, nullable=True)                    # opening qty actually sent

    exchange_order_id = Column(String, nullable=True)
    exchange_client_id = Column(String, nullable=True)
    place_order_response_json = Column(Text, nullable=True)

    # 2026-09-05, added after a real incident: the first three live runs
    # all reported FAILED ("no matching position found") despite the
    # orders genuinely filling on the exchange (confirmed via Bitunix's
    # own UI) -- because the ONLY response ever saved was place_order's,
    # not the fill-confirmation checks that actually failed to match.
    # These two always get the last raw response, filled or not, so a
    # real mismatch is diagnosable from this table directly next time.
    order_detail_response_json = Column(Text, nullable=True)
    position_check_response_json = Column(Text, nullable=True)
    # Independent confirmation read for any TP/SL mutation (initial set
    # AND the breakeven move) -- overwritten by whichever ran most
    # recently, same "last diagnostic snapshot" spirit as the two above.
    tpsl_check_response_json = Column(Text, nullable=True)

    position_id = Column(String, nullable=True)
    fill_price = Column(Float, nullable=True)             # real avgOpenPrice read back

    initial_tp_price = Column(Float, nullable=True)
    initial_sl_price = Column(Float, nullable=True)
    tpsl_exchange_order_id = Column(String, nullable=True)
    tpsl_response_json = Column(Text, nullable=True)

    partial_close_pct = Column(Float, nullable=True)
    partial_close_qty = Column(Float, nullable=True)
    partial_close_exchange_order_id = Column(String, nullable=True)
    partial_close_response_json = Column(Text, nullable=True)

    # 2026-09-06, ladder-test completion build -- shared by BOTH the
    # MARKET partial_close() above and the resting-T1-limit path below.
    # Confirms what the exchange ACTUALLY reports for the remaining
    # position after any reduction, rather than assuming position_id
    # stays the same -- see executor_mechanism_test.py's own
    # _verify_position_after_reduction() for why this exists (the same
    # "assumption stood in for verification" class of gap that caused
    # the real TP-wipe incident). A DEDICATED response column, not a
    # reuse of position_check_response_json above -- that one gets
    # overwritten again by flash_close_remainder()'s own confirmation
    # check, which would otherwise erase this specific checkpoint.
    position_id_after_partial_close = Column(String, nullable=True)
    qty_after_partial_close = Column(Float, nullable=True)
    partial_close_position_check_response_json = Column(Text, nullable=True)

    # 2026-09-06 -- the resting reduce-only LIMIT-at-T1 test (DeepSeek
    # design-review finding: the exact mechanism the aligned rerun's new
    # default management policy, 50/origstop, depends on for Component
    # B, never tested against the real exchange until now). A plain
    # resting LIMIT order, NOT Bitunix's separate TP/SL trigger-order
    # system (tpsl_* columns above cover that).
    t1_limit_target_price = Column(Float, nullable=True)
    t1_limit_qty = Column(Float, nullable=True)               # requested qty; may be revised down to the actual filled amount if a cancel finds a partial fill (see cancel_resting_t1_limit())
    t1_limit_exchange_order_id = Column(String, nullable=True)
    t1_limit_place_response_json = Column(Text, nullable=True)
    t1_limit_check_response_json = Column(Text, nullable=True)   # overwritten each check -- "last snapshot" pattern, same as position_check_response_json above
    t1_limit_cancel_response_json = Column(Text, nullable=True)

    # 2026-09-07 (Domain 2 pre-flight): places a SECOND resting reduce-
    # only LIMIT concurrently alongside the T1 one above, plus the
    # existing TP/SL stop -- the exact three-way concurrency
    # executor_live_engine.py needs, never tested live before this. See
    # place_concurrent_t1_t3_limits()'s own docstring.
    t3_limit_target_price = Column(Float, nullable=True)
    t3_limit_qty = Column(Float, nullable=True)
    t3_limit_exchange_order_id = Column(String, nullable=True)
    t3_limit_place_response_json = Column(Text, nullable=True)
    t3_limit_check_response_json = Column(Text, nullable=True)
    t3_limit_cancel_response_json = Column(Text, nullable=True)
    # Raw get_pending_tp_sl_order snapshot taken AFTER one leg fills --
    # the actual evidence for whether Bitunix's TP/SL auto-tracks the
    # remaining position qty or needs a manual resize. Never enforced by
    # code, just captured for Andy/DeepSeek to read directly.
    tpsl_check_after_leg_fill_response_json = Column(Text, nullable=True)

    # Deliberately the exact fill price, fee-naive -- correct for
    # proving the mechanism, not true PnL-neutral breakeven. See
    # executor_mechanism_test.py's own docstring before reusing this
    # simplification in a real future feature.
    breakeven_sl_price = Column(Float, nullable=True)
    sl_breakeven_exchange_order_id = Column(String, nullable=True)
    sl_breakeven_response_json = Column(Text, nullable=True)

    flash_close_response_json = Column(Text, nullable=True)

    error_detail = Column(Text, nullable=True)            # last exception message if FAILED
    started_by = Column(String, nullable=True)             # actor email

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
# ALT MATRIX (SOL & ETH 4H swing momentum) -- 2026-10-09, Andy directive,
# binding spec ALT_MATRIX_D1_D2_D3_SPEC.md (Kabroda AI Brain repo, commit
# 83942b0). A SECOND, FULLY ISOLATED trading lineage alongside GATE_
# TRAVELER -- the spec's own acceptance criterion 5 ("BTC Iron Wall"):
# "No code in the Alt Matrix layer imports or alters gate_traveler.py,
# traveler_plan_engine.py, or BTC session state." These four tables are
# therefore a brand-new, structurally separate set -- NOT a retrofit of
# TravelerPlan/ExecutorOrder (ExecutorOrder.trade_plan_id is NOT NULL,
# pointing at the legacy trade_plans table every real Traveler row still
# populates -- Alt Matrix has no such row to point to, and loosening that
# NOT NULL would be schema surgery on a column Traveler's own live poll
# loop and unique constraint depend on). This continues an already-
# established pattern, not a new one: TradePlan (v1/v2) and TravelerPlan
# already coexist as two independent plan tables with their own state
# machines, loosely joined only by (symbol, session_id, date_key) for
# audit. No ForeignKey() objects here either, matching this file's own
# convention (plain Integer *_id columns with a comment, see the
# EXECUTOR BOT section's own header above).
# ---------------------------------------------------------
class AltMatrixPlan(Base):
    """One row per confirmed D1 signal (Daily > SMA200 AND a 4H 21/55 EMA
    Silver Cross), keyed by (symbol, signal_bar_time) so a restart-
    recovery re-evaluation of the same already-processed 4H close is
    naturally idempotent (same unique-constraint-as-dedup convention
    TravelerPlan/SessionLock already use). WAITING_SETUP is deliberately
    NOT a status value here -- unlike TravelerPlan (one row created at
    every session lock, win or lose), a row only gets created once a real
    D1 signal actually fires; the "no signal yet" state is simply "no row
    for this 4H close," read live off candles by alt_matrix_radar.py, the
    same way gate_traveler.py's own pre-cross state is never a DB row
    either."""
    __tablename__ = "alt_matrix_plans"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)   # "SOL/USDT" | "ETH/USDT"
    signal_bar_time = Column(DateTime, nullable=False)     # the confirmed 4H bar close that produced this signal
    date_key = Column(String, index=True, nullable=False)  # the daily bar's own date, for audit/display grouping only

    daily_close = Column(Float, nullable=True)
    sma200 = Column(Float, nullable=True)
    ema21 = Column(Float, nullable=True)
    ema21_prev = Column(Float, nullable=True)
    ema55 = Column(Float, nullable=True)
    ema55_prev = Column(Float, nullable=True)
    atr14 = Column(Float, nullable=True)
    funding_rate = Column(Float, nullable=True)

    # ARMED | SKIPPED_MACRO | SKIPPED_FUNDING | SKIPPED_IN_TRADE |
    # CONCURRENCY_SKIPPED | MISSED | DONE -- see alt_matrix_signals.py's
    # own docstring for exactly when each fires.
    status = Column(String, nullable=False, default="ARMED")
    status_reason = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("symbol", "signal_bar_time", name="uq_alt_matrix_plan_symbol_signal"),
    )


class AltMatrixOrder(Base):
    """One row per (plan, account) -- the Alt Matrix equivalent of
    ExecutorOrder, but with its own vocabulary and its own fields for the
    things Traveler's MGMT_E1_STACK structurally never needed: a live
    stop-amendment (breakeven ratchet at +2R MFE -- Traveler's own stop
    NEVER moves, measured harmful, see CLAUDE.md's "What Must Never Be
    Changed") and ongoing MFE tracking for the EMA-trail exit decision.
    Unique on (alt_matrix_plan_id, account_id) -- same one-leg-per-account
    idempotency guarantee ExecutorOrder's own constraints provide for
    Traveler, scoped to this table alone."""
    __tablename__ = "alt_matrix_orders"

    id = Column(Integer, primary_key=True, index=True)
    alt_matrix_plan_id = Column(Integer, nullable=False, index=True)
    account_id = Column(Integer, nullable=False, index=True)
    mode = Column(String, nullable=False)   # "DRY_RUN" | "LIVE"
    symbol = Column(String, nullable=False)
    direction = Column(String, nullable=False, default="LONG")

    # Sizing/identity -- frozen at the signal, same "never recomputed
    # later" convention as gate_traveler.py's own box/stop/t1 fields.
    atr14_at_signal = Column(Float, nullable=True)
    r_distance = Column(Float, nullable=True)
    reference_price = Column(Float, nullable=True)   # the signal bar's own close, audit only
    qty = Column(Float, nullable=True)
    risk_dollars_used = Column(Float, nullable=True)
    leverage_used = Column(Float, nullable=True)
    margin_required_usd = Column(Float, nullable=True)
    liquidation_price_estimate = Column(Float, nullable=True)
    liquidation_check_passed = Column(Boolean, nullable=True)
    liquidation_check_detail = Column(String, nullable=True)

    decision = Column(String, nullable=True)   # "WOULD_PLACE" | "REJECTED" | "CONCURRENCY_SKIPPED"
    decision_reason = Column(String, nullable=True)
    admission_snapshot_json = Column(String, nullable=True)   # alt_matrix_portfolio.py's own check_admission() snapshot, for audit

    # Entry
    entry_exchange_order_id = Column(String, nullable=True)
    entry_status = Column(String, nullable=True)
    entry_fill_price = Column(Float, nullable=True)
    entry_fill_time = Column(DateTime, nullable=True)

    # Stop (the real exchange-side protection, and its one live amendment)
    position_id = Column(String, nullable=True)
    sl_exchange_order_id = Column(String, nullable=True)
    sl_price_initial = Column(Float, nullable=True)   # entry - 1.5*ATR14, frozen at fill
    sl_price_current = Column(Float, nullable=True)   # mirrors sl_price_initial until the one BE amendment, if any
    sl_set_at = Column(DateTime, nullable=True)
    be_amended = Column(Boolean, nullable=False, default=False)
    be_amended_at = Column(DateTime, nullable=True)
    be_price = Column(Float, nullable=True)           # entry + 0.1R

    # Excursion tracking (drives the EMA21-vs-EMA55 trail-exit branch)
    mfe_r = Column(Float, nullable=True)
    mfe_price = Column(Float, nullable=True)
    mfe_updated_at = Column(DateTime, nullable=True)

    # PENDING_ENTRY | ENTRY_FILLED_UNPROTECTED | FILLED | TRAILING |
    # CLOSED_STOP | CLOSED_BE_STOP | CLOSED_EMA21_TRAIL | CLOSED_EMA55_CLOSE
    # | CLOSED_TIME_EXPIRY | CLOSED_ERROR | CLOSED_MANUAL (2026-10-10 --
    # alt_matrix_executor.check_for_manual_closure(), a real exchange
    # closure found outside the normal D3 flow, not caused by this
    # codebase's own stop/trail logic)
    management_state = Column(String, nullable=False, default="PENDING_ENTRY")
    exit_reason = Column(String, nullable=True)
    exit_price = Column(Float, nullable=True)
    exit_time = Column(DateTime, nullable=True)
    entry_fee_usd = Column(Float, nullable=True)
    exit_fee_usd = Column(Float, nullable=True)
    realized_pnl_r = Column(Float, nullable=True)
    realized_pnl_usd = Column(Float, nullable=True)
    closed_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("alt_matrix_plan_id", "account_id", name="uq_alt_matrix_order_plan_account"),
    )


class AltMatrixTransition(Base):
    """Append-only transition log -- satisfies the spec's own acceptance
    criterion 6 ("every transition logged with exact fill price, fee, and
    realized R"). Deliberately a separate append-only table rather than
    overwriting fields in place, so the full history survives even though
    AltMatrixOrder's own columns only ever hold the CURRENT state."""
    __tablename__ = "alt_matrix_transitions"

    id = Column(Integer, primary_key=True, index=True)
    alt_matrix_plan_id = Column(Integer, nullable=True, index=True)
    alt_matrix_order_id = Column(Integer, nullable=True, index=True)
    from_state = Column(String, nullable=True)
    to_state = Column(String, nullable=False)
    price = Column(Float, nullable=True)
    fee = Column(Float, nullable=True)
    realized_pnl_r = Column(Float, nullable=True)
    detail_json = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class AltMatrixConfig(Base):
    """One row per Alt-Matrix-enabled ExecutorAccount -- enable flags and
    the portfolio-concurrency settings alt_matrix_portfolio.py's
    check_admission() reads (see that module's own header for the full
    "why" on paired_traveler_account_id and btc_margin_reserve_usd being
    named assumptions, not guesses presented as certain)."""
    __tablename__ = "alt_matrix_configs"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, unique=True, index=True)
    sol_enabled = Column(Boolean, nullable=False, default=True)
    eth_enabled = Column(Boolean, nullable=False, default=True)
    # Named assumption (no existing field records "which ExecutorAccount
    # rows share one physical Bitunix balance" -- see alt_matrix_
    # portfolio.py): the one BTC Traveler account this Alt account's
    # margin/risk checks should pair against, when known. Left NULL means
    # "assume all LIVE GATE_TRAVELER accounts," the pragmatic default.
    paired_traveler_account_id = Column(Integer, nullable=True)
    btc_margin_reserve_usd = Column(Float, nullable=True)
    symbol_priority = Column(String, nullable=False, default="SOL,ETH")
    catchup_window_seconds = Column(Integer, nullable=False, default=900)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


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
# CME MICRO FUTURES VIA TRADOVATE (2026-11-04) -- a FOURTH fully isolated
# subsystem, mirroring Alt Matrix's own four-table shape immediately above
# (same no-ForeignKey, plain-Integer-id-with-a-comment convention; same
# provisioning via pure SQLAlchemy ORM classes + create_all(), zero raw DDL).
# Genuine simplification versus Alt Matrix: CME trades a completely separate
# broker/account (Tradovate/Apex) with zero shared margin pool with Bitunix,
# so there is no analogous "read-only portfolio module that touches another
# subsystem's table" here -- cme_risk.py never reads ExecutorOrder/
# AltMatrixOrder/TravelerPlan at all. See CMEConfig below for the one
# genuinely new risk concept this subsystem needed that Alt Matrix never did
# (trailing-drawdown-from-high-water-mark, the Apex evaluation's own rule).
# ---------------------------------------------------------
class CMEPlan(Base):
    """One row per CME session lock attempt (one per symbol per trading day),
    mirroring AltMatrixPlan's shape. Unlike AltMatrixPlan (a row only exists
    once a real D1 signal fires), a CMEPlan row is created at EVERY lock
    attempt, reachable or not -- same "every lock attempt gets a row, win or
    stand-down" convention SessionLock/TravelerPlan use for BTC -- because
    the reachability stand-down itself is a decision worth a durable audit
    row, not just a log line."""
    __tablename__ = "cme_plans"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String, index=True, nullable=False)   # "MNQ" | "MES"
    date_key = Column(String, index=True, nullable=False)  # e.g. "2026-11-04"
    lock_time = Column(DateTime, nullable=False)            # the 10:00 ET lock instant, stored as UTC

    r30h = Column(Float, nullable=True)
    r30l = Column(Float, nullable=True)
    poc = Column(Float, nullable=True)
    vah = Column(Float, nullable=True)
    val = Column(Float, nullable=True)
    box = Column(Float, nullable=True)
    atr14 = Column(Float, nullable=True)
    reachability = Column(Float, nullable=True)

    # bo/bd = poc +/- 0.5*box (CC_INTERFACE Part-0 correction -- NOT vah/val
    # directly; see cme_signals.py's own header for the full discrepancy
    # this fixes, verified against reconstruct_locks_cme_symbol.py, the
    # actual script that generated the backtest's own locks_cme_*.csv).
    bo = Column(Float, nullable=True)
    bd = Column(Float, nullable=True)
    stop_long = Column(Float, nullable=True)
    stop_short = Column(Float, nullable=True)
    target_long = Column(Float, nullable=True)
    target_short = Column(Float, nullable=True)
    be_trigger_long = Column(Float, nullable=True)
    be_trigger_short = Column(Float, nullable=True)
    be_stop_long = Column(Float, nullable=True)
    be_stop_short = Column(Float, nullable=True)

    # ARMED | STAND_DOWN_UNREACHABLE | WAITING_CROSS | WAITING_RETEST |
    # NO_RETEST | DONE -- see cme_signals.py's own docstring for exactly
    # when each fires.
    status = Column(String, nullable=False, default="ARMED")
    status_reason = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("symbol", "date_key", name="uq_cme_plan_symbol_date"),
    )


class CMEOrder(Base):
    """One row per (plan, account) -- the CME equivalent of AltMatrixOrder/
    ExecutorOrder. Contract-based fields (contracts, point_multiplier)
    instead of qty/leverage -- CME futures have no leverage/liquidation
    concept the way a crypto margin position does; margin is a fixed
    per-contract exchange/broker requirement, not computed here."""
    __tablename__ = "cme_orders"

    id = Column(Integer, primary_key=True, index=True)
    cme_plan_id = Column(Integer, nullable=False, index=True)
    account_id = Column(Integer, nullable=False, index=True)
    mode = Column(String, nullable=False)   # "DRY_RUN" | "LIVE"
    symbol = Column(String, nullable=False)
    direction = Column(String, nullable=False)   # LONG | SHORT

    contracts = Column(Integer, nullable=True)
    point_multiplier = Column(Float, nullable=True)   # $2.00/pt MNQ, $5.00/pt MES
    risk_dollars_used = Column(Float, nullable=True)
    box_at_entry = Column(Float, nullable=True)

    decision = Column(String, nullable=True)   # "WOULD_PLACE" | "REJECTED" | "TRAILING_DD_SKIPPED"
    decision_reason = Column(String, nullable=True)

    # Entry -- the confirmed-close + bounded-retest-fill mechanic (Part-0
    # finding 4), placed as an exchange-native atomic OSO bracket
    # (/order/placeoso) once the retest actually fills.
    entry_exchange_order_id = Column(String, nullable=True)
    entry_status = Column(String, nullable=True)
    entry_fill_price = Column(Float, nullable=True)
    entry_fill_time = Column(DateTime, nullable=True)
    cross_confirmed_at = Column(DateTime, nullable=True)   # the confirmed 5m close beyond bo/bd, distinct from the later retest fill

    position_id = Column(String, nullable=True)
    sl_exchange_order_id = Column(String, nullable=True)
    tp_exchange_order_id = Column(String, nullable=True)
    sl_price_initial = Column(Float, nullable=True)
    sl_price_current = Column(Float, nullable=True)
    sl_set_at = Column(DateTime, nullable=True)
    be_amended = Column(Boolean, nullable=False, default=False)
    be_amended_at = Column(DateTime, nullable=True)
    be_price = Column(Float, nullable=True)

    # PENDING_ENTRY | WAITING_RETEST | NO_RETEST | OPPOSITE_CROSSED | FILLED |
    # RATCHETED | CLOSED_STOP | CLOSED_BE_STOP | CLOSED_TARGET |
    # CLOSED_TIME_FLUSH | CLOSED_MANUAL | CLOSED_ERROR |
    # ENTRY_FILLED_UNPROTECTED
    # Lane H (SPEC-H-20261114, 2026-11-14) adds, all terminal:
    # NO_CROSS (no confirmed cross inside the 60-min window, or session
    # backstop) | SKIPPED_KILL_SWITCH | SKIPPED_ACCOUNT_INACTIVE |
    # SKIPPED_LIVE_ORDERS_OFF (refused before any exchange call; also used
    # as the decision value) | CLOSED_KILL_SWITCH | CLOSED_ACCOUNT_INACTIVE
    # (a RESTING entry cancelled because the kill switch / inactive flag
    # was set -- AA-20261114-03).
    # Lane H batch 2 (C2.3): CLOSED_EXTERNAL -- the account went flat with
    # both bracket legs cancelled/gone: a manual or broker-side close,
    # observed, not commanded. ENTRY_FILLED_UNPROTECTED is now actually
    # assigned (C1.3) when no stop leg is found after a fill.
    # OPPOSITE_CROSSED (added 2026-11-04): the D1 fan-out creates one
    # PENDING_ENTRY row per direction (LONG+SHORT) per account per plan --
    # a legitimate OCO-style pair, only one of which can ever actually
    # fire. Once the OTHER side's trigger confirms first, this row stands
    # down permanently rather than keep polling for a cross on a side that
    # can no longer be the first one to fire this plan.
    management_state = Column(String, nullable=False, default="PENDING_ENTRY")
    exit_reason = Column(String, nullable=True)
    exit_price = Column(Float, nullable=True)
    exit_time = Column(DateTime, nullable=True)
    entry_fee_usd = Column(Float, nullable=True)
    exit_fee_usd = Column(Float, nullable=True)
    realized_pnl_r = Column(Float, nullable=True)
    dollar_pnl = Column(Float, nullable=True)
    # Lane H C2.5 (SPEC-H-20261114): where each price came from.
    # exit: BROKER_FILL | APPROX_BRACKET_ORDER_PRICE | APPROX_LAST_5M_CLOSE | UNKNOWN
    # entry: BROKER_FILL | BROKER_POSITION_AVG
    exit_price_source = Column(String, nullable=True)
    entry_price_source = Column(String, nullable=True)
    receipt_id = Column(String, nullable=True, unique=True, index=True)   # printable Trade Execution Receipt id
    closed_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    __table_args__ = (
        # Includes direction (not just plan+account) -- the D1 fan-out
        # legitimately creates two rows per account per plan, one per
        # direction (an OCO-style pair). The original 2-column constraint
        # (plan+account only) made the second direction's insert collide
        # with the first's -- found 2026-11-04 writing
        # tests/test_cme_engine.py against a real DB; see init_db()'s own
        # migration for the already-empty-table fix-up this needed.
        UniqueConstraint("cme_plan_id", "account_id", "direction", name="uq_cme_order_plan_account_direction"),
    )


class CMETransition(Base):
    """Append-only transition log, mirroring AltMatrixTransition exactly."""
    __tablename__ = "cme_transitions"

    id = Column(Integer, primary_key=True, index=True)
    cme_plan_id = Column(Integer, nullable=True, index=True)
    cme_order_id = Column(Integer, nullable=True, index=True)
    from_state = Column(String, nullable=True)
    to_state = Column(String, nullable=False)
    price = Column(Float, nullable=True)
    fee = Column(Float, nullable=True)
    realized_pnl_r = Column(Float, nullable=True)
    detail_json = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class CMEConfig(Base):
    """One row per CME-enabled ExecutorAccount. trailing_dd_limit_usd/
    profit_target_usd mirror the Apex evaluation's own rule -- the one
    genuinely new risk concept this subsystem needed that Alt Matrix never
    did (margin-floor/position-count/total-risk-pct, not a trailing
    drawdown from a running high-water mark). cme_risk.py is the only
    module that reads/writes these against ExecutorAccount.high_water_
    mark_usd."""
    __tablename__ = "cme_configs"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, nullable=False, unique=True, index=True)
    mnq_enabled = Column(Boolean, nullable=False, default=True)
    mes_enabled = Column(Boolean, nullable=False, default=True)
    daily_risk_budget_usd = Column(Float, nullable=False, default=350.0)
    contracts_cap = Column(Integer, nullable=False, default=3)
    trailing_dd_limit_usd = Column(Float, nullable=False, default=2000.0)
    profit_target_usd = Column(Float, nullable=False, default=3000.0)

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

