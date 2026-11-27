"""
P Corp OS backend. Proves the IPC contract decided in TECH_STACK.md (local
HTTP + WebSocket via FastAPI, bound to 127.0.0.1) and carries real Claude
reasoning through it — via the plain `anthropic` package, not the full
Claude Agent SDK.

That's a deliberate, confirmed scoping decision: the Agent SDK turned out to
require installing the actual Claude Code CLI and brings full tool-use
capabilities (file access, bash execution) with it. SECURITY.md's agent-
sandboxing/permission model doesn't exist yet, so giving Frank general
tool-use before that's designed would be running ahead of an unresolved
decision, not just a technical step.

Frank has two tools (app/memory.py's `save_memory` and `forget_memory`) via
the plain SDK's tool-use/function-calling — a different, much smaller risk
category than the deferred Agent SDK: hardcoded actions, no file or shell
access, confirmed with Joshua specifically (2026-07-24) as distinct from the
general tool-use deferral above. `forget_memory` is a soft-delete
(app/db.py's `deleted_at`), not a real DELETE — that reversibility is what
keeps it in the same "regular" permission tier as save_memory.

Conversation history persists in SQLite (app/db.py) as real conversations —
reopened from the earlier "one continuous conversation" decision based on
real usage (Joshua wanted to start fresh chats once he actually used the
thread). Durable memory (app/memory.py), not the transcript, is what now
carries "there is only ever one Frank" forward — see app/db.py's docstring.
Every route now checks a local auth token (app/auth.py) — SECURITY.md's
first concrete fix, closing the "any local process can connect" gap.

Notifications (Layer 1's responsibility per FOUNDER_BRIEF.md, TECH_STACK.md's
already-decided "WebSocket carries unprompted push notifications from Frank
to the UI") ride the same WebSocket as chat text, via a "\n[notify]" sentinel
— same pattern as the existing "\n[done]" end-of-turn marker, not a new
message envelope. Triggered by the one thing Frank already does
deterministically (save_memory firing), not a new "should Frank decide to
notify" policy — that's a bigger, fuzzier design question for later.

Still NOT here: semantic/vector search over memory, the full per-device-
keypair auth, SMAppService packaging.
"""

import asyncio
import contextlib
import base64
import json
import mimetypes
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic
import httpx
from psycopg_pool import AsyncConnectionPool
from anthropic import AsyncAnthropic
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from app.alpha_mode_agent import (
    ALPHA_MODE_AGENT_TOOL_NAMES,
    ALPHA_MODE_AGENT_TOOLS,
    execute_alpha_mode_agent_tool_call,
)
from app.alpha_mode_db import init_alpha_mode_db
from app.alpha_mode_supabase import dashboard_snapshot as alpha_mode_dashboard_snapshot
from app.alpha_mode_tools import ALPHA_MODE_TOOLS, build_alpha_mode_block, execute_alpha_mode_tool_call
from app.auth import get_or_create_token
from app.auth_db import create_device_session, init_auth_db, verify_device_session
from app.agents_registry import list_agents
from app.audit_db import init_audit_db, list_recent_calls, record_tool_call
from app.automations import check_and_fire as check_and_fire_automation
from app.automations_db import init_automations_db, list_runs as list_automation_runs
from app.automation_rules_db import (
    init_automation_rules_db,
    list_rules as list_automation_rules,
    set_rule_enabled as set_automation_rule_enabled,
    delete_rule as delete_automation_rule,
)
from app.automation_tools import AUTOMATION_TOOL_NAMES, AUTOMATION_TOOLS, execute_automation_tool_call
from app.communications_agent import (
    COMMUNICATIONS_AGENT_TOOL_NAMES,
    COMMUNICATIONS_AGENT_TOOLS,
    execute_communications_agent_tool_call,
)
from app.creative_director_agent import (
    CREATIVE_DIRECTOR_AGENT_TOOL_NAMES,
    CREATIVE_DIRECTOR_AGENT_TOOLS,
    execute_creative_director_agent_tool_call,
)
from app.design_agent import DESIGN_AGENT_TOOL_NAMES, DESIGN_AGENT_TOOLS, execute_design_agent_tool_call
from app.debate import DEBATE_TOOL_NAMES, DEBATE_TOOLS, execute_debate_tool_call
from app.knowledge import list_docs as list_knowledge_docs, read_doc as read_knowledge_doc
from app.personal_db import add_goal, add_habit, dashboard_snapshot as personal_dashboard_snapshot, init_personal_db
from app.personal_tools import PERSONAL_TOOL_NAMES, PERSONAL_TOOLS, build_personal_block, execute_personal_tool_call
from app.joshx_db import (
    PROJECT_PAYMENT_STATUS_VALUES,
    PROJECT_STATUS_VALUES,
    compute_performance_metrics as joshx_performance_metrics,
    convert_lead_to_project,
    dashboard_snapshot as joshx_dashboard_snapshot,
    delete_client_by_id,
    delete_lead_by_id,
    delete_project_by_id,
    init_joshx_db,
    set_project_payment_status_by_id,
    set_project_status_by_id,
)
from app.joshx_tools import JOSHX_TOOL_NAMES, JOSHX_TOOLS, build_joshx_block, execute_joshx_tool_call
from app.people_db import add_person, dashboard_snapshot as people_dashboard_snapshot, init_people_db, update_person
from app.people_tools import PEOPLE_TOOL_NAMES, PEOPLE_TOOLS, build_people_block, execute_people_tool_call
from app.finance_db import (
    get_balance_history,
    get_hf_markets_schedule,
    get_luno_schedule,
    init_finance_db,
    log_balance,
)
from app.calendar_tools import CALENDAR_TOOL_NAMES, CALENDAR_TOOLS, execute_calendar_tool_call
from app.calendar_db import init_calendar_db, sync_calendar_cache
from app.system_calendar import check_calendar_available
from app.email_db import init_email_db
from app.email_tools import EMAIL_TOOL_NAMES, EMAIL_TOOLS, execute_email_tool_call
from app.mac_tools import MAC_TOOL_NAMES, MAC_TOOLS, execute_mac_tool_call
from app import google_oauth
from app.finance_tools import FINANCE_TOOL_NAMES, FINANCE_TOOLS, build_finance_block, execute_finance_tool_call
from app.documents import DOCS_DIR, DOCUMENTS_TOOL_NAMES, DOCUMENTS_TOOLS, execute_documents_tool_call
from app.supabase_storage import download_document
from app.finance import (
    compute_concentration_metrics,
    compute_luno_zar_value,
    get_hf_markets_live_status,
    get_hf_markets_live_status_for_dashboard,
    live_finance_dashboard,
    maybe_snapshot_hf_markets,
    maybe_snapshot_luno,
)
from app.market_movers import maybe_snapshot_market_prices
from app.trading_division import (
    build_trading_division_block,
    dashboard_snapshot as trading_division_dashboard_snapshot,
    live_account_summary,
)
from app.trading_division_agent import (
    TRADING_DIVISION_AGENT_TOOL_NAMES,
    TRADING_DIVISION_AGENT_TOOLS,
    execute_trading_division_agent_tool_call,
    get_holding_update,
    get_stock_update,
)
from app.trade_intelligence_db import (
    SETUP_TAGS,
    TIMEFRAMES,
    add_trade as ti_add_trade,
    compute_breakdown_stats as ti_compute_breakdown_stats,
    delete_trade as ti_delete_trade,
    init_trade_intelligence_db,
    list_trades as ti_list_trades,
)
from app.trade_intelligence_agent import (
    CHART_ZONES_SYSTEM_PROMPT,
    analyze_chart_zones,
    TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT,
    TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT_WITH_SUGGESTION,
    analyze_chart as ti_analyze_chart,
    analyze_trade_setup,
    extract_trade_suggestion,
    generate_signal as ti_generate_signal,
    narrate_trade_breakdown,
    review_position as ti_review_position,
    run_conversational_turn,
)
from app.trade_proposals_db import (
    DIRECTIONS as PROPOSAL_DIRECTIONS,
    create_proposal,
    delete_proposal,
    init_trade_proposals_db,
    list_proposals,
    mark_command_written,
    record_execution_result,
    resolve_proposal,
)
from app.ssd_guard import DriveNotResponding, drive_status, on_drive
from app.post_db import init_post_db, list_post_jobs, get_post_job, get_post_job_progress, create_post_job, update_post_job_status, delete_post_job, list_post_job_files, list_post_job_file_metadata, update_post_job_premiere_project, update_post_job_rough_cut_assembled, list_post_job_file_proxies, create_or_replace_post_job_file_transcript, get_post_job_file_transcript, list_post_job_file_transcripts, create_or_replace_post_job_file_visual_analysis, get_post_job_file_visual_analysis, get_post_job_file_highlights, DELIVERABLE_FORMATS, RESOLUTIONS, FRAME_RATES
from app.post_media import compute_media_report, compute_proxy_recommendations, trigger_media_analysis, trigger_proxy_generation, extract_representative_frames, compute_exposure_nudge_stops, trigger_highlight_detection
from app.post_vision_agent import analyze_frames
from app.post_transcripts import summarize_transcript, generate_srt, format_readable_transcript, find_smart_select_candidates
from app import post_db, post_sources
from app.post_sources import list_source_volumes
from app.post_profiles import POST_PROFILES, compute_destination_root
from app.post_ingest import _post_ingest_loop
from app.post_autosave import autosave_watch_loop
from app.post_tools import POST_TOOLS, POST_TOOL_NAMES, execute_post_tool_call
from app.ventures_db import (
    AUTOMATION_SUGGESTION_STATUSES,
    CHECKLIST_ITEM_STATUSES,
    CONFIDENCE_LEVELS as VENTURE_CONFIDENCE_LEVELS,
    CUSTOMER_STATUSES,
    FULFILLMENT_ITEM_STATUSES,
    LEVELS as VENTURE_LEVELS,
    MARKETING_CONTENT_TYPES,
    OPPORTUNITY_STATUSES,
    REVENUE_EVENT_TYPES,
    VENTURE_STATUSES,
    compute_customer_metrics,
    create_automation_suggestion,
    create_checklist_item,
    create_customer,
    create_fulfillment_item,
    create_marketing_content,
    create_opportunity,
    create_revenue_event,
    create_validation_report,
    create_venture,
    dashboard_snapshot as ventures_dashboard_snapshot,
    delete_checklist_item,
    delete_customer,
    delete_fulfillment_item,
    delete_venture,
    dismiss_opportunity,
    get_opportunity,
    get_venture,
    init_ventures_db,
    list_automation_suggestions,
    list_checklist_items,
    list_customers,
    list_fulfillment_items,
    list_marketing_content,
    list_opportunities,
    list_revenue_events,
    list_validation_reports,
    list_ventures,
    promote_opportunity,
    recompute_and_store_health,
    update_automation_suggestion_status,
    update_checklist_item_status,
    update_customer_status,
    update_fulfillment_item_status,
    update_venture_concept,
    update_venture_operations_sop,
    update_venture_status,
)
from app.ventures_agent import (
    build_venture_content,
    generate_marketing_content,
    generate_operations_sop,
    narrate_financial_health,
    ScanBusyError,
    describe_existing,
    run_validation,
    scan_for_opportunities,
    scan_run_state,
    scout_automation_opportunities,
    start_scan_run,
)
from app.hf_markets_client import (
    PENDING_ORDER_FILE_PATH,
    read_order_result as read_bridge_order_result,
    write_pending_order as write_bridge_pending_order,
    clear_order_result as clear_bridge_order_result,
)
from app.legacy_vault import LEGACY_VAULT_TOOL_NAMES, LEGACY_VAULT_TOOLS, execute_legacy_vault_tool_call
from app.memory_agent import MEMORY_AGENT_TOOL_NAMES, MEMORY_AGENT_TOOLS, execute_memory_agent_tool_call
from app.operations_agent import OPERATIONS_TOOL_NAMES, OPERATIONS_TOOLS, build_operations_block, execute_operations_tool_call
from app.research_agent import RESEARCH_AGENT_TOOL_NAMES, RESEARCH_AGENT_TOOLS, execute_research_agent_tool_call
from app.web_tools import SERVER_TOOL_LABELS, WEB_FETCH_TOOL, WEB_SEARCH_TOOL, WEB_TOOLS
from app.engineering_agent import (
    ENGINEERING_AGENT_TOOL_NAMES,
    ENGINEERING_AGENT_TOOLS,
    execute_engineering_agent_tool_call,
)
from app.brief import compute_brief
from app.insights import compute_insights
from app.situation_room import compute_situation_room_alerts
from app.connected_apps import (
    CONNECTED_APPS_TOOL_NAMES,
    CONNECTED_APPS_TOOLS,
    compute_connected_apps_status,
    execute_connected_apps_tool_call,
    refresh_connected_apps_cache,
)
from app.search import search_all
from app.triggers import compute_status as compute_trigger_status, maybe_run_daily_digest, run_daily_digest
from app.triggers_db import (
    get_digest_schedule,
    get_market_movers_schedule,
    init_triggers_db,
    list_rules as list_trigger_rules,
    set_rule_enabled,
)
from app.operations_db import init_operations_db, list_open_tasks
from app.db import (
    clear_credits_exhausted,
    create_new_conversation,
    forget_memory_by_id,
    get_active_conversation_id,
    get_credits_exhausted_since,
    get_focus_objective,
    get_local_node_last_seen_at,
    get_ventures_last_viewed_at,
    init_db,
    list_conversations,
    list_decisions_for_venture,
    load_history,
    load_memory_records,
    log_activity,
    log_decision,
    mark_local_node_seen,
    mark_ventures_viewed,
    save_message,
    set_active_conversation,
    set_credits_exhausted,
    set_hf_markets_live_status_postgres,
)
from app.memory import FORGET_MEMORY_TOOL, SAVE_MEMORY_TOOL, build_memory_block, execute_tool_call
from app.focus import FOCUS_TOOL_NAMES, FOCUS_TOOLS, execute_focus_tool_call
from app.scheduled_notifications import (
    SCHEDULED_NOTIFICATION_TOOL_NAMES,
    SCHEDULED_NOTIFICATION_TOOLS,
    execute_scheduled_notification_tool_call,
)
from app.tool_labels import label_for_tool
from app.voice_conversation import VOICE_STYLE_NOTE, turn_check as voice_turn_check
from app.frank_context import FrankContext
from app.document_attachments import (
    ATTACHMENT_CAPABILITY_NOTE,
    ATTACHMENTS_DIR,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_TOTAL_ATTACHMENT_BYTES,
    build_content_block,
)
from app.data_analysis import DATA_ANALYSIS_TOOL_NAMES, DATA_ANALYSIS_TOOLS, execute_data_analysis_tool_call

# Real bug found live (2026-09-05): uvicorn/websockets defaults to a 16MB
# max frame size -- MAX_TOTAL_ATTACHMENT_BYTES (40MB raw) inflates to
# ~55MB once base64-encoded plus JSON structure, well past that default.
# Without raising this, an oversized message never reaches the graceful,
# in-band "[Attached file ... too large]" text block at all -- the
# websocket connection itself gets killed first with a raw protocol error
# (confirmed live: `ConnectionClosedError: ... message too big ... exceeds
# limit of 16777216 bytes`), exactly the "confusing raw error deep in the
# stack" outcome this whole size-cap design was supposed to prevent. Set
# comfortably above MAX_TOTAL_ATTACHMENT_BYTES's own worst-case inflation
# so the application-level cap is what actually governs, not this one.
WS_MAX_SIZE = 64 * 1024 * 1024

# Reliability pass (2026-09-07): one shared constant, reused by every real
# uvicorn bind below and by the hang-watchdog's own health check, so they
# can't silently drift apart the way three independent literal 8731s could.
BACKEND_PORT = 8731
from app.decision_journal import (
    DECISION_JOURNAL_TOOL_NAMES,
    DECISION_JOURNAL_TOOLS,
    execute_decision_journal_tool_call,
)
from app.memory_graph import MEMORY_GRAPH_TOOL_NAMES, MEMORY_GRAPH_TOOLS, execute_memory_graph_tool_call
from app.shadow_mode import SHADOW_MODE_TOOL_NAMES, SHADOW_MODE_TOOLS, execute_shadow_mode_tool_call
from app.personality import SYSTEM_PROMPT
from app.piper_tts import synthesize_wav_bytes

# Explicit path, not load_dotenv()'s default cwd-search — found directly
# (2026-07-28) while testing the SMAppService packaging shim, which can be
# launched from any working directory: load_dotenv() with no argument
# searches from the process's cwd, not from this file's own location, so it
# silently found no .env and left ANTHROPIC_API_KEY unset. Same class of bug
# as the Swift-side cwd assumptions fixed in ProjectPaths.swift — deriving
# from __file__ instead of cwd is the actual fix, not a workaround.
load_dotenv(Path(__file__).parent.parent / ".env")

# Stage 4 prep (2026-09-10): a dual-backend read path, proven against a
# local Postgres instance ahead of any real cloud one existing. Deliberately
# a different variable from the Stage 3 migration tool's own
# MIGRATION_POSTGRES_DSN (app/migration/replicate.py) -- that's a one-off
# script's destination, this is the live app's read source; today they'd
# point at the same local database for testing, but they're different
# concerns that could legitimately diverge later (e.g. testing a fresh
# migration while the live app keeps reading an already-verified copy).
# Defaults to "sqlite" -- today's exact, unchanged behavior -- so leaving
# this unset changes nothing about the other 11 domains or any write route.
DATA_BACKEND = os.environ.get("DATA_BACKEND", "sqlite")
CLOUD_POSTGRES_DSN = os.environ.get("CLOUD_POSTGRES_DSN")

MODEL = "claude-sonnet-5"
# Describe clips (app/post_moments.py) looks at pictures to find each clip's best moments. Tested 2026-10-19 on 168 of Josh's real shots (learning/vision_eval.py):
# claude-sonnet-5-5 scored 8.9% first try / 25.6% top-3, claude-sonnet-5 8.3% / 20.2% (random 6.5% / 18.1%) -- a gap inside the noise, so this is a recommendation, not a proof.
DESCRIBE_MODEL = "claude-sonnet-5-5"   # post_edit_plan.DESCRIBE_MODEL_FOR_ESTIMATES must name the same model (premiere-plugin/e2e/cost_cache_test.py checks)
# Real bug found 2026-07-31: 1024 was cutting off longer replies mid-
# generation (confirmed directly -- a multi-phase SOP relayed from the
# Operations Agent got truncated, twice, in real use). Raising the
# ceiling doesn't undo personality.py's brevity instruction for ordinary
# replies -- that's a soft prompt-level default, not a hard token cap --
# it just stops hard-truncating the genuinely longer replies (relaying a
# drafted document, etc.) that need more room.
#
# Real bug found live (2026-09-29): 4096 was STILL not enough --
# generate_pdf_document's own contract (documents.py) requires the
# entire document body as one markdown string in a single tool call,
# with no continuation mechanism. A substantial document (e.g. a
# founder brief pulling from several other tools first) plus any
# preceding narration text can exceed 4096 tokens combined, hitting
# stop_reason="max_tokens" mid-tool-call -- which silently discarded
# the whole in-flight tool call (see the stop_reason handling below),
# so Frank kept confidently claiming "building it now" with nothing
# ever actually generated. Same failure class already found and fixed
# elsewhere in this codebase for exactly this reason -- ventures_agent.py's
# own long-form generation calls (build_venture_content, generate_operations_sop,
# generate_marketing_content, scout_automation_opportunities) all use
# max_tokens=8192, and agent_codebase_tools.py's own consult loop uses
# 16000 -- raised to match the higher of the two since Frank's main
# loop is the single most tool-diverse, longest-running conversational
# loop in this app and can't predict in advance how much room a given
# turn's tool calls will need.
MAX_TOKENS = 16000
AUTH_TOKEN = get_or_create_token()

# Optional — cloud text-to-speech (see .env.example). Confirmed decision
# (2026-07-29): tried free-tier ElevenLabs first, which turned out to
# block API access to Voice Library voices entirely; then a genuinely
# free local fallback (Piper, app/piper_tts.py); then Joshua decided the
# specific stylized "dark and tough" character voice was worth actually
# paying for. Both paths are kept, not because the free one is a
# placeholder, but because we've already hit two different real
# ElevenLabs failures in one sitting (missing permission, then payment
# required) — /speak below tries ElevenLabs first when configured, and
# falls back to Piper on ANY failure, so Frank never just goes silent.
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID")


ALPHA_MODE_TOOL_NAMES = {tool["name"] for tool in ALPHA_MODE_TOOLS}


class SpeakRequest(BaseModel):
    text: str


class ActivityLogRequest(BaseModel):
    app_name: str


class RegisterDeviceRequest(BaseModel):
    device_name: str


async def verify_token(token: str, request: Request) -> None:
    # Stage 7 prep (2026-09-10): additive, not a replacement -- today's
    # real AUTH_TOKEN keeps working unmodified (the desktop/iOS apps
    # already deployed use it, indefinitely), and a valid per-device
    # session (auth_db.py) is now ALSO accepted. A request must satisfy
    # one of the two; neither existing route protection is weakened, nor
    # is any new route left unprotected.
    #
    # request: Request added (2026-09-11, iPhone independence pass) so
    # this dependency can read app.state.postgres_conn itself -- FastAPI
    # resolves it automatically for every one of the 44+ Depends(verify_token)
    # call sites with zero changes needed at any of them.
    if token == AUTH_TOKEN:
        return
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    if postgres_conn is None and DATA_BACKEND == "postgres":
        # Real bug found live (2026-11-11): slow routes (Scan Now, Run Validation, every Trade Intelligence analysis...) are
        # deliberately given no connection by postgres_pool_scope, so a device token (his iPhone's) was checked against the
        # empty local SQLite file and refused with "invalid or missing token". The Mac never saw it: the main token needs no
        # database. Borrow a connection for just this lookup and give it straight back, before the slow work starts.
        pool = getattr(app.state, "postgres_pool", None)
        if pool is not None:
            async with pool.connection() as conn:
                if await verify_device_session(token, conn):
                    return
            raise HTTPException(status_code=403, detail="invalid or missing token")
    if await verify_device_session(token, postgres_conn):
        return
    raise HTTPException(status_code=403, detail="invalid or missing token")


# Proactive Triggers Layer's scheduler (2026-08-21) -- the first time-based
# background loop in this backend (every prior "automation" is event-
# driven, fired inline from tool-dispatch; see triggers_db.py's docstring).
# A plain asyncio loop, not a new dependency like APScheduler -- one job,
# checked a few times an hour, doesn't earn a scheduling library. 15
# minutes is frequent enough that the digest fires within 15min of
# send_hour without polling so tightly it'd matter if a tick's work took a
# while; maybe_run_daily_digest() itself is a no-op past the first
# successful run each day.
TRIGGER_CHECK_INTERVAL_SECONDS = 900


@asynccontextmanager
async def _pooled_postgres_conn():
    """Yields a fresh, pool-validated connection for the caller's own
    scope when DATA_BACKEND=postgres, else None (SQLite mode -- every
    *_db.py function already handles postgres_conn=None by using SQLite
    instead, unchanged). Replaces the old pattern of reading one
    long-lived app.state.postgres_conn shared across every background
    loop and HTTP request, kept alive by a separate task that could
    swap it out mid-use -- confirmed live (2026-09-22) to silently lose
    a write when a request's own commit raced that swap. A pool checkout
    is validated at checkout time and returned when this scope exits, so
    no two callers ever fight over the same connection object, and nothing
    needs to guess whether it's still alive."""
    if DATA_BACKEND != "postgres" or not hasattr(app.state, "postgres_pool"):
        yield None
        return
    async with app.state.postgres_pool.connection() as conn:
        yield conn


async def _trigger_scheduler_loop() -> None:
    while True:
        async with _pooled_postgres_conn() as postgres_conn:
            try:
                await maybe_run_daily_digest(postgres_conn)
            except Exception as exc:
                print(f"[triggers] scheduler tick failed: {exc}")
            try:
                # Finance's daily Luno balance snapshot (2026-08-21) rides
                # this same tick rather than starting a second background
                # loop -- see app/finance.py's own docstring.
                await maybe_snapshot_luno(postgres_conn)
            except Exception as exc:
                print(f"[finance] Luno snapshot tick failed: {exc}")
            try:
                # HF Markets' daily balance snapshot (2026-08-24) -- same
                # shared-tick reasoning as Luno's above.
                await maybe_snapshot_hf_markets(postgres_conn)
            except Exception as exc:
                print(f"[finance] HF Markets snapshot tick failed: {exc}")
            try:
                # Market movers' daily price-history snapshot (2026-08-25) --
                # same shared-tick reasoning as Luno/HF Markets above.
                await maybe_snapshot_market_prices(postgres_conn)
            except Exception as exc:
                print(f"[triggers] market movers snapshot tick failed: {exc}")
            try:
                # Reliability pass (2026-09-07): Connected Apps' cache, feeding
                # situation_room.py's disconnection alert. Not gated to once a
                # day like the three jobs above -- it re-checks unconditionally
                # every tick, see connected_apps.py's own docstring.
                await refresh_connected_apps_cache(postgres_conn)
            except Exception as exc:
                print(f"[connected_apps] cache refresh tick failed: {exc}")
        await asyncio.sleep(TRIGGER_CHECK_INTERVAL_SECONDS)


# Google Calendar sync (2026-08-27) -- a second periodic loop rather than
# folding into _trigger_scheduler_loop above, since this one needs its own
# cadence (calendar events change often enough that 15 minutes is worth
# keeping tight, independent of the Triggers/Finance ticks living on the
# same 900s interval already). Keeps the cache in calendar_db.py warm so
# list_calendar_events reads it instantly rather than paying Google API
# latency on every Frank turn. A no-op (fails soft, returns immediately)
# until Google is actually connected via /auth/google/start.
CALENDAR_SYNC_INTERVAL_SECONDS = 900


async def _calendar_sync_loop() -> None:
    while True:
        # Same pooled-checkout pattern as _trigger_scheduler_loop -- this
        # loop only ever runs in Mac mode (never started in cloud mode, see
        # run()), but still writes to shared Postgres when DATA_BACKEND=
        # postgres so the cloud instance's own reads see the same fresh
        # calendar data, not a Mac-only-visible cache.
        async with _pooled_postgres_conn() as postgres_conn:
            try:
                await sync_calendar_cache(postgres_conn)
            except Exception as exc:
                print(f"[calendar] sync tick failed: {exc}")
        await asyncio.sleep(CALENDAR_SYNC_INTERVAL_SECONDS)


HF_MARKETS_LIVE_PUSH_INTERVAL_SECONDS = 60


async def _hf_markets_live_push_loop(app: FastAPI) -> None:
    """Bridges HF Markets' live floating P&L to the cloud (2026-09-12) --
    hf_markets_client.py's local MT5 file only ever exists on this Mac's
    disk, so Render (what iOS talks to) had no way to see it at all.
    Mac-only (see its lifespan() registration, gated the same as
    _trigger_scheduler_loop/_calendar_sync_loop) -- Render could never
    read the file anyway. 60s matches the MT5 Expert Advisor's own write
    cadence (PcorpBalanceExport.mq5, see hf_markets_client.py's
    docstring) -- polling more often than the source itself updates
    would just resend the same number. Fails soft on every path (no EA
    running yet, a transient write failure) -- app/finance.py's
    get_hf_markets_live_status_for_dashboard() already treats a stale-or-
    missing cloud value as "nothing to show," same honest posture as
    every other local-file read in this app."""
    while True:
        await asyncio.sleep(HF_MARKETS_LIVE_PUSH_INTERVAL_SECONDS)
        if not hasattr(app.state, "postgres_pool"):
            continue
        status = get_hf_markets_live_status()
        if status is None:
            continue
        try:
            # A fresh checkout every tick (2026-09-22, replacing one
            # long-lived shared connection + a racing background health
            # check) -- the pool validates the connection at checkout
            # time, so there's no longer a window where this loop's own
            # write can land on a connection another task just closed
            # out from under it. See lifespan()'s own comment for the
            # full reasoning behind this change.
            async with app.state.postgres_pool.connection() as conn:
                await set_hf_markets_live_status_postgres(
                    conn, status["balance"], status["equity"], status["currency"], status["updated_at"]
                )
        except Exception as exc:
            print(f"[hf_markets_live_push] failed: {type(exc).__name__}: {exc}")


# 5s (was 20s, 2026-09-22) -- matches PCorpBridge_PollSeconds' own drop
# to 5s: a real live test showed the combined ~40s worst-case latency
# (this loop's 20s + the bridge's own 20s) let USA100 drift several
# points past the 50-point price-staleness tolerance before an approval
# was even checked. ~10s worst-case latency now, tolerance unchanged.
TRADE_PROPOSAL_SYNC_INTERVAL_SECONDS = 5
# Matches the plan doc's PCorpBridge_MaxCommandAgeSeconds -- if the bridge
# EA hasn't produced a result within this window (MT5 not running, chart
# not attached, Wine/MT5 crashed), stop waiting on it rather than polling
# forever; the proposal is left 'approved' with no result, visible to Josh
# as stuck rather than silently retried.
TRADE_PROPOSAL_RESULT_TIMEOUT_SECONDS = 900


async def _trade_proposal_sync_loop(app: FastAPI) -> None:
    """The Mac-only bridge between a phone-approved proposal (a row in the
    shared Postgres trade_proposals table, reachable from anywhere) and
    PCorpExecutionBridge.mq5 (a separate MQL5 Expert Advisor that can only
    ever see this Mac's own filesystem, via MT5 running under Wine). An
    approval from the phone only ever changes a Postgres row -- nothing
    else bridges it to the Mac's MQL5 Files directory unless this loop
    does. Mac-only for the same reason as the two scheduler loops and
    hf_markets_live_push_loop above: this literally cannot run anywhere
    else, since only the Mac can see the bridge EA's files at all.

    One proposal in flight at a time, by construction: it only starts a
    new one once pcorp_pending_order.json is confirmed absent (the
    previous cycle's write already consumed), so a slow/stuck bridge
    naturally serializes rather than racing multiple command files."""
    while True:
        await asyncio.sleep(TRADE_PROPOSAL_SYNC_INTERVAL_SECONDS)
        if not hasattr(app.state, "postgres_pool"):
            continue
        try:
            # A fresh pool checkout for this whole tick (2026-09-22,
            # replacing the old shared app.state.postgres_conn + racing
            # background health check) -- this is the exact loop whose
            # own approve-write got silently lost to that race during
            # live testing. The pool validates the connection at
            # checkout, so there's no longer a window for another task's
            # reconnect to swap it out mid-use.
            async with app.state.postgres_pool.connection() as conn:
                try:
                    approved = await list_proposals(status="approved", postgres_conn=conn)
                except Exception as exc:
                    print(f"[trade_proposal_sync] failed to list approved proposals: {type(exc).__name__}: {exc}")
                    continue

                for proposal in approved:
                    if proposal["command_written_at"] is None:
                        # Never write a second command file while one is
                        # still outstanding -- if PENDING_ORDER_FILE_PATH
                        # already exists, a previous proposal's command
                        # hasn't been picked up by the bridge yet; wait
                        # rather than overwrite it.
                        if PENDING_ORDER_FILE_PATH.exists():
                            continue
                        try:
                            # MQL5's StringToTime only parses
                            # "yyyy.mm.dd hh:mi:ss" (dot-separated date)
                            # -- Postgres/SQLite both return
                            # "yyyy-mm-dd hh:mi:ss[.ffffff]" (dash-
                            # separated). Reformatted here rather than in
                            # MQL5 (no datetime library there beyond
                            # StringToTime itself) so
                            # PCorpBridge_MaxCommandAgeSeconds' staleness
                            # check actually has a parseable timestamp to
                            # compare against -- a silent parse failure
                            # would otherwise mean that check never fires
                            # at all.
                            approved_dt = datetime.fromisoformat(proposal["resolved_at"])
                            write_bridge_pending_order({
                                "proposal_id": proposal["id"],
                                "symbol": proposal["symbol"],
                                "direction": proposal["direction"],
                                "entry_price": proposal["entry_price"],
                                "stop_loss": proposal["stop_loss"],
                                "take_profit": proposal["take_profit"],
                                "risk_pct": proposal["risk_pct"],
                                "approved_at": approved_dt.strftime("%Y.%m.%d %H:%M:%S"),
                                "comment": f"pcorp-{proposal['id']}",
                            })
                            await mark_command_written(proposal["id"], postgres_conn=conn)
                        except Exception as exc:
                            print(f"[trade_proposal_sync] failed to write command for #{proposal['id']}: {type(exc).__name__}: {exc}")
                        continue

                    # Command already written -- watching for the bridge's result.
                    result = read_bridge_order_result()
                    if result is None or result.get("proposal_id") != proposal["id"]:
                        # Real timeout, checked against when THIS proposal's
                        # command was written, not wall-clock since the loop
                        # started -- an old stuck proposal must not block a later
                        # one from ever timing out too.
                        written_at = datetime.fromisoformat(proposal["command_written_at"])
                        if written_at.tzinfo is None:
                            written_at = written_at.replace(tzinfo=timezone.utc)
                        age = (datetime.now(timezone.utc) - written_at).total_seconds()
                        if age > TRADE_PROPOSAL_RESULT_TIMEOUT_SECONDS:
                            try:
                                await record_execution_result(
                                    proposal["id"], success=False, ticket=None,
                                    result_summary="Timed out waiting for the execution bridge -- MT5/the bridge EA may not be running.",
                                    postgres_conn=conn,
                                )
                            except Exception as exc:
                                print(f"[trade_proposal_sync] failed to record timeout for #{proposal['id']}: {type(exc).__name__}: {exc}")
                        continue

                    try:
                        await record_execution_result(
                            proposal["id"],
                            success=bool(result.get("success")),
                            ticket=str(result["ticket"]) if result.get("ticket") else None,
                            result_summary=json.dumps(result),
                            postgres_conn=conn,
                        )
                        clear_bridge_order_result()
                    except Exception as exc:
                        print(f"[trade_proposal_sync] failed to record result for #{proposal['id']}: {type(exc).__name__}: {exc}")
        except Exception as exc:
            print(f"[trade_proposal_sync] tick failed: {type(exc).__name__}: {exc}")


# Automated market scan (2026-09-22, confirmed with Josh directly: hourly,
# USA100/NDX only, in-app banner rather than a push notification -- real
# push requires a paid Apple Developer account, which he's declined
# before). This loop ONLY EVER CREATES a proposal (status='pending'),
# exactly the same inert row a manually-typed one is -- it never
# approves or executes anything itself. The human-approval boundary this
# whole feature exists to enforce is completely unchanged by this: the
# only thing automated here is noticing a setup might be worth looking
# at, never authorizing money to move.
MARKET_SCAN_INTERVAL_SECONDS = 3600
MARKET_SCAN_SYMBOL = "USA100"
# Distinguishes a scan-generated proposal from one Josh typed himself --
# no separate DB column for this; a plain, greppable prefix on reasoning
# is enough for the loop's own duplicate-avoidance check below and for
# the UI to label these differently.
MARKET_SCAN_REASONING_PREFIX = "[Automated hourly scan] "


async def _market_scan_loop(app: FastAPI) -> None:
    """Once an hour, asks the same Trading Signals agent
    (generate_signal) Josh can already trigger by hand whether USA100
    has a real, concrete setup worth a look -- if it comes back with an
    actual suggested_trade (the same well-defined block extract_trade_
    suggestion already parses for the UI's own "Propose This Trade"
    button, never free-form prose), stages it as a normal pending
    proposal. If the model says there's no clear setup right now (the
    common case), suggested_trade is None and nothing is created --
    this loop doesn't lower the bar for what counts as worth proposing
    just because it's running unattended.

    Skips the tick entirely if a scan-generated proposal for this
    symbol is already sitting pending -- otherwise every quiet hour
    with the same lingering setup would pile up a fresh duplicate
    before Josh has even seen the last one."""
    while True:
        await asyncio.sleep(MARKET_SCAN_INTERVAL_SECONDS)
        if not hasattr(app.state, "postgres_pool"):
            continue
        try:
            async with app.state.postgres_pool.connection() as conn:
                pending = await list_proposals(status="pending", postgres_conn=conn)
                already_queued = any(
                    p["symbol"] == MARKET_SCAN_SYMBOL and p["reasoning"].startswith(MARKET_SCAN_REASONING_PREFIX)
                    for p in pending
                )
                if already_queued:
                    continue

                api_key = os.environ.get("ANTHROPIC_API_KEY")
                if not api_key:
                    continue
                client = AsyncAnthropic(api_key=api_key)
                reply, _history = await ti_generate_signal(client, MARKET_SCAN_SYMBOL)
                _cleaned_reply, suggested_trade = extract_trade_suggestion(reply)
                if suggested_trade is None:
                    continue

                await create_proposal(
                    suggested_trade["symbol"],
                    suggested_trade["direction"],
                    suggested_trade["entry_price"],
                    suggested_trade["stop_loss"],
                    suggested_trade["take_profit"],
                    suggested_trade["risk_pct"],
                    MARKET_SCAN_REASONING_PREFIX + _cleaned_reply,
                    postgres_conn=conn,
                )
                print(f"[market_scan] proposed a {suggested_trade['direction']} on {suggested_trade['symbol']}")
        except Exception as exc:
            print(f"[market_scan] tick failed: {type(exc).__name__}: {exc}")


# VENTURES Opportunity Radar (2026-09-23, Phase 1) -- daily, not hourly
# like the trading market scan: opportunity discovery is inherently
# slower-moving than a trading signal, and a daily cadence avoids
# showing Josh the same idea repeated many times before he's even
# looked at the last one. Flagged for his own adjustment once he's
# tried it. Same "only ever creates an inert record" boundary as the
# trading scan -- an opportunity needs Josh's own explicit "Promote"
# tap to become a real venture; nothing here spends money, launches
# anything, or contacts a customer.
VENTURE_SCAN_INTERVAL_SECONDS = 86400
# A short hand-maintained frame (who Josh is, what kind of builder he
# is) -- still genuinely useful and not something raw DB rows replace --
# followed by his REAL, live Alpha Mode Media/Joshx business data below.
# Previously (Phase 1-4) this was a static string with no live read of
# his actual business systems, flagged as open after every phase.
VENTURES_JOSH_CONTEXT_FRAMING = (
    "Josh is a filmmaker and entrepreneur, co-founder of Alpha Mode Media (a creative/content production "
    "business) and a freelance creative doing client video/photo work (tracked in P Corp OS's own Joshx "
    "division). He's technically comfortable, is building a systematic algorithmic trading setup, and has "
    "existing production workflows, editing templates, and client-facing processes from his creative work "
    "that could plausibly be repackaged as products or services beyond one-off client jobs. Below is his "
    "REAL, current business data -- ground opportunity/validation/marketing/financial/automation output in "
    "this specifically (his actual clients, projects, deliverables, invoices), not just the general framing "
    "above."
)


# The Radar's own framing (2026-11-11): his business data is background on his skills and assets, not the lane to stay in. Every other
# Ventures agent still uses VENTURES_JOSH_CONTEXT_FRAMING, because judging a specific venture should lean on his real numbers.
VENTURES_SCAN_CONTEXT_FRAMING = (
    "Josh is a filmmaker and entrepreneur in South Africa, co-founder of Alpha Mode Media (a creative/content production "
    "business) and a freelance creative (his Joshx work). He's technically comfortable (he builds his own software and a "
    "systematic trading setup) and has production workflows, editing templates and client processes. Below is his real "
    "business data: use it to understand his skills, assets and audience, NOT as the only area to look in."
)


async def build_ventures_josh_context(postgres_conn=None, *, for_scan: bool = False) -> str:
    """Reuses the exact same block-builders already folded into Frank's
    own system prompt (build_alpha_mode_block/build_joshx_block) -- no
    new summarize logic, just composing already-proven real data."""
    parts = [VENTURES_SCAN_CONTEXT_FRAMING if for_scan else VENTURES_JOSH_CONTEXT_FRAMING]
    alpha_mode_block = await build_alpha_mode_block(postgres_conn)
    if alpha_mode_block:
        parts.append(alpha_mode_block)
    joshx_block = await build_joshx_block(postgres_conn)
    if joshx_block:
        parts.append(joshx_block)
    return "".join(parts)
# Avoids piling up review work if Josh hasn't opened the app in a
# while -- past this many un-reviewed opportunities, the scan skips
# rather than adding more on top of a backlog he hasn't seen yet.
VENTURE_SCAN_MAX_PENDING = 10


def _venture_scan_work(source: str, *, record_audit: bool):
    """The whole scan as a job for start_scan_run: read Josh's context, ask Claude (searches and page reads, minutes), save
    what it found. The database is only touched in two short checkouts -- never held open across the Claude call."""
    async def work(run: dict) -> None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY not set.")
        async with _pooled_postgres_conn() as postgres_conn:
            josh_context = await build_ventures_josh_context(postgres_conn, for_scan=True)
            existing = describe_existing(await list_opportunities(postgres_conn=postgres_conn), await list_ventures(postgres_conn))
        client = AsyncAnthropic(api_key=api_key)
        reply, opportunities = await scan_for_opportunities(client, josh_context, metrics=run["metrics"], source=source, existing=existing)
        created_ids = []
        async with _pooled_postgres_conn() as postgres_conn:
            for opp in opportunities:
                new_id = await create_opportunity(
                    opp["name"], opp["description"], opp["revenue_model"], opp["setup_cost"],
                    opp["automation_potential"], opp["owner_time_required"], opp["confidence"],
                    opp["risks"], opp["recommended_next_step"], source="radar", postgres_conn=postgres_conn,
                )
                created_ids.append(new_id)
            if record_audit:
                await record_tool_call("venture_opportunity_scan_ui", {"created_ids": created_ids, **run["metrics"]}, "ok", postgres_conn)
        run["reply"], run["created_ids"] = reply, created_ids
        skipped = run["metrics"].get("repeat_details") or []
        unreadable = run["metrics"].get("unreadable_blocks") or 0
        off_brief = run["metrics"].get("off_brief") or []
        if skipped:
            names = "; ".join(f"\"{s['name']}\" (same as \"{s['repeat_of']}\", {s['repeat_of_status']})" for s in skipped)
            if created_ids:
                n = len(created_ids)
                run["message"] = f"Found {n} new opportunit{'y' if n == 1 else 'ies'}. Skipped {len(skipped)} repeat{'' if len(skipped) == 1 else 's'}: {names}."
            else:
                run["message"] = f"Nothing new this time: it only came up with ideas you already have. Skipped: {names}."
        if unreadable:  # the model wrote them but they couldn't be used: say so instead of "nothing found"
            note = f"{unreadable} idea{'' if unreadable == 1 else 's'} came back incomplete and couldn't be saved (see the backend log)."
            if run["message"]:
                run["message"] += " " + note
            else:
                n = len(created_ids)
                run["message"] = (f"Found {n} new opportunit{'y' if n == 1 else 'ies'}. " if created_ids else "Nothing saved. ") + note
        if off_brief:  # ideas it rated as not automatic, too time-hungry or too costly to start: say which, never silently
            names = "; ".join(f"\"{o['name']}\" ({o['reason']})" for o in off_brief)
            note = f"Left out {len(off_brief)} that didn't fit your brief: {names}."
            if run["message"]:
                run["message"] += " " + note
            else:
                n = len(created_ids)
                run["message"] = (f"Found {n} new opportunit{'y' if n == 1 else 'ies'}. " if created_ids else "Nothing new that fits your brief this time. ") + note
    return work


async def _venture_scan_loop(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(VENTURE_SCAN_INTERVAL_SECONDS)
        if not hasattr(app.state, "postgres_pool"):
            continue
        try:
            current = scan_run_state()
            if current is not None and current["state"] == "running":
                continue  # Josh started one by hand
            async with app.state.postgres_pool.connection() as conn:
                pending = await list_opportunities(status="new", postgres_conn=conn)
            if len(pending) >= VENTURE_SCAN_MAX_PENDING or not os.environ.get("ANTHROPIC_API_KEY"):
                continue
            start_scan_run(_venture_scan_work("daily", record_audit=False), source="daily")
        except Exception as exc:
            print(f"[venture_scan] tick failed: {type(exc).__name__}: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Real bug found live during the reliability pass (2026-09-07): adding
    # a nullable app_state column (db.py's credits_exhausted_since)
    # crashed startup with "sqlite3.OperationalError: duplicate column
    # name" -- _run_dual's two concurrent lifespan entries (see the
    # elevenlabs_client/scheduler-task guards below) both ran init_db()'s
    # check-then-ALTER migration at the same time, so both saw the column
    # missing before either had committed adding it. CREATE TABLE IF NOT
    # EXISTS tolerates a concurrent double-run fine, which is presumably
    # why this block was never guarded before -- but a plain ALTER TABLE
    # migration doesn't, and every init_*_db() function has at least one.
    # Same app.state guard as the block below, just covering this whole
    # sequence instead of one task/client each. Critically, the flag is
    # set BEFORE any of the awaits below, not after: both lifespan
    # entries run on the same single-threaded event loop, so a plain
    # synchronous check-then-set with no `await` between them can't be
    # interleaved by the other coroutine -- setting it only after all the
    # awaits finished would reopen the exact same race, since the second
    # entry could reach this check during any one of those await points.
    # task_5151ca8b (flagged 2026-09-25 during POST Phase 4): the plain
    # boolean flag below only prevents the SECOND lifespan entry from
    # re-running these migrations -- it gives no happens-before guarantee
    # that the second entry won't reach its own copy of the loop-
    # registration code further down (line ~965) before the first
    # entry's migrations have actually committed. An asyncio.Event-based
    # fix was attempted live here (2026-09-28) to close this properly,
    # but it produced a real, reproducible deadlock instead: with
    # TAILSCALE_IP set (this Mac's own dual-bind _run_dual path), the
    # second uvicorn instance never reached "Uvicorn running" across
    # three separate restarts, even waiting up to 20s -- root cause not
    # yet understood (the event's .set() call is unconditional and did
    # execute, based on the first instance completing normally), reverted
    # rather than risk the hang-watchdog force-killing the process every
    # ~90s in production. In practice every loop that touches Postgres
    # already wraps its own access in try/except Exception, so this race
    # self-heals on the very next tick when it does fire (confirmed
    # directly during POST Phase 5 -- it doesn't even reproduce on every
    # restart) -- left as a known, low-severity, still-open race rather
    # than shipped as a broken "fix."
    if not hasattr(app.state, "db_initialized"):
        app.state.db_initialized = True
        await init_db()
        await init_alpha_mode_db()
        await init_operations_db()
        await init_personal_db()
        await init_joshx_db()
        await init_people_db()
        await init_finance_db()
        await init_automations_db()
        await init_automation_rules_db()
        await init_audit_db()
        await init_triggers_db()
        await init_email_db()
        await init_calendar_db()
        await init_auth_db()
        await init_trade_intelligence_db()
        await init_trade_proposals_db()
        await init_ventures_db()
        await init_post_db()
    # A single reused httpx client, not one per /speak call — real bug
    # found and fixed 2026-07-30: creating a fresh AsyncClient() per
    # request meant paying a full DNS+TLS handshake to ElevenLabs every
    # single time, confirmed directly (curl timing showed the exact same
    # request taking 4.9s cold vs 1.1s with a warm connection). One
    # long-lived client with connection keep-alive removes that entirely.
    # Real bug found live (2026-08-24, via Finance's Luno snapshot
    # writing every asset twice with identical timestamps): when
    # TAILSCALE_IP is set, run() below starts TWO uvicorn.Server
    # instances against this same `app` object (_run_dual -- one for
    # 127.0.0.1, one for the Tailscale IP). Each server's ASGI lifecycle
    # independently enters this lifespan on startup, so without a guard,
    # both the ElevenLabs client and the scheduler task were being
    # created twice -- two competing copies of _trigger_scheduler_loop
    # racing in the same process, both hitting the same SQLite files.
    # `app.state` is the one thing genuinely shared between both
    # lifespan entries (same Python object underneath), so it's used
    # here as the guard. This was pre-existing and affected the Triggers
    # Layer's own digest scheduling too, not just Finance -- Finance's
    # snapshot just made it visible first.
    if not hasattr(app.state, "elevenlabs_client"):
        app.state.elevenlabs_client = httpx.AsyncClient(timeout=30.0)
    # Stage 4 prep: only touched when DATA_BACKEND=postgres is explicitly
    # set -- SQLite-mode startup (today's default, every real deployment
    # right now) never reaches this block at all. Fails loud on a missing/
    # unreachable DSN rather than silently falling back to SQLite, matching
    # this codebase's own "fail loud on config errors" discipline elsewhere
    # (e.g. digest_notification.py's check=True) -- a silent fallback here
    # would mean a misconfigured cloud-read test looked like it passed
    # while actually still reading local SQLite the whole time.
    # task_5151ca8b fix (2026-09-29): the guard used to be
    # `not hasattr(app.state, "postgres_pool")` with `app.state.postgres_pool`
    # assigned BEFORE `.open()`/the migrations below -- so the LOSING
    # lifespan entry's own hasattr check could pass while the pool was
    # still mid-setup, letting it race ahead into the loop-registration
    # block below and start a background task against a pool that
    # wasn't actually open or migrated yet. Fixed with the same two-part
    # pattern already proven for `db_initialized` just above (a
    # synchronous claim before any await, real setup on a local
    # variable, `app.state.postgres_pool` assigned only once fully
    # ready) -- except the LOSING entry here can't just skip ahead like
    # `db_initialized`'s does, since it genuinely needs a ready pool
    # before it's safe to proceed, so it plain-polls
    # (`asyncio.sleep` in a loop) until the pool appears. Deliberately
    # NOT an asyncio.Event: an Event-based version of this exact fix was
    # tried live on 2026-09-28 and produced a real, reproducible
    # deadlock (the second uvicorn instance never reached "Uvicorn
    # running" across three restarts, root cause never identified) and
    # was reverted rather than risk it in production. This polling
    # version was verified first in complete isolation (a standalone
    # two-uvicorn-instance repro matching _run_dual's exact structure,
    # 23 runs across three migration-delay profiles from 1ms to 3s, zero
    # hangs and zero races) before being applied here.
    if DATA_BACKEND == "postgres" and not hasattr(app.state, "postgres_setup_started"):
        app.state.postgres_setup_started = True
        if not CLOUD_POSTGRES_DSN:
            raise RuntimeError("DATA_BACKEND=postgres requires CLOUD_POSTGRES_DSN to be set.")
        # Real connection pool (2026-09-22), replacing one long-lived
        # shared connection plus a periodic health-check-and-swap task.
        # That combination caused a real, confirmed live bug: a request
        # (the trade-proposal approve route) would capture
        # app.state.postgres_conn, then the health-check loop -- a
        # SEPARATE asyncio task -- would detect it dead and silently
        # replace it mid-request, so the request's own later commit()
        # either raised (a real psycopg.OperationalError: connection
        # socket closed, seen live) or, worse, appeared to succeed while
        # the actual write never landed. That outage-era comment (2026-
        # 09-11) that used to live here explains the ORIGINAL problem
        # (a connection can go silently dead) but the fix it describes
        # (swap-in-place, read fresh via getattr) is exactly what
        # created the NEW race. A pool has no such race by construction:
        # every caller checks out its OWN connection for its OWN scope
        # (a request, a background-loop tick), gets it health-validated
        # at checkout time, and returns it when done -- nothing else can
        # ever swap a connection out from under a caller still using it.
        # min_size=1 keeps at least one warm; max_size=10 comfortably
        # covers real concurrent usage (confirmed live: 30 fully
        # concurrent create+approve+verify cycles ran clean; a
        # deliberately unrealistic 60-way burst hit PoolTimeout at
        # max_size=5, which is why this is 10, not 5 -- real usage here
        # is one person on at most two devices plus a handful of
        # background loops, nowhere near even the 30-way figure) without
        # over-provisioning Postgres-side connections.
        _postgres_pool = AsyncConnectionPool(
            conninfo=CLOUD_POSTGRES_DSN,
            min_size=1,
            max_size=10,
            kwargs={"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3},
            open=False,
        )
        await _postgres_pool.open()
        async with _postgres_pool.connection() as conn:
            await init_trade_intelligence_db(postgres_conn=conn)
            await init_trade_proposals_db(postgres_conn=conn)
            await init_ventures_db(postgres_conn=conn)
            await init_post_db(postgres_conn=conn)
        # Assigned to app.state only now that the pool is genuinely open
        # AND every migration above has committed -- this single
        # attribute existing is what the rest of the app (including the
        # other lifespan entry, below) treats as "safe to use."
        app.state.postgres_pool = _postgres_pool
    elif DATA_BACKEND == "postgres":
        # Lost the race to set up the pool -- wait for the winning
        # entry's own setup (above) to actually finish, not just start,
        # before proceeding to the loop-registration block below (which
        # could otherwise start a background task against a pool that
        # doesn't exist yet, or isn't open/migrated yet).
        while not hasattr(app.state, "postgres_pool"):
            await asyncio.sleep(0.02)
    # Cloud mode never runs these loops at all (2026-09-10): there's no
    # lock of any kind (advisory or otherwise) preventing the Mac and a
    # cloud instance from both independently running the daily digest,
    # Luno/HF Markets/market-mover snapshots, and calendar sync against
    # the same shared Postgres once more domains go live there -- rather
    # than build new distributed-locking infrastructure, the Mac stays the
    # sole runner of background jobs, exactly today's behavior. This is
    # also the only place the digest's Mac-only notification delivery
    # could run anyway, so it's not a real loss.
    if not os.environ.get("PORT"):
        if not hasattr(app.state, "trigger_scheduler_task"):
            app.state.trigger_scheduler_task = asyncio.create_task(_trigger_scheduler_loop())
        if not hasattr(app.state, "calendar_sync_task"):
            app.state.calendar_sync_task = asyncio.create_task(_calendar_sync_loop())
        # POST ingestion worker (2026-09-25) -- deliberately ungated on
        # DATA_BACKEND, unlike the trade-proposal/venture loops below:
        # those bridge a phone-approved action to Mac-only execution
        # across shared Postgres, but POST has no such cross-device half
        # to build (picking a source drive requires a live listing only
        # this Mac can produce) -- it's solo Mac-only end to end and
        # should work identically on plain local SQLite or Postgres,
        # exactly like the calendar-sync loop just above.
        if not hasattr(app.state, "post_ingest_task"):
            app.state.post_ingest_task = asyncio.create_task(_post_ingest_loop(app))
        # Reads the auto-save copies Premiere writes for POST shoots' projects (2026-10-21) so Josh's edits are learned from while he makes them: read-only, one small
        # file at a time through the drive guard, local only, switchable off (see post_autosave.py). Ungated for the same reason as the ingest worker above.
        if not hasattr(app.state, "autosave_watch_task"):
            app.state.autosave_watch_task = asyncio.create_task(autosave_watch_loop(app))
        # HF Markets' live bridge (2026-09-12) -- Mac-only for the same
        # reason as the two loops above, plus there's simply nothing to
        # push in SQLite mode (no shared cloud DB for Render to read from).
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "hf_markets_live_push_task"):
            app.state.hf_markets_live_push_task = asyncio.create_task(_hf_markets_live_push_loop(app))
        # Trade proposal execution bridge (2026-09-22) -- Mac-only for the
        # same reason as hf_markets_live_push_task just above: only this
        # Mac can see PCorpExecutionBridge.mq5's files at all.
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "trade_proposal_sync_task"):
            app.state.trade_proposal_sync_task = asyncio.create_task(_trade_proposal_sync_loop(app))
        # Automated hourly market scan (2026-09-22) -- Mac-only for the
        # same "avoid two instances double-running the same background
        # job against shared Postgres" reasoning as every other loop
        # here (see the comment on _trigger_scheduler_loop's own
        # registration above), not because it needs the filesystem.
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "market_scan_task"):
            app.state.market_scan_task = asyncio.create_task(_market_scan_loop(app))
        # VENTURES Opportunity Radar (2026-09-23) -- same Mac-only
        # reasoning as every other loop here.
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "venture_scan_task"):
            app.state.venture_scan_task = asyncio.create_task(_venture_scan_loop(app))
        # Describe an edit from the phone (2026-11-18, reel autopilot 6b) -- Mac-only: planning needs this Mac's drives. The phone leaves a sentence in the
        # shared database (post_chat_relay.py); this loop understands it, writes the card back, and runs it when the phone presses Go.
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "edit_chat_relay_task"):
            app.state.edit_chat_relay_task = asyncio.create_task(_edit_chat_relay_loop(app))
        # Frank's hands on the Mac, asked from the phone (2026-11-20, mac_tools.py) -- Mac-only by definition: it runs what the phone queued.
        if DATA_BACKEND == "postgres" and not hasattr(app.state, "mac_actions_task"):
            app.state.mac_actions_task = asyncio.create_task(_mac_actions_loop(app))
    # Frank's background information, kept ready (2026-11-14, app/frank_context.py). Read-only, so it runs on the Mac and on
    # Render alike. Each refresh borrows a pool connection for one pass (`pool.connection()` hands it back reset).
    if not hasattr(app.state, "frank_context_task"):
        connect = (lambda: app.state.postgres_pool.connection()) if DATA_BACKEND == "postgres" and hasattr(app.state, "postgres_pool") else None
        app.state.frank_context_task = asyncio.create_task(FRANK_CONTEXT.run(connect))
    yield
    if hasattr(app.state, "frank_context_task"):
        app.state.frank_context_task.cancel()
        del app.state.frank_context_task
    if hasattr(app.state, "trigger_scheduler_task"):
        app.state.trigger_scheduler_task.cancel()
        del app.state.trigger_scheduler_task
    if hasattr(app.state, "calendar_sync_task"):
        app.state.calendar_sync_task.cancel()
        del app.state.calendar_sync_task
    if hasattr(app.state, "post_ingest_task"):
        app.state.post_ingest_task.cancel()
        del app.state.post_ingest_task
    if hasattr(app.state, "autosave_watch_task"):
        app.state.autosave_watch_task.cancel()
        del app.state.autosave_watch_task
    if hasattr(app.state, "hf_markets_live_push_task"):
        app.state.hf_markets_live_push_task.cancel()
        del app.state.hf_markets_live_push_task
    if hasattr(app.state, "trade_proposal_sync_task"):
        app.state.trade_proposal_sync_task.cancel()
        del app.state.trade_proposal_sync_task
    if hasattr(app.state, "market_scan_task"):
        app.state.market_scan_task.cancel()
        del app.state.market_scan_task
    if hasattr(app.state, "venture_scan_task"):
        app.state.venture_scan_task.cancel()
        del app.state.venture_scan_task
    if hasattr(app.state, "edit_chat_relay_task"):
        app.state.edit_chat_relay_task.cancel()
        del app.state.edit_chat_relay_task
    if hasattr(app.state, "mac_actions_task"):
        app.state.mac_actions_task.cancel()
        del app.state.mac_actions_task
    if hasattr(app.state, "elevenlabs_client"):
        await app.state.elevenlabs_client.aclose()
        del app.state.elevenlabs_client
    if hasattr(app.state, "postgres_pool"):
        await app.state.postgres_pool.close()
        del app.state.postgres_pool


app = FastAPI(title="P Corp OS Backend", lifespan=lifespan)


@app.exception_handler(DriveNotResponding)
async def _drive_not_responding(_request: Request, exc: DriveNotResponding) -> JSONResponse:
    """The external drive didn't answer (see ssd_guard.py): a plain 503 the apps show as-is, never a frozen backend."""
    return JSONResponse(status_code=503, content={"detail": exc.message})


# Real bug found live (2026-09-22, same night as the pool migration
# itself): these specific routes do a brief DB read, then a slow
# external Claude API call (real search/thinking, confirmed to take
# 7+ minutes with an attached image) before returning anything. Holding
# a pooled connection open for that ENTIRE span -- what the middleware
# below does for every other route -- means the connection can go stale
# from simply sitting idle that long (confirmed live: Postgres closed it
# server-side mid-request), so the final commit-on-release fails and a
# request that already did all the expensive LLM work still 500s. It
# also starves the pool of a connection for minutes over something that
# needs it for milliseconds.
#
# Listed as exact paths, not a blanket "/trade-intelligence/" prefix --
# the trades/proposals CRUD routes under that same prefix are fast,
# pure-DB operations with no LLM call at all, and still want (and are
# safe with) the normal whole-request checkout every other route gets.
# Only the ones that actually call a Claude endpoint manage their own,
# much shorter-lived checkout instead (see e.g. trade_intelligence_setup).
_SLOW_ROUTE_PATHS = frozenset({
    "/trading/festx/read",   # 2026-11-18: a Claude call on chart screenshots (tens of seconds); takes its own short connection afterwards
    "/trade-intelligence/chart-analysis",
    "/trade-intelligence/setup",
    "/trade-intelligence/position-review",
    "/trade-intelligence/signal",
    "/trade-intelligence/trades/breakdown",
    "/ventures/opportunities/scan",
})
# The two above all have literal, static paths -- a plain frozenset membership
# check works. /ventures/{id}/validate and /ventures/{id}/build (2026-09-24,
# Phase 2) are also slow (a real Claude call) but have a dynamic venture_id
# path segment, so they need a pattern match instead of exact-string matching.
_SLOW_VENTURE_ROUTE_RE = re.compile(
    r"^/ventures/\d+/(validate|build|financial-analysis|marketing-content|operations-sop|automation-scan)$"
)
# POST Phase 8b's own visual-analysis route -- a real Claude vision call,
# same reasoning as the venture routes above, with two dynamic path
# segments (job_id, file_id) instead of one.
_SLOW_POST_VISION_ROUTE_RE = re.compile(r"^/post/jobs/\d+/files/\d+/visual-analysis$")
# Edit plan + preview routes (2026-10-07): song analysis and video rendering take seconds to a minute, so
# they manage their own short-lived connection like the other slow routes (no pooled one held across ffmpeg).
_SLOW_POST_EDIT_ROUTE_RE = re.compile(r"^/post/jobs/\d+/(edit-plan|edit-preview|find-moments|edit-variants)$")


def _is_slow_route(method: str, path: str) -> bool:
    # Method-checked, not just path -- a real bug found live (2026-09-24):
    # GET /ventures/{id}/marketing-content (a fast, plain DB read for the
    # list endpoint) shares the EXACT path string with POST
    # /ventures/{id}/marketing-content (the slow Claude-calling create
    # endpoint). A path-only match excluded the GET from getting a pooled
    # connection too, so it silently fell through to the empty local
    # SQLite file instead of the real shared Postgres. Every slow
    # (Claude-calling) route in this app is a POST, so gating on that is
    # safe, not just a narrow fix for this one collision.
    # The Shoot Log and static pages never touch the cloud database, so they don't hold a connection (a page of thumbnails would tie up the pool) and keep working with no signal.
    # /set/ is public, so it checks its rate limit first and only then takes a connection, for as short a time as it can: a flood of requests mustn't be able to tie up the pool.
    if path.startswith(("/post/shoot-log", "/post/coverage", "/static/", "/set/")):
        return True
    if method != "POST":
        return False
    return (
        path in _SLOW_ROUTE_PATHS
        or bool(_SLOW_VENTURE_ROUTE_RE.match(path))
        or bool(_SLOW_POST_VISION_ROUTE_RE.match(path))
        or bool(_SLOW_POST_EDIT_ROUTE_RE.match(path))
    )


@app.middleware("http")
async def postgres_pool_scope(request: Request, call_next):
    """Checks out a fresh, pool-validated connection for this request's
    own duration and puts it on request.state.postgres_conn -- every
    route already reads exactly that attribute (2026-09-22 migration
    off one shared, long-lived app.state.postgres_conn). Guarantees each
    request gets a connection nothing else can swap out from under it
    mid-flight, which is what silently lost a real write during live
    testing under the old design. A no-op in SQLite mode, before the
    pool exists yet (startup ordering), or for _SLOW_ROUTE_PATHS
    (see that constant's own comment -- those routes manage their own,
    much shorter-lived checkouts instead).

    Real bug found live (2026-09-28), confirmed from this backend's own
    log history: hasattr(app.state, "postgres_pool") followed by a
    SEPARATE app.state.postgres_pool.connection() access is two lookups,
    not one -- a concurrent lifespan shutdown (which does close() + del
    on this exact attribute) can land in between them, so the hasattr
    check passes but the actual access then raises a raw, unhandled
    AttributeError, printing a scary traceback on every restart that hit
    the timing. Captured atomically via getattr(..., None) instead --
    one lookup, so there's no window for the attribute to vanish
    in between."""
    pool = getattr(app.state, "postgres_pool", None)
    if DATA_BACKEND != "postgres" or pool is None or _is_slow_route(request.method, request.url.path):
        return await call_next(request)
    async with pool.connection() as conn:
        request.state.postgres_conn = conn
        return await call_next(request)


@app.middleware("http")
async def static_pages_revalidate(request: Request, call_next):
    """Pages and their scripts under /static always check for a newer copy (2026-11-28). With no cache header at all, Safari kept serving an old on_set.js
    to a crew phone for hours after an update was live, and the Mac's Coverage page went stale the same way. "no-cache" still lets the browser keep its copy:
    it just asks first, and an unchanged file comes back as a tiny 304."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and path.endswith((".html", ".js", ".css")):
        response.headers["Cache-Control"] = "no-cache"
    return response


# Just the apple-touch-icon for now (mobile.html's "Add to Home Screen"
# support) -- unauthenticated like /mobile itself, since it's a static
# icon with no sensitive content.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.get("/health")
async def health(_: None = Depends(verify_token)) -> dict[str, str]:
    return {"status": "ok"}


@app.get("/status")
async def status(request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    # Real observability endpoint (2026-09-09, Infrastructure Independence
    # Stage 2) -- deliberately separate from /health above, not an
    # extension of it: the hang-watchdog calls /health every 30s expecting
    # a fast response within a 2s timeout, and a real DB/integration check
    # here could itself run slow under real load, which would make the
    # watchdog misdiagnose a slow check as a hung process. Every field
    # below traces to a real, already-existing check -- no fabricated
    # status, same discipline connected_apps.py/trading_division.py
    # already apply to their own domains.
    try:
        await get_active_conversation_id(postgres_conn)
        database_reachable = True
    except Exception:
        database_reachable = False

    integrations = await compute_connected_apps_status(postgres_conn)
    digest_schedule = await get_digest_schedule(postgres_conn)
    market_movers_schedule = await get_market_movers_schedule(postgres_conn)
    luno_schedule = await get_luno_schedule(postgres_conn)
    hf_markets_schedule = await get_hf_markets_schedule(postgres_conn)

    # Stage 8 prep: "Is the Mac Local Node online?" -- answered here rather
    # than fabricated. 150s = 2.5x the 60s heartbeat interval
    # (ActivityTracker.swift), tolerating one missed beat without flapping
    # to "offline" on ordinary network jitter.
    #
    # Real bug found live: SQLite's datetime('now') (used to write
    # local_node_last_seen_at) returns UTC, not local time -- comparing it
    # against datetime.now() (local) made "online" false immediately after
    # a fresh heartbeat on any machine not already at UTC+0. Both sides
    # must be UTC: naive-UTC now, compared against the naive-UTC string
    # SQLite actually stored.
    local_node_last_seen = await get_local_node_last_seen_at(postgres_conn)
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    local_node_online = (
        local_node_last_seen is not None
        and (now_utc - datetime.fromisoformat(local_node_last_seen)).total_seconds() < 150
    )
    # Second Local Node capability (2026-09-10): a live check each call,
    # not cached -- it's a local subprocess call (~1s), not a network
    # round trip, and /status isn't on any hot polling path today
    # (confirmed during the audit: no Swift-side caller exists yet).
    # Structured under "capabilities" deliberately, leaving room for
    # Trading Division/HF Markets to land the same way later.
    calendar_available = await check_calendar_available()

    return {
        "backend": "online",
        "drive": drive_status(),
        "database_reachable": database_reachable,
        "credits_exhausted_since": await get_credits_exhausted_since(postgres_conn),
        "integrations": integrations,
        "background_jobs": {
            "daily_digest": digest_schedule,
            "market_movers_snapshot": market_movers_schedule,
            "luno_snapshot": luno_schedule,
            "hf_markets_snapshot": hf_markets_schedule,
        },
        "local_node": {
            "last_seen_at": local_node_last_seen,
            "online": local_node_online,
            "capabilities": {
                "calendar": {"available": calendar_available},
            },
        },
    }


@app.get("/mobile")
async def mobile() -> Response:
    # Deliberately unauthenticated at the route level -- this is a static
    # page shell with no sensitive content of its own (see mobile.html);
    # it prompts for the real auth token client-side, which is what
    # actually gates the WebSocket/REST calls that matter. Reachable only
    # via this Mac's Tailscale IP (see run()/TAILSCALE_IP) or localhost,
    # never the public internet.
    html = (Path(__file__).parent / "mobile.html").read_text()
    return Response(content=html, media_type="text/html")


# In-memory only, single-user, single-Mac -- this backend never has more
# than one in-flight OAuth attempt at a time, so a plain module-level
# variable is enough state for the CSRF check between /start and
# /callback. Not persisted, so a restart mid-flow just means the state
# check fails and Josh re-starts the flow, which is a fine failure mode.
_google_oauth_state: str | None = None


@app.get("/auth/google/start")
async def auth_google_start() -> RedirectResponse:
    # Deliberately unauthenticated at the route level, same reasoning as
    # /mobile above: this backend is only reachable via Tailscale/
    # localhost by design, and this flow's real security boundary is
    # Google's own login screen, not this app's local token.
    global _google_oauth_state
    _google_oauth_state = secrets.token_urlsafe(16)
    return RedirectResponse(google_oauth.get_authorization_url(_google_oauth_state))


@app.get("/auth/google/callback")
async def auth_google_callback(
    request: Request, code: str | None = None, state: str | None = None, error: str | None = None
) -> Response:
    global _google_oauth_state
    if error:
        body = f"<html><body><h3>Google sign-in was cancelled or failed: {error}</h3></body></html>"
    elif not code or not state or state != _google_oauth_state:
        body = "<html><body><h3>This sign-in link is invalid or expired -- start again from P Corp OS.</h3></body></html>"
    else:
        postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
        ok = await google_oauth.exchange_code_for_tokens(code, postgres_conn)
        _google_oauth_state = None
        if ok:
            body = "<html><body><h3>Connected. You can close this tab -- P Corp OS is now connected to Google.</h3></body></html>"
        else:
            body = "<html><body><h3>Something went wrong exchanging the authorization code. Try again.</h3></body></html>"
    return Response(content=body, media_type="text/html")


@app.get("/auth/google/status")
async def auth_google_status(request: Request, _: None = Depends(verify_token)) -> dict[str, bool]:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"connected": await google_oauth.is_connected(postgres_conn)}


@app.post("/auth/register-device")
async def register_device(body: RegisterDeviceRequest, token: str, request: Request) -> dict[str, str]:
    # Stage 7 prep: deliberately gated by today's real AUTH_TOKEN directly,
    # not Depends(verify_token) -- minting a NEW per-device session can't
    # itself require an existing device session (nothing to bootstrap
    # from). Possessing today's one shared secret is what lets you mint a
    # new, distinct per-device credential going forward -- the exact same
    # trust boundary that exists today, just the starting point for
    # something better rather than a new hole.
    if token != AUTH_TOKEN:
        raise HTTPException(status_code=403, detail="invalid or missing token")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    new_token = await create_device_session(body.device_name, postgres_conn)
    return {"token": new_token}


@app.get("/connected-apps")
async def connected_apps_endpoint(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # First real UI surface for connection health on Gmail/Calendar/
    # Supabase -- see app/connected_apps.py's docstring for why each
    # row's "connected"/"last synced" means something different per
    # service. Supersedes GET /auth/google/status for UI purposes (that
    # endpoint has had zero Swift call sites since it shipped 2026-08-27);
    # left in place since nothing else calls it either.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    status = await compute_connected_apps_status(postgres_conn)
    from app.connected_apps import remember_connected_apps_status
    remember_connected_apps_status(status)   # the Situation Room's banner then shows this latest real check, not one up to 15 min old
    return status


@app.get("/memory")
async def memory(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # View of what Frank has saved via the save_memory tool, excluding
    # anything forgotten (app/db.py's deleted_at) — the desktop shell's
    # "Frank" section reads this to make memory visible, rather than it
    # only being inspectable by querying SQLite directly.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await load_memory_records(postgres_conn)


@app.get("/operations/tasks")
async def operations_tasks(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Makes the "Agents" nav section's task list real, rather than only
    # visible to Frank himself via the system-prompt snapshot.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await list_open_tasks(postgres_conn)


@app.get("/agents")
async def agents_endpoint(_: None = Depends(verify_token)) -> list[dict]:
    # Backs the "Agents" section's list of specialist cards -- see
    # agents_registry.py's docstring for why this is a small hand-kept
    # list rather than introspecting main.py's tool-use schemas.
    return await list_agents()


@app.get("/automations/rules")
async def automations_rules(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Backs the "Automations" section's list of configured rules --
    # real, persisted, user-creatable rules (automation_rules_db.py) as
    # of 2026-09-06, not a hardcoded Python list.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await list_automation_rules(postgres_conn)


@app.get("/automations/runs")
async def automations_runs(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Backs the "Automations" section's real firing history -- makes
    # automations visible when they happen, not something silent.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await list_automation_runs(postgres_conn)


class AutomationRuleUpdate(BaseModel):
    enabled: bool


@app.patch("/automations/rules/{rule_id}")
async def automation_rule_update(
    rule_id: str, body: AutomationRuleUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # UI-driven pause/resume -- id-based, not fuzzy, same reasoning as
    # Joshx's own UI-driven PATCH endpoints (the UI already knows the
    # exact row it's showing).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await set_automation_rule_enabled(rule_id, body.enabled, postgres_conn)
    await record_tool_call(
        "update_automation_rule_ui", {"rule_id": rule_id, "enabled": body.enabled}, "ok", postgres_conn
    )
    return {"rule_id": rule_id, "enabled": body.enabled}


@app.delete("/automations/rules/{rule_id}")
async def automation_rule_delete(rule_id: str, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_automation_rule(rule_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No automation rule with id {rule_id}")
    await record_tool_call("delete_automation_rule_ui", {"rule_id": rule_id}, "ok", postgres_conn)
    return {"rule_id": rule_id, "deleted": True}


@app.get("/knowledge")
async def knowledge_list(_: None = Depends(verify_token)) -> list[dict]:
    # Backs the iOS "Knowledge" section's doc list -- desktop reads these
    # same files directly off local disk instead (see app/knowledge.py's
    # docstring for why the phone needs this network path that desktop
    # doesn't).
    return await list_knowledge_docs()


@app.get("/knowledge/{filename}")
async def knowledge_content(filename: str, _: None = Depends(verify_token)) -> dict[str, str]:
    # filename is validated against a fixed allowlist inside read_doc, not
    # trusted as a free-form path -- see app/knowledge.py.
    return {"content": await read_knowledge_doc(filename)}


@app.get("/documents/{filename}")
async def generated_document(filename: str, _: None = Depends(verify_token)) -> Response:
    # Real gap found live (2026-09-09): generate_pdf_document() only ever
    # returned a raw Mac-local absolute path -- meaningless on iOS, which
    # has no filesystem access to this Mac at all. Desktop reads generated
    # PDFs straight off local disk instead (ProjectPaths.repoRoot, same
    # "same-machine shortcut" already used for Knowledge docs above); this
    # route exists for iOS. filename isn't a fixed allowlist like
    # Knowledge's own (these are dynamically generated, one per document),
    # so the boundary check is a direct parent-directory match instead --
    # agent_file_safety.py's resolve_repo_path() doesn't apply here, it
    # explicitly denies everything under backend/data.
    #
    # Cloud-mirror read (2026-09-11, iPhone independence pass): tries
    # Supabase Storage first when cloud-aware -- a document generated by
    # *either* backend needs to be readable from *either* backend, not
    # just whichever one happened to write it to its own local disk.
    # Falls through to local disk on a miss (a document generated before
    # this existed, or a genuine Storage error) rather than failing hard,
    # since the local file might still genuinely be there.
    if DATA_BACKEND == "postgres":
        try:
            content = await download_document(filename)
            if content is not None:
                # A file Frank sent from the Mac to the phone (mac_actions.py) can be any kind -- a photo, a video, a spreadsheet.
                media_type = (mimetypes.guess_type(filename)[0] or "application/octet-stream") if filename.startswith("macinbox-") else "application/pdf"
                return Response(content=content, media_type=media_type)
        except Exception as exc:
            print(f"[documents] Supabase Storage lookup failed for {filename}: {exc}")
    candidate = (DOCS_DIR / filename).resolve()
    if candidate.parent != DOCS_DIR.resolve() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Document not found")
    return Response(content=candidate.read_bytes(), media_type="application/pdf")


@app.get("/trading-division/dashboard")
async def trading_division_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the desktop/iOS "Trading Division" section -- read-only, see
    # app/trading_division.py's own docstring for the full boundary.
    # postgres_conn added 2026-09-18 -- live_account/stock_movers both
    # need it for the cloud fallback path (iOS/Render), same dispatcher
    # pattern every other dashboard route already uses.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await trading_division_dashboard_snapshot(postgres_conn)


@app.post("/trading-division/holding-update")
async def trading_division_holding_update(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the dashboard tab's own "Get live update" action (2026-09-18,
    # "make everything more detailed and interactive") -- a real,
    # on-demand live web_search/web_fetch call, deliberately a plain
    # REST route rather than routed through the websocket chat, since
    # this tab has never needed BackendClient/chat plumbing at all.
    # Same real API-key guard websocket_chat already has -- this is the
    # first REST route (not just the websocket) to ever construct its
    # own AsyncAnthropic client.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    client = AsyncAnthropic(api_key=api_key)
    update = await get_holding_update(client, postgres_conn)
    return {"update": update}


class TradingDivisionStockUpdateRequest(BaseModel):
    symbol: str


@app.post("/trading-division/stock-update")
async def trading_division_stock_update(
    body: TradingDivisionStockUpdateRequest, _: None = Depends(verify_token)
) -> dict:
    # Backs "make stock movers clickable and interactive" (2026-09-18,
    # same-day follow-up) -- same shape as the holding-update route
    # above, generalized to any symbol from the movers list rather than
    # the one hardcoded NDX holding. No postgres_conn needed here --
    # get_stock_update doesn't touch account data at all, deliberately
    # (see its own docstring for why that framing would be wrong for a
    # mover Josh may not even hold).
    if not body.symbol.strip():
        raise HTTPException(status_code=400, detail="symbol is required")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    client = AsyncAnthropic(api_key=api_key)
    update = await get_stock_update(client, body.symbol)
    return {"update": update}


class TradeCreateRequest(BaseModel):
    symbol: str
    direction: str
    entry_price: float
    entry_timestamp: str
    size: float
    setup_tag: str
    timeframe: str
    exit_price: float | None = None
    exit_timestamp: str | None = None
    pnl: float | None = None
    screenshot_path: str | None = None
    notes: str | None = None
    ai_analysis: str | None = None


@app.post("/trade-intelligence/trades")
async def trade_intelligence_trade_create(
    body: TradeCreateRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs Trade Breakdown's log-a-trade form -- direct UI write, same
    # shape as Personal's own add_goal/add_habit routes above. Validated
    # here BEFORE ever reaching the DB (real bug found live, 2026-09-20):
    # a rejected INSERT on the shared Postgres connection leaves it in an
    # aborted-transaction state, breaking every other route sharing that
    # connection until something rolls it back -- same "check before
    # writing" discipline as update_person's own name-uniqueness check.
    # The DB's own CHECK constraints stay in place as a backstop, not the
    # primary guard.
    if body.direction not in ("long", "short"):
        raise HTTPException(status_code=400, detail=f"direction must be 'long' or 'short', got {body.direction!r}")
    if body.setup_tag not in SETUP_TAGS:
        raise HTTPException(status_code=400, detail=f"setup_tag must be one of {SETUP_TAGS}, got {body.setup_tag!r}")
    if body.timeframe not in TIMEFRAMES:
        raise HTTPException(status_code=400, detail=f"timeframe must be one of {TIMEFRAMES}, got {body.timeframe!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    try:
        trade_id = await ti_add_trade(
            body.symbol, body.direction, body.entry_price, body.entry_timestamp, body.size,
            body.setup_tag, body.timeframe, body.exit_price, body.exit_timestamp, body.pnl,
            body.screenshot_path, body.notes, body.ai_analysis, postgres_conn,
        )
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Could not log trade: {error}") from error
    await record_tool_call("add_trade_ui", body.model_dump(), "ok", postgres_conn)
    return {"id": trade_id}


@app.get("/trade-intelligence/trades")
async def trade_intelligence_trades_list(request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"trades": await ti_list_trades(postgres_conn)}


@app.delete("/trade-intelligence/trades/{trade_id}")
async def trade_intelligence_trade_delete(
    trade_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await ti_delete_trade(trade_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No trade with id {trade_id}")
    await record_tool_call("delete_trade_ui", {"trade_id": trade_id}, "ok", postgres_conn)
    return {"deleted": True}


class ImagePayload(BaseModel):
    media_type: str
    filename: str
    data: str  # base64


class ChartAnalysisRequest(BaseModel):
    images: list[ImagePayload] = []
    symbol: str | None = None
    note: str | None = None
    # Real back-and-forth conversations (2026-09-21, "I want to be able to
    # respond") -- history is entirely client-held and opaque: empty on
    # the first call (images/symbol/note seed it), non-empty + `message`
    # set on every follow-up. See trade_intelligence_agent.py's own
    # docstring for the full reasoning.
    history: list[dict[str, Any]] = []
    message: str | None = None


def _require_api_key() -> str:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    return api_key


def _decode_image_payloads(images: list[ImagePayload]) -> list[dict]:
    # Shared by chart-analysis and trade-setup -- reuses the same
    # base64-decode + build_content_block path the websocket chat
    # attachment flow already uses (main.py's websocket_chat), no new
    # image-encoding logic invented. Same per-image MAX_ATTACHMENT_BYTES
    # cap as chat attachments.
    if len(images) > 4:
        raise HTTPException(status_code=400, detail="Attach at most 4 images at once.")
    image_blocks = []
    for image in images:
        try:
            raw_bytes = base64.b64decode(image.data)
        except Exception as error:
            raise HTTPException(status_code=400, detail=f"Could not decode image data: {error}") from error
        if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=400, detail=f"Image exceeds the {MAX_ATTACHMENT_BYTES // (1024*1024)}MB limit.")
        image_block = build_content_block(image.media_type, image.filename, raw_bytes)
        if image_block.get("type") != "image":
            raise HTTPException(status_code=400, detail=f"Unsupported image type: {image.media_type}")
        image_blocks.append(image_block)
    return image_blocks


@app.post("/trade-intelligence/chart-analysis")
async def trade_intelligence_chart_analysis(body: ChartAnalysisRequest, _: None = Depends(verify_token)) -> dict:
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(client, TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT_WITH_SUGGESTION, history)
        reply, suggested_trade = extract_trade_suggestion(reply)
        return {"reply": reply, "history": history, "suggested_trade": suggested_trade}

    if not body.images:
        raise HTTPException(status_code=400, detail="At least one image is required to start a chart analysis.")
    image_blocks = _decode_image_payloads(body.images)
    reply, history = await ti_analyze_chart(client, image_blocks, body.symbol, body.note)
    reply, suggested_trade = extract_trade_suggestion(reply)
    return {"reply": reply, "history": history, "suggested_trade": suggested_trade}


class ChartZonesRequest(BaseModel):
    images: list[ImagePayload] = []
    note: str | None = None
    history: list[dict[str, Any]] = []
    message: str | None = None


@app.post("/trade-intelligence/chart-zones")
async def trade_intelligence_chart_zones(body: ChartZonesRequest, _: None = Depends(verify_token)) -> dict:
    """The simplified Trading tab (2026-11-15): screenshots in, buy and sell areas out (trade_intelligence_agent.
    analyze_chart_zones). Same client-held history as the other Trade Intelligence routes for follow-up questions."""
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(client, CHART_ZONES_SYSTEM_PROMPT, history)
        return {"reply": reply, "history": history}
    if not body.images:
        raise HTTPException(status_code=400, detail="Drop in at least one screenshot first.")
    if len(body.images) > 4:
        raise HTTPException(status_code=400, detail="Up to 4 screenshots at a time.")
    reply, history = await analyze_chart_zones(client, _decode_image_payloads(body.images), body.note)
    return {"reply": reply, "history": history}


class FestxReadRequest(BaseModel):
    images: list[ImagePayload] = []
    note: str | None = None


class FestxSizeRequest(BaseModel):
    current_price: float


class FestxLogRequest(BaseModel):
    status: str
    fill_price: float | None = None
    exit_price: float | None = None
    result_zar: float | None = None


class FestxSettingsRequest(BaseModel):
    balance_zar: float | None = None
    standard_pct: float | None = None
    strong_pct: float | None = None
    daily_loss_trades: int | None = None
    daily_loss_pct: float | None = None
    usdzar_override: float | None = None
    symbols: dict[str, dict[str, Any]] | None = None


def _festx_http(exc: Exception) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(exc, LookupError) else 400, detail=str(exc))


@app.post("/trading/festx/read")
async def trading_festx_read(body: FestxReadRequest, _: None = Depends(verify_token)) -> dict:
    """FestX signals (2026-11-18): 1-4 screenshots read against the FestX course setups (festx_signals.py). Returns a signal or "no trade" with the
    reason, the setup's backtest record and the live record of Josh's own logged trades. About a cent of Claude per read. Never places an order."""
    from app import festx_signals as fx
    if not body.images:
        raise HTTPException(status_code=400, detail="Drop in at least one screenshot first.")
    client = AsyncAnthropic(api_key=_require_api_key())
    try:
        reading, usage = await fx.read_chart(client, _decode_image_payloads(body.images), body.note)
    except fx.FestxError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    async with _relay_db() as conn:
        row = await fx.record_reading(reading, conn, note=body.note)
        await record_tool_call("trading_festx_read_ui", {"signal_id": row["id"], "setup": row["setup"], "status": row["status"]}, "ok", conn)
        return {"signal": row, "summary": await fx.summary(conn), "usage": usage}


@app.post("/trading/festx/signals/{signal_id}/size")
async def trading_festx_size(signal_id: int, body: FestxSizeRequest, _: None = Depends(verify_token)) -> dict:
    """Josh confirmed the live price: lots for his balance and the signal's strength, with the real risk and possible win in rand."""
    from app import festx_signals as fx
    async with _relay_db() as conn:
        try:
            return {"signal": await fx.size_signal(signal_id, body.current_price, conn)}
        except (fx.FestxError, LookupError) as exc:
            raise _festx_http(exc)


@app.post("/trading/festx/signals/{signal_id}/log")
async def trading_festx_log(signal_id: int, body: FestxLogRequest, _: None = Depends(verify_token)) -> dict:
    """Took it / skipped it, then the result. A result updates the balance, so the next size follows the account."""
    from app import festx_signals as fx
    async with _relay_db() as conn:
        try:
            row = await fx.log_outcome(signal_id, body.status, conn, fill_price=body.fill_price, exit_price=body.exit_price, result_zar=body.result_zar)
        except (fx.FestxError, LookupError) as exc:
            raise _festx_http(exc)
        await record_tool_call("trading_festx_log_ui", {"signal_id": signal_id, "status": body.status, "result_zar": row.get("result_zar")}, "ok", conn)
        return {"signal": row, "summary": await fx.summary(conn)}


@app.get("/trading/festx/summary")
async def trading_festx_summary(_: None = Depends(verify_token)) -> dict:
    from app import festx_signals as fx
    async with _relay_db() as conn:
        return await fx.summary(conn)


@app.put("/trading/festx/settings")
async def trading_festx_settings(body: FestxSettingsRequest, _: None = Depends(verify_token)) -> dict:
    from app import festx_signals as fx
    async with _relay_db() as conn:
        try:
            await fx.save_settings(body.model_dump(exclude_none=True), conn)
        except fx.FestxError as exc:
            raise _festx_http(exc)
        return await fx.summary(conn)


class TradeSetupRequest(BaseModel):
    images: list[ImagePayload] = []
    symbol: str | None = None
    question: str | None = None
    history: list[dict[str, Any]] = []
    message: str | None = None


@app.post("/trade-intelligence/setup")
async def trade_intelligence_setup(
    body: TradeSetupRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    # The comprehensive "should I take this trade" flow (2026-09-22) --
    # unlike chart-analysis/signal/position-review, the seed turn pulls
    # REAL account balance (live_account_summary) and Josh's own real
    # logged trade history (compute_breakdown_stats) as grounding, so
    # position-sizing/hold-duration advice is genuinely personalized, not
    # generic. Images are optional here (0-4) -- Josh may ask a pure text
    # question with no chart. Doesn't replace Chart Analysis/Signals/
    # Position Review; those stay as fast, narrow tools.
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(
            client, TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT_WITH_SUGGESTION, history, tools=[WEB_SEARCH_TOOL, WEB_FETCH_TOOL]
        )
        reply, suggested_trade = extract_trade_suggestion(reply)
        return {"reply": reply, "history": history, "suggested_trade": suggested_trade}

    image_blocks = _decode_image_payloads(body.images)
    # Short-lived checkout, released BEFORE the slow Claude call below --
    # see _SLOW_ROUTE_PATHS' own comment for why this route doesn't use
    # the normal whole-request middleware checkout.
    async with _pooled_postgres_conn() as postgres_conn:
        account_context = await live_account_summary(postgres_conn)
        historical_context = await ti_compute_breakdown_stats(postgres_conn)
    reply, history = await analyze_trade_setup(
        client, image_blocks, body.symbol, body.question, account_context, historical_context
    )
    reply, suggested_trade = extract_trade_suggestion(reply)
    return {"reply": reply, "history": history, "suggested_trade": suggested_trade}


class PositionReviewRequest(BaseModel):
    symbol: str
    direction: str
    entry_price: float
    size: float
    current_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    history: list[dict[str, Any]] = []
    message: str | None = None


@app.post("/trade-intelligence/position-review")
async def trade_intelligence_position_review(
    body: PositionReviewRequest, _: None = Depends(verify_token)
) -> dict:
    # Advisory-only, same "second call mechanism" shape as trading-division's
    # own holding-update/stock-update routes -- never a Frank chat tool,
    # never reachable mid-conversation. Reasons only over the numbers
    # given here (trade_intelligence_agent's own hard boundary), never
    # assumes this represents a real open account position.
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(client, TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT, history)
        return {"reply": reply, "history": history}

    if body.direction not in ("long", "short"):
        raise HTTPException(status_code=400, detail=f"direction must be 'long' or 'short', got {body.direction!r}")
    reply, history = await ti_review_position(
        client, body.symbol, body.direction, body.entry_price, body.size, body.current_price,
        body.stop_loss, body.take_profit,
    )
    return {"reply": reply, "history": history}


class TradeSignalRequest(BaseModel):
    symbol: str = "NDX"
    history: list[dict[str, Any]] = []
    message: str | None = None


@app.post("/trade-intelligence/signal")
async def trade_intelligence_signal(body: TradeSignalRequest, _: None = Depends(verify_token)) -> dict:
    # Advisory-only -- see PositionReviewRequest's own comment above for
    # the shared reasoning. Output only: no order is ever placed.
    # WEB_SEARCH_TOOL + WEB_FETCH_TOOL stay available on follow-up turns
    # too, so a later question ("what about after the Fed decision") can
    # trigger a fresh search/real economic-calendar fetch rather than
    # reasoning off stale seed-turn context.
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(
            client, TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT_WITH_SUGGESTION, history, tools=[WEB_SEARCH_TOOL, WEB_FETCH_TOOL]
        )
        reply, suggested_trade = extract_trade_suggestion(reply)
        return {"reply": reply, "history": history, "suggested_trade": suggested_trade}

    if not body.symbol.strip():
        raise HTTPException(status_code=400, detail="symbol is required")
    reply, history = await ti_generate_signal(client, body.symbol)
    reply, suggested_trade = extract_trade_suggestion(reply)
    return {"reply": reply, "history": history, "suggested_trade": suggested_trade}


class TradeBreakdownRequest(BaseModel):
    history: list[dict[str, Any]] = []
    message: str | None = None


@app.post("/trade-intelligence/trades/breakdown")
async def trade_intelligence_breakdown(
    body: TradeBreakdownRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Deterministic stats (compute_breakdown_stats) computed first and
    # verified independently before ever being narrated -- the agent only
    # ever narrates these already-correct numbers, per its own system
    # prompt, never recomputing or eyeballing the raw trade log itself.
    # `stats` is only included on the seed response -- a follow-up
    # doesn't need it resent, the client already has it from the seed.
    client = AsyncAnthropic(api_key=_require_api_key())
    if body.history:
        if not body.message:
            raise HTTPException(status_code=400, detail="message is required for a follow-up turn")
        history = body.history + [{"role": "user", "content": body.message}]
        reply = await run_conversational_turn(client, TRADE_INTELLIGENCE_AGENT_SYSTEM_PROMPT, history)
        return {"reply": reply, "history": history}

    # Short-lived checkout, released BEFORE the Claude call below -- see
    # _SLOW_ROUTE_PATHS' own comment for why this route doesn't use the
    # normal whole-request middleware checkout.
    async with _pooled_postgres_conn() as postgres_conn:
        stats = await ti_compute_breakdown_stats(postgres_conn)
    if stats["closed_trades"] == 0:
        return {"reply": "No closed trades logged yet -- nothing to break down.", "history": [], "stats": stats}
    reply, history = await narrate_trade_breakdown(client, stats)
    return {"reply": reply, "history": history, "stats": stats}


# Backend-side ceiling on a single proposal's risk_pct, matching
# PCorpBridge_MaxRiskPct confirmed with Josh directly (2026-09-22). The
# REAL, load-bearing enforcement is in the bridge EA itself (hard-capped
# in MQL5 against real live account equity, not just an LLM's suggestion)
# -- this is defense in depth at the API boundary, same "validate before
# it reaches persistence" discipline already applied to setup_tag/
# direction/timeframe above, not the primary guard.
PROPOSAL_MAX_RISK_PCT = 2.0
# Widened from 900 to 6 hours (2026-09-22, the same night the automated
# hourly market scan below was added) -- an interactively-created
# proposal (Josh actively testing, approving within seconds) never came
# close to hitting 900s anyway, but a SCAN-generated one sits unreviewed
# until Josh happens to open the app, which could genuinely be hours.
# Safe to widen: the real protection against a stale price was never
# this TTL, it's PCorpBridge_PriceStaleTolerancePoints re-checking the
# LIVE price at the moment of approval/execution regardless of how long
# the proposal sat pending -- this TTL only ever existed to stop a
# long-forgotten proposal from cluttering the list forever, not to
# guard price freshness.
PROPOSAL_PENDING_TTL_SECONDS = 21600


async def _expire_stale_pending_proposals(postgres_conn) -> None:
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    for proposal in await list_proposals(status="pending", postgres_conn=postgres_conn):
        created_at = datetime.fromisoformat(proposal["created_at"])
        if created_at.tzinfo is not None:
            created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        if (now_utc - created_at).total_seconds() > PROPOSAL_PENDING_TTL_SECONDS:
            try:
                await resolve_proposal(proposal["id"], "expired", postgres_conn=postgres_conn)
            except Exception as exc:
                print(f"[trade_proposals] failed to expire #{proposal['id']}: {type(exc).__name__}: {exc}")


class TradeProposalCreateRequest(BaseModel):
    symbol: str
    direction: str
    entry_price: float
    stop_loss: float
    take_profit: float
    risk_pct: float
    reasoning: str
    computed_lots_estimate: float | None = None


@app.post("/trade-intelligence/proposals")
async def trade_proposal_create(
    body: TradeProposalCreateRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Never auto-created by the agent mid-conversation -- Josh explicitly
    # turns a Trade Setup reply he's already read into a proposal via a
    # dedicated action, same "human decides what becomes a proposal"
    # boundary the whole feature exists to enforce.
    if body.direction not in PROPOSAL_DIRECTIONS:
        raise HTTPException(status_code=400, detail=f"direction must be one of {PROPOSAL_DIRECTIONS}, got {body.direction!r}")
    if body.risk_pct <= 0 or body.risk_pct > PROPOSAL_MAX_RISK_PCT:
        raise HTTPException(
            status_code=400,
            detail=f"risk_pct must be between 0 and {PROPOSAL_MAX_RISK_PCT} (Josh's confirmed per-trade cap), got {body.risk_pct}",
        )
    if body.stop_loss == body.entry_price:
        raise HTTPException(status_code=400, detail="stop_loss cannot equal entry_price")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    try:
        proposal_id = await create_proposal(
            body.symbol, body.direction, body.entry_price, body.stop_loss, body.take_profit,
            body.risk_pct, body.reasoning, body.computed_lots_estimate, postgres_conn,
        )
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Could not create proposal: {error}") from error
    await record_tool_call("create_trade_proposal_ui", body.model_dump(), "ok", postgres_conn)
    return {"id": proposal_id}


@app.get("/trade-intelligence/proposals")
async def trade_proposals_list(request: Request, status: str | None = None, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await _expire_stale_pending_proposals(postgres_conn)
    return {"proposals": await list_proposals(status=status, postgres_conn=postgres_conn)}


@app.post("/trade-intelligence/proposals/{proposal_id}/approve")
async def trade_proposal_approve(proposal_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await _expire_stale_pending_proposals(postgres_conn)
    resolved = await resolve_proposal(proposal_id, "approved", postgres_conn=postgres_conn)
    if not resolved:
        raise HTTPException(status_code=404, detail=f"No pending proposal with id {proposal_id}")
    # Immediate, honest feedback rather than a silently-stuck approval
    # (2026-09-22 plan) -- reuses the exact same freshness check /status
    # already applies to local_node_last_seen_at.
    local_node_last_seen = await get_local_node_last_seen_at(postgres_conn)
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    local_node_online = (
        local_node_last_seen is not None
        and (now_utc - datetime.fromisoformat(local_node_last_seen)).total_seconds() < 150
    )
    await record_tool_call("approve_trade_proposal_ui", {"proposal_id": proposal_id}, "ok", postgres_conn)
    return {"approved": True, "local_node_online": local_node_online}


@app.post("/trade-intelligence/proposals/{proposal_id}/reject")
async def trade_proposal_reject(proposal_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    resolved = await resolve_proposal(proposal_id, "rejected", postgres_conn=postgres_conn)
    if not resolved:
        raise HTTPException(status_code=404, detail=f"No pending proposal with id {proposal_id}")
    await record_tool_call("reject_trade_proposal_ui", {"proposal_id": proposal_id}, "ok", postgres_conn)
    return {"rejected": True}


@app.delete("/trade-intelligence/proposals/{proposal_id}")
async def trade_proposal_delete(proposal_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_proposal(proposal_id, postgres_conn=postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No proposal with id {proposal_id}")
    return {"deleted": True}


class VentureCreateRequest(BaseModel):
    name: str
    description: str | None = None
    status: str = "idea"
    type: str | None = None
    revenue_model: str | None = None
    owner_time: str | None = None
    automation_level: str | None = None
    setup_cost: float | None = None
    monthly_revenue: float = 0
    risk_level: str | None = None
    confidence: str | None = None
    notes: str | None = None


@app.get("/ventures/dashboard")
async def ventures_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    snapshot = await ventures_dashboard_snapshot(postgres_conn)
    ventures = await list_ventures(postgres_conn)
    return {**snapshot, "ventures": ventures}


@app.get("/ventures")
async def ventures_list(request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"ventures": await list_ventures(postgres_conn)}


@app.post("/ventures")
async def ventures_create(body: VentureCreateRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    # Validated before it reaches the DB -- same "don't let a bad enum
    # value hit the shared Postgres connection" discipline as every
    # other CHECK-constrained table in this app (real bug found and
    # fixed live tonight for trade_intelligence_db.py's own setup_tag).
    if body.status not in VENTURE_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {VENTURE_STATUSES}, got {body.status!r}")
    for field_name, value in (
        ("owner_time", body.owner_time), ("automation_level", body.automation_level), ("risk_level", body.risk_level),
    ):
        if value is not None and value not in VENTURE_LEVELS:
            raise HTTPException(status_code=400, detail=f"{field_name} must be one of {VENTURE_LEVELS}, got {value!r}")
    if body.confidence is not None and body.confidence not in ("high", "medium", "low"):
        raise HTTPException(status_code=400, detail=f"confidence must be one of high/medium/low, got {body.confidence!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    try:
        venture_id = await create_venture(
            body.name, body.description, body.status, body.type, body.revenue_model, body.owner_time,
            body.automation_level, body.setup_cost, body.monthly_revenue, body.risk_level, body.confidence,
            None, body.notes, postgres_conn,
        )
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"Could not create venture: {error}") from error
    await record_tool_call("create_venture_ui", body.model_dump(), "ok", postgres_conn)
    return {"id": venture_id}


class VentureStatusUpdate(BaseModel):
    status: str


@app.patch("/ventures/{venture_id}/status")
async def ventures_update_status(
    venture_id: int, body: VentureStatusUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    if body.status not in VENTURE_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {VENTURE_STATUSES}, got {body.status!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_venture_status(venture_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
    await record_tool_call("venture_status_update_ui", {"venture_id": venture_id, "status": body.status}, "ok", postgres_conn)
    return {"updated": True}


@app.delete("/ventures/{venture_id}")
async def ventures_delete(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_venture(venture_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
    await record_tool_call("venture_delete_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"deleted": True}


@app.get("/ventures/delta")
async def ventures_delta(request: Request, _: None = Depends(verify_token)) -> dict:
    # Modeled on compute_brief()'s own "WHAT CHANGED" section -- a real
    # "since you last looked" feed, not a fixed window. Ventures gets its
    # own last-viewed timestamp (last_ventures_viewed_at), separate from
    # The Brief's, since opening one screen isn't the same real action as
    # opening the other. Registered BEFORE /ventures/{venture_id} --
    # FastAPI matches routes in definition order, and a dynamic single-
    # segment path would otherwise shadow this static one (real bug
    # found live: "delta" got parsed as an attempted venture_id and
    # 422'd instead of ever reaching this handler).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    last_viewed = await get_ventures_last_viewed_at(postgres_conn)
    recent_calls = await list_recent_calls(limit=100, postgres_conn=postgres_conn)
    venture_calls = [c for c in recent_calls if c["tool_name"].startswith("venture_")]
    changed = venture_calls if last_viewed is None else [c for c in venture_calls if c["created_at"] > last_viewed]
    await mark_ventures_viewed(postgres_conn)
    return {"events": changed}


@app.get("/ventures/opportunities")
async def ventures_opportunities_list(
    request: Request, status: str | None = None, _: None = Depends(verify_token)
) -> dict:
    # Registered BEFORE /ventures/{venture_id} for the same reason as
    # /ventures/delta above -- a real bug found live tonight: this route
    # (and delta) were both being shadowed by the dynamic route, since
    # Starlette matches a plain {venture_id} path parameter against ANY
    # non-empty segment at the routing level (the int type only gets
    # checked afterward, by FastAPI's own parameter validation, which is
    # too late to fall through to a differently-registered route).
    if status is not None and status not in OPPORTUNITY_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {OPPORTUNITY_STATUSES}, got {status!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"opportunities": await list_opportunities(status, postgres_conn)}


@app.post("/ventures/opportunities/scan")
async def ventures_opportunities_scan(_: None = Depends(verify_token)) -> dict:
    """Starts a scan in the BACKGROUND and returns at once -- Claude searches the web and reads pages one after another,
    which takes a minute or two; poll GET /ventures/opportunities/scan/run. (`reply` and `created_ids` are kept in the
    response, empty, so an app build from before this change still decodes it.)"""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    try:
        run = start_scan_run(_venture_scan_work("manual", record_audit=True), source="manual")
    except ScanBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"started": True, "run": run, "reply": "", "created_ids": []}


@app.get("/ventures/opportunities/scan/run")
async def ventures_opportunities_scan_run(_: None = Depends(verify_token)) -> dict:
    """State of the current/last scan (in memory: no database, cheap to poll): running / done / failed, how long it has
    taken, what it found, and how much searching and reading it did."""
    return {"run": scan_run_state()}


@app.post("/ventures/opportunities/{opportunity_id}/promote")
async def ventures_opportunity_promote(
    opportunity_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    opportunity = await get_opportunity(opportunity_id, postgres_conn)
    if opportunity is None:
        raise HTTPException(status_code=404, detail=f"No opportunity with id {opportunity_id}")
    if opportunity["status"] != "new":
        raise HTTPException(status_code=400, detail=f"Opportunity is already {opportunity['status']}, not 'new'")
    venture_id = await create_venture(
        opportunity["name"], opportunity["description"], "idea", None, opportunity["revenue_model"],
        opportunity["owner_time_required"], opportunity["automation_potential"], opportunity["setup_cost"],
        0, None, opportunity["confidence"], None,
        f"Promoted from an opportunity (recommended next step: {opportunity['recommended_next_step']})",
        postgres_conn,
    )
    promoted = await promote_opportunity(opportunity_id, venture_id, postgres_conn)
    if not promoted:
        # Real race: something else resolved this opportunity between
        # our own read above and this write (e.g. promoted/dismissed
        # from another device at nearly the same moment). The venture
        # row we just created is harmless but orphaned -- soft-delete
        # it rather than leave a duplicate around.
        await delete_venture(venture_id, postgres_conn)
        raise HTTPException(status_code=409, detail="Opportunity was already resolved by another request")
    await record_tool_call("venture_opportunity_promote_ui", {"opportunity_id": opportunity_id, "venture_id": venture_id}, "ok", postgres_conn)
    return {"venture_id": venture_id}


@app.post("/ventures/opportunities/{opportunity_id}/dismiss")
async def ventures_opportunity_dismiss(
    opportunity_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    dismissed = await dismiss_opportunity(opportunity_id, postgres_conn)
    if not dismissed:
        raise HTTPException(status_code=404, detail=f"No pending opportunity with id {opportunity_id}")
    await record_tool_call("venture_opportunity_dismiss_ui", {"opportunity_id": opportunity_id}, "ok", postgres_conn)
    return {"dismissed": True}


@app.get("/ventures/{venture_id}")
async def ventures_get(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # Phase 1 never added a single-venture fetch -- the detail view needs
    # one, since the dashboard's own bulk list doesn't refresh per-venture.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    venture = await get_venture(venture_id, postgres_conn)
    if venture is None:
        raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
    return venture


@app.post("/ventures/{venture_id}/validate")
async def ventures_validate(venture_id: int, _: None = Depends(verify_token)) -> dict:
    # Slow route (_is_slow_route's regex) -- a real Claude call with web
    # search, same reasoning as ventures_opportunities_scan above: manage
    # our own short-lived checkout rather than holding the whole-request
    # pooled connection through it.
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply, report = await run_validation(client, venture, josh_context)
    if report is None:
        return {"reply": reply, "report": None}
    async with _pooled_postgres_conn() as postgres_conn:
        report_id = await create_validation_report(
            venture_id, report["evidence"], report["assumptions"], report["unknowns"], report["risks"],
            report["verdict"], report["confidence"], postgres_conn=postgres_conn,
        )
        await recompute_and_store_health(venture_id, postgres_conn)
        await record_tool_call("venture_validate_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"reply": reply, "report": {**report, "id": report_id}}


@app.get("/ventures/{venture_id}/validation-reports")
async def ventures_validation_reports_list(
    venture_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"reports": await list_validation_reports(venture_id, postgres_conn)}


@app.post("/ventures/{venture_id}/build")
async def ventures_build(venture_id: int, _: None = Depends(verify_token)) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply, concept = await build_venture_content(client, venture, josh_context)
    if concept is None:
        return {"reply": reply, "concept": None}
    async with _pooled_postgres_conn() as postgres_conn:
        await update_venture_concept(
            venture_id, concept["concept_summary"], concept["positioning_copy"], postgres_conn=postgres_conn
        )
        # Builder's suggested steps become real checklist rows Josh can
        # edit/reorder/delete afterward -- confirmed with Josh: Builder and
        # the Launch Engine checklist work as one pipeline, not two
        # independent systems.
        for step in concept["sop_steps"]:
            await create_checklist_item(venture_id, step, source="builder", postgres_conn=postgres_conn)
        await recompute_and_store_health(venture_id, postgres_conn)
        await record_tool_call("venture_build_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"reply": reply, "concept": concept}


class ChecklistItemCreateRequest(BaseModel):
    title: str


@app.get("/ventures/{venture_id}/checklist")
async def ventures_checklist_list(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"items": await list_checklist_items(venture_id, postgres_conn)}


@app.post("/ventures/{venture_id}/checklist")
async def ventures_checklist_create(
    venture_id: int, body: ChecklistItemCreateRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    item_id = await create_checklist_item(venture_id, body.title, source="manual", postgres_conn=postgres_conn)
    await record_tool_call("venture_checklist_create_ui", {"venture_id": venture_id, "title": body.title}, "ok", postgres_conn)
    return {"id": item_id}


class ChecklistItemStatusUpdate(BaseModel):
    status: str


@app.patch("/ventures/{venture_id}/checklist/{item_id}")
async def ventures_checklist_update_status(
    venture_id: int, item_id: int, body: ChecklistItemStatusUpdate, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    if body.status not in CHECKLIST_ITEM_STATUSES:
        raise HTTPException(
            status_code=400, detail=f"status must be one of {CHECKLIST_ITEM_STATUSES}, got {body.status!r}"
        )
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_checklist_item_status(item_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No checklist item with id {item_id}")
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call("venture_checklist_status_update_ui", {"item_id": item_id, "status": body.status}, "ok", postgres_conn)
    return {"updated": True}


@app.delete("/ventures/{venture_id}/checklist/{item_id}")
async def ventures_checklist_delete(
    venture_id: int, item_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_checklist_item(item_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No checklist item with id {item_id}")
    await record_tool_call("venture_checklist_delete_ui", {"item_id": item_id}, "ok", postgres_conn)
    return {"deleted": True}


@app.post("/ventures/{venture_id}/launch")
async def ventures_launch(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # The launch gate -- no separate agent-style propose/approve pair is
    # needed here (unlike trade proposals, nothing autonomous is proposing
    # a launch; Josh moves his own venture forward himself). This satisfies
    # the original spec's "no automatic launch" boundary the same way
    # Phase 1 satisfied "no automatic spending": not a permission check
    # guarding an agent capability, but because nothing anywhere gives any
    # agent a path to call this route -- it's only reachable from a real
    # button tap in the venture detail UI.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    venture = await get_venture(venture_id, postgres_conn)
    if venture is None:
        raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
    if venture["status"] != "build":
        raise HTTPException(
            status_code=400, detail=f"Venture must be in 'build' status to launch (currently {venture['status']!r})"
        )
    items = await list_checklist_items(venture_id, postgres_conn)
    pending = [item for item in items if item["status"] == "pending"]
    if pending:
        raise HTTPException(
            status_code=400,
            detail=f"{len(pending)} checklist item(s) still pending -- resolve or skip them before launching",
        )
    await update_venture_status(venture_id, "launch", postgres_conn)
    await log_decision(
        decision=f"Launched venture: {venture['name']}",
        reasoning=f"All {len(items)} checklist item(s) resolved.",
        venture_id=venture_id,
        postgres_conn=postgres_conn,
    )
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call("venture_launch_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"launched": True}


@app.get("/ventures/{venture_id}/decisions")
async def ventures_decisions_list(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"decisions": await list_decisions_for_venture(venture_id, postgres_conn)}


@app.post("/ventures/{venture_id}/financial-analysis")
async def ventures_financial_analysis(venture_id: int, _: None = Depends(verify_token)) -> dict:
    # Slow route -- a real Claude call, same short-lived-checkout reasoning
    # as every other Claude-calling Ventures route.
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        metrics = await compute_customer_metrics(venture_id, postgres_conn)
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply = await narrate_financial_health(client, venture, metrics, josh_context)
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("venture_financial_analysis_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"reply": reply}


class MarketingContentCreateRequest(BaseModel):
    content_type: str


@app.post("/ventures/{venture_id}/marketing-content")
async def ventures_marketing_content_create(
    venture_id: int, body: MarketingContentCreateRequest, _: None = Depends(verify_token)
) -> dict:
    if body.content_type not in MARKETING_CONTENT_TYPES:
        raise HTTPException(
            status_code=400, detail=f"content_type must be one of {MARKETING_CONTENT_TYPES}, got {body.content_type!r}"
        )
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply, content = await generate_marketing_content(client, venture, body.content_type, josh_context)
    if content is None:
        return {"reply": reply, "content": None}
    async with _pooled_postgres_conn() as postgres_conn:
        content_id = await create_marketing_content(
            venture_id, body.content_type, content["content"], postgres_conn=postgres_conn
        )
        await record_tool_call(
            "venture_marketing_content_create_ui", {"venture_id": venture_id, "content_type": body.content_type},
            "ok", postgres_conn,
        )
    return {"reply": reply, "content": {**content, "id": content_id, "content_type": body.content_type}}


@app.get("/ventures/{venture_id}/marketing-content")
async def ventures_marketing_content_list(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"content": await list_marketing_content(venture_id, postgres_conn)}


@app.post("/ventures/{venture_id}/operations-sop")
async def ventures_operations_sop_generate(venture_id: int, _: None = Depends(verify_token)) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply, sop = await generate_operations_sop(client, venture, josh_context)
    if sop is None:
        return {"reply": reply, "sop": None}
    async with _pooled_postgres_conn() as postgres_conn:
        await update_venture_operations_sop(venture_id, sop["sop"], postgres_conn=postgres_conn)
        await record_tool_call("venture_operations_sop_generate_ui", {"venture_id": venture_id}, "ok", postgres_conn)
    return {"reply": reply, "sop": sop["sop"]}


@app.post("/ventures/{venture_id}/automation-scan")
async def ventures_automation_scan(venture_id: int, _: None = Depends(verify_token)) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        venture = await get_venture(venture_id, postgres_conn)
        if venture is None:
            raise HTTPException(status_code=404, detail=f"No venture with id {venture_id}")
        josh_context = await build_ventures_josh_context(postgres_conn)
    client = AsyncAnthropic(api_key=api_key)
    reply, suggestions = await scout_automation_opportunities(client, venture, josh_context)
    created_ids = []
    async with _pooled_postgres_conn() as postgres_conn:
        for suggestion in suggestions:
            new_id = await create_automation_suggestion(
                venture_id, suggestion["title"], suggestion["description"], suggestion["suggested_approach"],
                postgres_conn=postgres_conn,
            )
            created_ids.append(new_id)
        await record_tool_call(
            "venture_automation_scan_ui", {"venture_id": venture_id, "created_ids": created_ids}, "ok", postgres_conn
        )
    return {"reply": reply, "created_ids": created_ids}


@app.get("/ventures/{venture_id}/automation-suggestions")
async def ventures_automation_suggestions_list(
    venture_id: int, request: Request, status: str | None = None, _: None = Depends(verify_token)
) -> dict:
    if status is not None and status not in AUTOMATION_SUGGESTION_STATUSES:
        raise HTTPException(
            status_code=400, detail=f"status must be one of {AUTOMATION_SUGGESTION_STATUSES}, got {status!r}"
        )
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"suggestions": await list_automation_suggestions(venture_id, status, postgres_conn)}


class AutomationSuggestionStatusUpdate(BaseModel):
    status: str


@app.patch("/ventures/{venture_id}/automation-suggestions/{suggestion_id}")
async def ventures_automation_suggestion_update_status(
    venture_id: int, suggestion_id: int, body: AutomationSuggestionStatusUpdate, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    if body.status not in AUTOMATION_SUGGESTION_STATUSES:
        raise HTTPException(
            status_code=400, detail=f"status must be one of {AUTOMATION_SUGGESTION_STATUSES}, got {body.status!r}"
        )
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_automation_suggestion_status(suggestion_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No automation suggestion with id {suggestion_id}")
    await record_tool_call(
        "venture_automation_suggestion_status_update_ui", {"suggestion_id": suggestion_id, "status": body.status},
        "ok", postgres_conn,
    )
    return {"updated": True}


class CustomerCreateRequest(BaseModel):
    name: str
    acquisition_source: str | None = None
    acquisition_cost: float | None = None


@app.post("/ventures/{venture_id}/customers")
async def ventures_customer_create(
    venture_id: int, body: CustomerCreateRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    customer_id = await create_customer(
        venture_id, body.name, body.acquisition_source, body.acquisition_cost, postgres_conn=postgres_conn
    )
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call("venture_customer_create_ui", {"venture_id": venture_id, "name": body.name}, "ok", postgres_conn)
    return {"id": customer_id}


@app.get("/ventures/{venture_id}/customers")
async def ventures_customers_list(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"customers": await list_customers(venture_id, postgres_conn)}


class CustomerStatusUpdate(BaseModel):
    status: str


@app.patch("/ventures/{venture_id}/customers/{customer_id}")
async def ventures_customer_update_status(
    venture_id: int, customer_id: int, body: CustomerStatusUpdate, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    if body.status not in CUSTOMER_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {CUSTOMER_STATUSES}, got {body.status!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_customer_status(customer_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No customer with id {customer_id}")
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call("venture_customer_status_update_ui", {"customer_id": customer_id, "status": body.status}, "ok", postgres_conn)
    return {"updated": True}


@app.delete("/ventures/{venture_id}/customers/{customer_id}")
async def ventures_customer_delete(
    venture_id: int, customer_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_customer(customer_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No customer with id {customer_id}")
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call("venture_customer_delete_ui", {"customer_id": customer_id}, "ok", postgres_conn)
    return {"deleted": True}


class RevenueEventCreateRequest(BaseModel):
    amount: float
    event_type: str
    notes: str | None = None


@app.post("/ventures/{venture_id}/customers/{customer_id}/revenue-events")
async def ventures_revenue_event_create(
    venture_id: int, customer_id: int, body: RevenueEventCreateRequest, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    if body.event_type not in REVENUE_EVENT_TYPES:
        raise HTTPException(
            status_code=400, detail=f"event_type must be one of {REVENUE_EVENT_TYPES}, got {body.event_type!r}"
        )
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    event_id = await create_revenue_event(
        customer_id, body.amount, body.event_type, body.notes, postgres_conn=postgres_conn
    )
    await recompute_and_store_health(venture_id, postgres_conn)
    await record_tool_call(
        "venture_revenue_event_create_ui",
        {"customer_id": customer_id, "amount": body.amount, "event_type": body.event_type}, "ok", postgres_conn,
    )
    return {"id": event_id}


@app.get("/ventures/{venture_id}/customers/{customer_id}/revenue-events")
async def ventures_revenue_events_list(
    venture_id: int, customer_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"events": await list_revenue_events(customer_id, postgres_conn)}


@app.get("/ventures/{venture_id}/customer-metrics")
async def ventures_customer_metrics(venture_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_customer_metrics(venture_id, postgres_conn)


class FulfillmentItemCreateRequest(BaseModel):
    title: str


@app.get("/ventures/{venture_id}/customers/{customer_id}/fulfillment")
async def ventures_fulfillment_list(
    venture_id: int, customer_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"items": await list_fulfillment_items(customer_id, postgres_conn)}


@app.post("/ventures/{venture_id}/customers/{customer_id}/fulfillment")
async def ventures_fulfillment_create(
    venture_id: int, customer_id: int, body: FulfillmentItemCreateRequest, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    item_id = await create_fulfillment_item(customer_id, body.title, postgres_conn=postgres_conn)
    await record_tool_call("venture_fulfillment_create_ui", {"customer_id": customer_id, "title": body.title}, "ok", postgres_conn)
    return {"id": item_id}


class FulfillmentItemStatusUpdate(BaseModel):
    status: str


@app.patch("/ventures/{venture_id}/customers/{customer_id}/fulfillment/{item_id}")
async def ventures_fulfillment_update_status(
    venture_id: int, customer_id: int, item_id: int, body: FulfillmentItemStatusUpdate, request: Request,
    _: None = Depends(verify_token),
) -> dict:
    if body.status not in FULFILLMENT_ITEM_STATUSES:
        raise HTTPException(
            status_code=400, detail=f"status must be one of {FULFILLMENT_ITEM_STATUSES}, got {body.status!r}"
        )
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_fulfillment_item_status(item_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No fulfillment item with id {item_id}")
    await record_tool_call("venture_fulfillment_status_update_ui", {"item_id": item_id, "status": body.status}, "ok", postgres_conn)
    return {"updated": True}


@app.delete("/ventures/{venture_id}/customers/{customer_id}/fulfillment/{item_id}")
async def ventures_fulfillment_delete(
    venture_id: int, customer_id: int, item_id: int, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_fulfillment_item(item_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No fulfillment item with id {item_id}")
    await record_tool_call("venture_fulfillment_delete_ui", {"item_id": item_id}, "ok", postgres_conn)
    return {"deleted": True}


# ------------------------------------------------------------ POST (video post-production prep)
# Static-path routes registered before /post/jobs/{job_id} -- the same
# route-ordering discipline Ventures needed after a real bug (a plain
# {param} path segment matches ANY non-empty string at the routing
# level, silently shadowing a static route defined after it).

@app.get("/post/profiles")
async def post_profiles_catalog(_: None = Depends(verify_token)) -> dict:
    return {"profiles": {name: {"label": p["label"], "folders": p["folders"]} for name, p in POST_PROFILES.items()}}


@app.get("/post/jobs/sources")
async def post_jobs_sources(_: None = Depends(verify_token)) -> dict:
    return {"volumes": await list_source_volumes()}


@app.get("/post/jobs")
async def post_jobs_list(request: Request, status: str | None = None, _: None = Depends(verify_token)) -> dict:
    from app.post_db import _estimate_remaining_seconds
    from app.post_pipeline import ANALYSIS_PROGRESS, describe_pipeline
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    jobs = await list_post_jobs(status, postgres_conn)
    for job in jobs:   # the one-sentence "where is this shoot" (the per-job poll adds the live verify count)
        job["estimated_remaining_seconds"] = _estimate_remaining_seconds(job)
        job["pipeline"] = describe_pipeline(job, analysis=ANALYSIS_PROGRESS.get(job["id"]))
    return {"jobs": jobs}


class PostJobCreateRequest(BaseModel):
    profile: str
    shoot_name: str
    source_path: str
    destination_volume_path: str
    client_name: str | None = None
    source_volume_name: str | None = None
    source_volume_uuid: str | None = None
    joshx_project_id: int | None = None
    alpha_mode_project_id: int | None = None
    # Phase 3: the spec's own NEW SHOOT flow always asked for these three --
    # Phase 1 never captured them. Added now since Phase 3 (Premiere sequence
    # preset selection, source/delivery mismatch warning) is what needs them.
    deliverable_format: str | None = None
    resolution: str | None = None
    frame_rate: str | None = None
    allow_same_drive: bool = False   # a folder already on the destination drive, copied there anyway
    # Copy only files recorded on these days (YYYY-MM-DD, from POST /post/sources/preview). None or empty = everything (2026-11-12).
    recorded_on: list[str] | None = None


class PostJobAddCardRequest(BaseModel):
    source_path: str
    source_volume_name: str | None = None
    source_volume_uuid: str | None = None


@app.post("/post/jobs")
async def post_jobs_create(body: PostJobCreateRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    if body.profile not in POST_PROFILES:
        raise HTTPException(status_code=400, detail=f"profile must be one of {tuple(POST_PROFILES)}, got {body.profile!r}")
    if body.profile == "alpha_mode" and not body.client_name:
        raise HTTPException(status_code=400, detail="alpha_mode profile requires client_name")
    if body.deliverable_format is not None and body.deliverable_format not in DELIVERABLE_FORMATS:
        raise HTTPException(status_code=400, detail=f"deliverable_format must be one of {DELIVERABLE_FORMATS}, got {body.deliverable_format!r}")
    if body.resolution is not None and body.resolution not in RESOLUTIONS:
        raise HTTPException(status_code=400, detail=f"resolution must be one of {RESOLUTIONS}, got {body.resolution!r}")
    if body.frame_rate is not None and body.frame_rate not in FRAME_RATES:
        raise HTTPException(status_code=400, detail=f"frame_rate must be one of {FRAME_RATES}, got {body.frame_rate!r}")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    # A fast INSERT only -- status starts 'created'. The scan (folder
    # creation + source enumeration) happens in the background loop's own
    # 'scanning' phase, never inline in this handler, so a slow card
    # enumeration never blocks the request and a job interrupted mid-scan
    # simply sits there for the loop's own restart to pick back up.
    destination_root = str(compute_destination_root(body.profile, body.destination_volume_path, body.client_name, body.shoot_name))
    if Path(destination_root).is_relative_to(Path(body.source_path)):
        raise HTTPException(status_code=400, detail="That would copy the drive into itself. Choose a different destination drive.")
    if not body.allow_same_drive and post_sources.same_drive(body.source_path, body.destination_volume_path):
        raise HTTPException(status_code=400, detail="The source and destination are the same drive, so the footage would be on it twice. Choose a different destination drive.")
    chosen = None
    if body.recorded_on:
        # Only the days he ticked: the job's file list is written now, so the copier (which never rescans a job that already has
        # files) copies exactly these, and the job shows their count and size before he presses Start.
        if any(not re.fullmatch(r"\d{4}-\d{2}-\d{2}|unknown", d) for d in body.recorded_on):
            raise HTTPException(status_code=400, detail="recorded_on must be days like 2026-11-09.")
        from app import post_ingest
        drive_problem = post_ingest.destination_drive_problem(destination_root)
        if drive_problem:
            raise HTTPException(status_code=400, detail=drive_problem)
        try:
            everything = await asyncio.wait_for(asyncio.to_thread(post_sources.scan_by_day, body.source_path), timeout=60)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="The source drive took too long to read. Unplug it, plug it back in and try again.")
        chosen = post_sources.only_days(everything, body.recorded_on)
        if not chosen:
            raise HTTPException(status_code=400, detail="Nothing on that drive was recorded on the days you chose.")
    job_id = await create_post_job(
        body.profile, body.shoot_name, body.source_path, destination_root,
        client_name=body.client_name, source_volume_name=body.source_volume_name,
        source_volume_uuid=body.source_volume_uuid, joshx_project_id=body.joshx_project_id,
        alpha_mode_project_id=body.alpha_mode_project_id,
        deliverable_format=body.deliverable_format, resolution=body.resolution, frame_rate=body.frame_rate,
        postgres_conn=postgres_conn,
    )
    if chosen is not None:
        from app.post_db import create_post_job_files_batch, record_post_job_scan_result
        from app.post_profiles import build_project_structure
        await asyncio.to_thread(build_project_structure, body.profile, Path(destination_root))
        staging_root = Path(destination_root) / "_INGESTED"
        await create_post_job_files_batch(job_id, [(rel, str(staging_root / rel), size) for rel, _abs, size, _day in chosen], postgres_conn=postgres_conn)
        await record_post_job_scan_result(job_id, len(chosen), sum(size for _r, _a, size, _d in chosen), postgres_conn=postgres_conn)
    await record_tool_call("post_job_create_ui", {"job_id": job_id, "shoot_name": body.shoot_name, "recorded_on": body.recorded_on, "files": len(chosen) if chosen is not None else None}, "ok", postgres_conn)
    return {"id": job_id}


class PostSourcePreviewRequest(BaseModel):
    source_path: str


@app.post("/post/sources/preview")
async def post_source_preview(body: PostSourcePreviewRequest, _: None = Depends(verify_token)) -> dict:
    """What's on a card or folder, by the day it was recorded, before anything is copied (2026-11-12). Reads names, sizes and dates only."""
    if not Path(body.source_path).is_dir():
        raise HTTPException(status_code=404, detail="That drive or folder isn't there. Is it plugged in?")
    try:
        files = await asyncio.wait_for(asyncio.to_thread(post_sources.scan_by_day, body.source_path), timeout=60)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="The drive took too long to read. Unplug it, plug it back in and try again.")
    return {"days": post_sources.summarize_days(files), "files": len(files), "bytes": sum(f[2] for f in files)}


@app.get("/post/jobs/{job_id}")
async def post_job_get(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job_progress(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    return job


@app.get("/post/jobs/{job_id}/files")
async def post_job_files_list(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    from app.post_media import shown_path
    return {"files": [{**f, "relative_path": shown_path(f)} for f in await list_post_job_files(job_id, postgres_conn)]}


@app.post("/post/jobs/{job_id}/start")
async def post_job_start(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """The one manual gate in Phase 1's whole pipeline: a freshly created
    job sits inert (never picked up by the background loop) until this
    is called, matching the spec's own NEW SHOOT -> review -> PREPARE
    SHOOT flow. From here on (scan -> copy -> verify) runs as one
    continuous background sequence with no further clicks needed --
    this same route also doubles as the retry action for a job that
    previously failed or was cancelled."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    started = await update_post_job_status(
        job_id, "scanning", from_statuses=("created", "ingest_failed", "cancelled"), postgres_conn=postgres_conn,
    )
    if not started:
        raise HTTPException(
            status_code=400,
            detail=f"Job must be 'created', 'ingest_failed', or 'cancelled' to start (currently {job['status']!r})",
        )
    await record_tool_call("post_job_start_ui", {"job_id": job_id}, "ok", postgres_conn)
    return {"started": True}


@app.post("/post/jobs/{job_id}/add-card")
async def post_job_add_card(job_id: int, body: PostJobAddCardRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Adds another card to a copied shoot, straight from the card: it's checked file by file like the first, into its own folder, and what's already in the shoot is skipped. Before Prepare POST
    Project, which only imports what's there when it runs. Everything that can be refused is refused before anything changes."""
    from app import post_ingest
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    if job.get("premiere_project_path"):
        raise HTTPException(status_code=409, detail="This shoot already has its Premiere project, and cards have to go in before Prepare POST Project. Make a new job for this card.")
    if job["status"] != "ingested":
        raise HTTPException(status_code=409, detail="Wait for this shoot to finish copying and analysing, then add the next card.")
    if not os.path.isdir(body.source_path):
        raise HTTPException(status_code=400, detail="That card isn't connected.")
    if post_sources.same_drive(body.source_path, job["destination_root"]):
        raise HTTPException(status_code=400, detail="That's the drive this shoot is being copied to, so its footage would be on it twice. Choose the card.")
    problem = post_ingest.destination_drive_problem(job["destination_root"])
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    files = await list_post_job_files(job_id, postgres_conn)
    try:
        plan = await asyncio.to_thread(post_ingest.plan_added_card, job, files, body.source_path)
    except post_ingest.CardProblem as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    added = await post_db.add_post_job_card(job_id, body.source_path, body.source_volume_name, body.source_volume_uuid, plan["rows"], postgres_conn=postgres_conn)
    if not added:
        raise HTTPException(status_code=409, detail="This shoot just changed, so nothing was added. Try again.")
    await record_tool_call("post_job_add_card_ui", {"job_id": job_id, "folder": plan["folder"], "files": len(plan["rows"]), "already": plan["already"]}, "ok", postgres_conn)
    return {"added": len(plan["rows"]), "already": plan["already"], "folder": plan["folder"]}


@app.post("/post/jobs/{job_id}/skip-unfinished")
async def post_job_skip_unfinished(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Carries a stopped shoot on without the files that didn't copy. Their originals stay on the card."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    if not await post_db.skip_unfinished_post_job_files(job_id, postgres_conn=postgres_conn):
        raise HTTPException(status_code=409, detail="Only a stopped shoot with at least one file safely copied can carry on without the rest.")
    await record_tool_call("post_job_skip_unfinished_ui", {"job_id": job_id}, "ok", postgres_conn)
    return {"ok": True}


@app.post("/post/jobs/{job_id}/cancel")
async def post_job_cancel(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    cancelled = await update_post_job_status(
        job_id, "cancelled", from_statuses=("ready", "scanning", "ingesting", "verifying"), postgres_conn=postgres_conn
    )
    if not cancelled:
        raise HTTPException(status_code=400, detail="Job is not in a cancellable state")
    await record_tool_call("post_job_cancel_ui", {"job_id": job_id}, "ok", postgres_conn)
    return {"cancelled": True}


@app.delete("/post/jobs/{job_id}")
async def post_job_delete(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_post_job(job_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    await record_tool_call("post_job_delete_ui", {"job_id": job_id}, "ok", postgres_conn)
    return {"deleted": True}


@app.post("/post/jobs/{job_id}/analyze-media")
async def post_job_analyze_media(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 2's own manual gate (confirmed with Josh: a separate
    deliberate step, not an automatic continuation of ingestion) -- a
    fast guarded status flip only. The actual ffprobe work happens in
    the background loop's own 'analyzing_media' phase, never inline
    here, same 'route never blocks on the real work' discipline as
    every other Phase 1 route. Also doubles as the re-analyze action."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    started, message = await trigger_media_analysis(job_id, postgres_conn)
    if not started:
        status_code = 404 if message.startswith("No POST job") else 400
        raise HTTPException(status_code=status_code, detail=message)
    await record_tool_call("post_job_analyze_media_ui", {"job_id": job_id}, "ok", postgres_conn)
    return {"started": True}


@app.get("/post/jobs/{job_id}/media-report")
async def post_job_media_report(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    if not job.get("media_analyzed_at"):
        raise HTTPException(status_code=404, detail="Media analysis hasn't run for this job yet.")
    return await compute_media_report(job_id, postgres_conn)


@app.get("/post/jobs/{job_id}/proxy-recommendations")
async def post_job_proxy_recommendations(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    if not job.get("media_analyzed_at"):
        raise HTTPException(status_code=404, detail="Media analysis hasn't run for this job yet.")
    return {"recommendations": await compute_proxy_recommendations(job_id, postgres_conn)}


@app.post("/post/jobs/{job_id}/generate-proxies")
async def post_job_generate_proxies(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 4's own manual gate, same discipline as /analyze-media -- a
    fast guarded status flip plus creating the 'queued' proxy rows for
    every currently-recommended file (no per-file picker in v1, matching
    this app's own YAGNI bias). The actual ffmpeg transcodes happen in
    the background loop's own 'generating_proxies' phase, never inline
    here."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    started, message, file_count = await trigger_proxy_generation(job_id, postgres_conn)
    if not started:
        status_code = 404 if message.startswith("No POST job") else 400
        raise HTTPException(status_code=status_code, detail=message)
    await record_tool_call("post_job_generate_proxies_ui", {"job_id": job_id, "file_count": file_count}, "ok", postgres_conn)
    return {"started": True, "file_count": file_count}


@app.get("/post/jobs/{job_id}/proxies")
async def post_job_proxies_list(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return {"proxies": await list_post_job_file_proxies(job_id, postgres_conn)}


@app.post("/post/jobs/{job_id}/detect-highlights")
async def post_job_detect_highlights(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 9's own manual gate, same discipline as /generate-proxies --
    a fast guarded status flip plus creating the 'queued' highlight rows
    for every real video file in the job. The actual ffmpeg motion/audio
    analysis happens in the background loop's own 'analyzing_color'
    phase (reused as the transient marker -- see POST_JOB_STATUSES's
    own comment), never inline here."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    started, message, file_count = await trigger_highlight_detection(job_id, postgres_conn)
    if not started:
        status_code = 404 if message.startswith("No POST job") else 400
        raise HTTPException(status_code=status_code, detail=message)
    await record_tool_call("post_job_detect_highlights_ui", {"job_id": job_id, "file_count": file_count}, "ok", postgres_conn)
    return {"started": True, "file_count": file_count}


@app.get("/post/jobs/{job_id}/premiere-prep")
async def post_job_premiere_prep(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 3 -- everything the UXP plugin needs to build a real Premiere
    project: called BY THE PLUGIN, not by desktop/iOS, but it's the exact
    same REST/token pattern -- the plugin is simply a third kind of client.
    Requires media analysis to have already run so bins can be organized
    by real metadata (camera/media type), not guesses."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    # Phase 6 -- also allowed once a project already exists, since
    # Transcribe Dialogue is a separate, later action against a project
    # "Prepare POST Project" already created (job status has already
    # moved on from 'ingested' by then) -- same per-file data (file_id,
    # audio_codec) is still needed at that point.
    if job["status"] not in ("ingested", "premiere_project_created"):
        raise HTTPException(status_code=400, detail=f"Job must be 'ingested' or have an existing Premiere project to prep for Premiere (currently {job['status']!r})")
    if not job.get("media_analyzed_at"):
        raise HTTPException(status_code=400, detail="Media analysis hasn't run for this job yet -- run Analyze Media first.")
    files = await list_post_job_files(job_id, postgres_conn)
    metadata_by_file_id = {m["file_id"]: m for m in await list_post_job_file_metadata(job_id, postgres_conn)}
    # Phase 4: complete proxies only -- a queued/processing/failed row
    # has no real proxy_path yet, so the plugin must not be told to
    # attach one that doesn't exist.
    proxy_path_by_file_id = {
        p["file_id"]: p["proxy_path"] for p in await list_post_job_file_proxies(job_id, postgres_conn)
        if p["status"] == "complete" and p["proxy_path"]
    }
    return {
        "job_id": job_id,
        "profile": job["profile"],
        "shoot_name": job["shoot_name"],
        "destination_root": job["destination_root"],
        "deliverable_format": job["deliverable_format"],
        "resolution": job["resolution"],
        "frame_rate": job["frame_rate"],
        "files": [
            {
                "file_id": f["id"],
                "relative_path": f["relative_path"],
                "destination_path": f["destination_path"],
                "media_type": (metadata_by_file_id.get(f["id"]) or {}).get("media_type"),
                "camera_make": (metadata_by_file_id.get(f["id"]) or {}).get("camera_make"),
                "camera_model": (metadata_by_file_id.get(f["id"]) or {}).get("camera_model"),
                "width": (metadata_by_file_id.get(f["id"]) or {}).get("width"),
                "height": (metadata_by_file_id.get(f["id"]) or {}).get("height"),
                "audio_codec": (metadata_by_file_id.get(f["id"]) or {}).get("audio_codec"),
                "creation_time": (metadata_by_file_id.get(f["id"]) or {}).get("creation_time"),
                "duration_seconds": (metadata_by_file_id.get(f["id"]) or {}).get("duration_seconds"),
                "proxy_path": proxy_path_by_file_id.get(f["id"]),
                "probe_error": (metadata_by_file_id.get(f["id"]) or {}).get("probe_error"),
                "color_profile_guess": (metadata_by_file_id.get(f["id"]) or {}).get("color_profile_guess"),
                "exposure_flag": (metadata_by_file_id.get(f["id"]) or {}).get("exposure_flag"),
                "color_cast_flag": (metadata_by_file_id.get(f["id"]) or {}).get("color_cast_flag"),
                "avg_luma": (metadata_by_file_id.get(f["id"]) or {}).get("avg_luma"),
                "exposure_nudge_stops": compute_exposure_nudge_stops((metadata_by_file_id.get(f["id"]) or {}).get("avg_luma")),
            }
            for f in files
            # Only real, readable media goes to Premiere. Camera sidecars
            # (e.g. Sony's per-clip .XML) and unreadable files have no media
            # type from ffprobe, so they used to land in an "Other" bin and
            # the plugin tried to import all of them into the project --
            # 112 XML files for the JD Sports shoot, found 2026-10-06 before
            # the first real run. They stay copied to the destination and
            # listed in the media report; they just aren't imported.
            if f["status"] == "verified" and (metadata_by_file_id.get(f["id"]) or {}).get("media_type")
        ],
    }


class PremiereProjectCreatedRequest(BaseModel):
    project_path: str


@app.post("/post/jobs/{job_id}/premiere-project-created")
async def post_job_premiere_project_created(
    job_id: int, body: PremiereProjectCreatedRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_post_job_premiere_project(job_id, body.project_path, postgres_conn)
    if not updated:
        job = await get_post_job(job_id, postgres_conn)
        if job is None:
            raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
        raise HTTPException(status_code=400, detail=f"Job must be 'ingested' to report Premiere completion (currently {job['status']!r})")
    await record_tool_call("post_job_premiere_project_created_ui", {"job_id": job_id, "project_path": body.project_path}, "ok", postgres_conn)
    return {"updated": True}


class RoughCutAssembledRequest(BaseModel):
    sequence_name: str
    clip_count: int
    candidate_count: int


@app.post("/post/jobs/{job_id}/rough-cut-assembled")
async def post_job_rough_cut_assembled(
    job_id: int, body: RoughCutAssembledRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    """Phase 9 -- the plugin's own success callback for "Assemble Rough
    Cut". No status-transition guard (see update_post_job_rough_cut_assembled's
    own docstring) -- this is a re-runnable action on an already-created
    Premiere project, not a pipeline stage. Never Frank-reachable -- no
    tool exists for this, matching every other plugin-only action's own
    zero chat-tool surface."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    updated = await update_post_job_rough_cut_assembled(job_id, body.sequence_name, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    await record_tool_call(
        "post_job_rough_cut_assembled_ui",
        {"job_id": job_id, "sequence_name": body.sequence_name, "clip_count": body.clip_count, "candidate_count": body.candidate_count},
        "ok",
        postgres_conn,
    )
    return {"updated": True}


class EditPlanRequest(BaseModel):
    style: list[str]  # saved reference slugs the style is taken from (post_reference.py); several are pooled
    music_path: str | None = None  # default: the newest track in the job's music folder
    music_in_seconds: float | None = None  # default: the stretch of the song with the most strong hits
    target_seconds: float | None = None  # default: the style's own length
    bookend_file_id: int | None = None  # an establishing clip that opens the edit and returns as the closing card
    order_names: list[str] | None = None  # clip order (basenames), e.g. read off the Premiere timeline
    seed: int = 7
    script: str | None = None  # narration script for a narrated b-roll story: one phrase per shot, plus a captions (.srt) file
    camera_file_ids: list[int] | None = None  # talking head: the clips that filmed the same interview (two or more); the first is the reference camera
    audio_file_id: int | None = None  # talking head: which camera's own audio is the dialogue (default: the first)
    brand_graphics: bool = True  # corporate story: opening/closing brand cards, logo bug and caption images from the job's logo (when it has one)
    burn_captions: bool = True  # ... and burn the narration captions in as images (off: only the .srt)
    card_tagline: str | None = None  # the opening card's tagline
    card_contact: list[str] | None = None  # the closing card's contact lines (up to four)
    pace: float | None = None  # corporate story / highlight: 1.0 = the style's own pace, higher = calmer; between 0.8 and 2.0. Default: the style's own (1.0 for "Your usual pace"), else 1.3
    slow_zooms: bool = True  # corporate story / highlight: slow push-in / pull-out on shots whose footage is static
    fill_frame: bool | None = None  # corporate highlight: scale every clip in Premiere to fill the frame, centred (default on); off leaves clips at their own size
    quick: bool = False  # corporate: plan NOW from the clips already read (cached), without reading the rest -- for a first plan on a big shoot that would take 15+ minutes
    logo_bug: bool | None = None  # the corner logo plate over the b-roll: default on for a narrated story, off for a corporate highlight (which asks only for the opening and closing cards)


@app.get("/post/styles")
async def post_styles(include_reference_only: bool = False, _: None = Depends(verify_token)) -> dict:
    """Saved reference edits a job can take its style from. By default only the ones the planner can build from (music-driven
    edits); include_reference_only=true also lists the talking-head and narrated-b-roll references, which are saved for study."""
    from app.post_style import available_styles
    return {"styles": available_styles(buildable_only=not include_reference_only)}


@app.get("/post/edit-types")
async def post_edit_types_route(_: None = Depends(verify_token)) -> dict:
    """The kinds of edit, what the planner can build, and a plain-English recipe for every saved reference (read from its own measurements)."""
    from app import post_reference as pr
    from app.post_edit_types import EDIT_TYPES, recipe_lines, type_info
    refs = []
    for path in sorted(pr.REFERENCE_DIR.glob("*.json")):
        rec = pr.load_reference(path.stem)
        kind = (rec["tags"].get("edit_type") or "music_montage")
        refs.append({"slug": rec["slug"], "title": " -- ".join(x for x in (rec["tags"].get("client"), rec["tags"].get("event")) if x) or rec["slug"], "edit_type": kind,
                     "buildable": type_info(kind)["buildable"], "inferred": bool(rec["tags"].get("inferred")), "recipe": [] if (rec.get("composite_of") or rec.get("learned_pace")) else recipe_lines(rec)})
    return {"types": EDIT_TYPES, "references": refs}


@app.post("/post/jobs/{job_id}/edit-plan")
async def post_job_edit_plan(job_id: int, body: EditPlanRequest, _: None = Depends(verify_token)) -> dict:
    """Plans an edit for a job: for a music-driven style, cuts on the music's hits in the style's rhythm; for a narrated b-roll
    story, shoot-order b-roll at the style's pace (one shot per narration phrase when `script` is given); for a talking head, the
    cameras in `camera_file_ids` lined up by sound and switched at quiet gaps. One clip/moment (or angle) per slot. Writes the plan (and the music cut) next to the project; the Premiere plugin builds the sequence from
    it. A slow route (song analysis) -- manages its own short-lived connection."""
    from app.post_edit_plan import EditPlanError, plan_for_job
    async with _pooled_postgres_conn() as postgres_conn:
        try:
            plan = await plan_for_job(
                job_id, style=body.style, music_path=body.music_path, music_in_seconds=body.music_in_seconds,
                target_seconds=body.target_seconds, bookend_file_id=body.bookend_file_id, order_names=body.order_names,
                seed=body.seed, script=body.script, camera_file_ids=body.camera_file_ids, audio_file_id=body.audio_file_id,
                brand_graphics=body.brand_graphics, burn_captions=body.burn_captions, card_tagline=body.card_tagline, card_contact=body.card_contact, pace=body.pace, slow_zooms=body.slow_zooms, logo_bug=body.logo_bug, fill_frame=body.fill_frame, quick=body.quick, postgres_conn=postgres_conn,
            )
        except EditPlanError as exc:
            raise HTTPException(status_code=404 if str(exc).startswith("No POST job") else 400, detail=str(exc))
        await record_tool_call("post_job_edit_plan_ui", {"job_id": job_id, "style": body.style, "shots": plan["checks"]["shot_count"]}, "ok", postgres_conn)
    return plan


class EditAccentsRequest(BaseModel):
    enabled: bool = True  # false removes the accents from the saved plan
    style: list[str] | None = None  # default: the plan's own style
    logo_path: str | None = None  # default: the newest image in the job's graphics folder
    sfx: bool = False  # sound effects from the SFX library (stand-ins; swap them in Premiere)
    seed: int = 11


@app.post("/post/jobs/{job_id}/edit-accents")
async def post_job_edit_accents(job_id: int, body: EditAccentsRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Adds accents (flashes, zoom hits, per-shot zoom blur, black & white closing shots, logo, optional sound
    effects) to the job's SAVED plan from its style's measured rules -- shots and review decisions are untouched.
    The Premiere plugin places them when it assembles the edit."""
    from app.post_edit_plan import EditPlanError, add_accents_to_saved_plan
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    async with _EDIT_REVIEW_LOCK:
        try:
            result = await add_accents_to_saved_plan(job, style=body.style, logo_path=body.logo_path, sfx=body.sfx, enabled=body.enabled, seed=body.seed)
        except EditPlanError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    await record_tool_call("post_job_edit_accents_ui", {"job_id": job_id, "enabled": body.enabled, "sfx": body.sfx}, "ok", postgres_conn)
    return result


@app.get("/post/jobs/{job_id}/edit-plan")
async def post_job_edit_plan_latest(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """The most recent saved plan for this job (what the plugin builds from)."""
    from app.post_edit_plan import load_saved_plan
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    plan = await on_drive(load_saved_plan, job)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Job #{job_id} has no edit plan yet -- plan one first.")
    return plan


class AutosaveWatchRequest(BaseModel):
    enabled: bool | None = None     # switch the watch on or off
    add_project: str | None = None     # also watch this .prproj, though it is not a POST shoot (its edits are logged as-is, with no plan)
    remove_project: str | None = None  # stop watching a project added that way
    scan_now: bool = False          # run one pass now with a bigger budget (reads the backlog of old auto-saves faster)
    job_id: int | None = None       # with scan_now: only this shoot


@app.get("/post/autosave-watch")
async def post_autosave_watch_status(request: Request, _: None = Depends(verify_token)) -> dict:
    """Whether the auto-save watch is on, when it last looked, and per shoot which sequences it has seen (how many states, how many shots now, whether the finished edit was logged)."""
    from app.post_autosave import Store, status
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return status(Store(), await list_post_jobs(None, postgres_conn))


@app.post("/post/autosave-watch")
async def post_autosave_watch_set(body: AutosaveWatchRequest, _: None = Depends(verify_token)) -> dict:
    """Turns the watch on or off (`enabled`), and/or runs one pass now (`scan_now`, optionally for one shoot)."""
    from app.post_autosave import Store, scan_and_settle, status
    store = Store()
    if body.enabled is not None:
        store.set_enabled(body.enabled)
    if body.add_project:
        if not body.add_project.lower().endswith(".prproj") or not await on_drive(Path(body.add_project).is_file):
            raise HTTPException(status_code=400, detail="That isn't a saved Premiere project (.prproj) I can find.")
        store.add_project(body.add_project)
    if body.remove_project:
        store.remove_project(body.remove_project)
    ran = []
    if body.scan_now:
        async with _pooled_postgres_conn() as postgres_conn:
            jobs = await list_post_jobs(None, postgres_conn)
        for job in jobs:
            if job.get("premiere_project_path") and (body.job_id is None or job["id"] == body.job_id):
                ran.append({"job_id": job["id"], **await on_drive(scan_and_settle, store, job, 40, timeout=300.0)})
    return {**status(store, []), "scan": ran}


class PlanFileRequest(BaseModel):
    file: str            # one of the file names GET /post/jobs/{id}/edit-plans listed
    label: str | None = None   # rename only: the name to give it (empty removes the name)


@app.get("/post/jobs/{job_id}/edit-plans")
async def post_job_edit_plans(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """The job's saved plans in plain words (current one first, then newest first): what each is (fresh or reviewed, with accents), its length, shots and style.
    Backed by the edit_plan_*.json files the planner already keeps; see app/post_plan_history.py."""
    from app.post_edit_plan import edit_dir
    from app.post_plan_history import list_plans
    from app.post_style import friendly_style
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    return {"plans": await on_drive(list_plans, edit_dir(job), lambda slug: friendly_style(slug)[0])}


@app.post("/post/jobs/{job_id}/edit-plans/restore")
async def post_job_edit_plans_restore(job_id: int, body: PlanFileRequest, _: None = Depends(verify_token)) -> dict:
    """Makes one of the job's saved plans the current one (what the Premiere plugin builds from). Nothing is deleted: the plan it replaces is kept first."""
    from app.post_edit_plan import edit_dir
    from app.post_plan_history import PlanHistoryError, restore_plan
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:
        result = await on_drive(restore_plan, edit_dir(job), body.file, timeout=30.0, writing=True)
    except PlanHistoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_job_plan_restore_ui", {"job_id": job_id, "file": body.file}, "restored" if result["restored"] else "unchanged", postgres_conn)
    return result


@app.post("/post/jobs/{job_id}/edit-plans/rename")
async def post_job_edit_plans_rename(job_id: int, body: PlanFileRequest, _: None = Depends(verify_token)) -> dict:
    """Gives a saved plan a name of your own (an empty name removes it). The plan file itself is untouched."""
    from app.post_edit_plan import edit_dir
    from app.post_plan_history import PlanHistoryError, rename_plan
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:
        return await on_drive(rename_plan, edit_dir(job), body.file, body.label or "", timeout=30.0, writing=True)
    except PlanHistoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class LearnFromEditRequest(BaseModel):
    sequence_name: str | None = None  # the sequence he cut (the plugin sends the active one); default: the saved project's sequence with the most footage shots
    project_path: str | None = None  # the saved .prproj the plugin has open; default: the job's stored Premiere project


class LearnFromProjectRequest(BaseModel):
    project_path: str                 # the saved .prproj the plugin has open
    sequence_name: str | None = None  # the sequence he cut (default: the one with the most footage shots)
    watch: bool = True                # also watch this project's auto-saves from now on


@app.post("/post/learn-from-project")
async def post_learn_from_project(body: LearnFromProjectRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Learn From My Edit for a project that is NOT a POST shoot (he started it himself): reads the saved sequence and records his cut as it is -- no plan to compare
    with -- and, with `watch`, adds the project to the auto-save watch so later states are logged when they settle. A project that IS a shoot's goes through the
    shoot's own route instead. Read-only on the project; never Frank-reachable."""
    from app.post_autosave import Store
    from app.post_learn import LearnError, learn_from_edit, learn_from_project
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    target = os.path.normpath(body.project_path)
    shoot = next((j for j in await list_post_jobs(None, postgres_conn) if j.get("premiere_project_path") and os.path.normpath(j["premiere_project_path"]) == target), None)
    from app.post_learn import NotACutYet
    try:
        result = await (learn_from_edit(shoot, body.sequence_name, body.project_path) if shoot else learn_from_project(body.project_path, body.sequence_name))
    except NotACutYet as exc:   # nothing to learn yet, but he asked to learn from this project: keep watching it, so his cut is logged when it exists
        result = {"sequence": body.sequence_name, "logged": False, "lines": [str(exc)]}
    except LearnError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if shoot is None and body.watch:
        new = Store().add_project(body.project_path)
        result["watching"] = True
        result["lines"].append("Watching this project's auto-saves from now on" + ("" if new else " (already was)") +
                               ": when you stop changing a cut for 45 minutes it is logged by itself, as it is (clip lists and stringouts never are).")
    await record_tool_call("post_learn_from_project_ui", {"project": os.path.basename(body.project_path), "sequence": result["sequence"], "shoot": shoot["id"] if shoot else None}, "ok", postgres_conn)
    return result


# ------------------------------------------------------------------------------------------------ the Shoot Log (app/post_shoot_log.py)
class ShootLogClip(BaseModel):
    name: str | None = None
    path: str


class ShootLogStartRequest(BaseModel):
    project_path: str
    clips: list[ShootLogClip]


class ShootLogProjectRequest(BaseModel):
    project_path: str


class ShootLogOverrideRequest(BaseModel):
    clip: str
    field: str
    value: Any = None


class ShootLogTagRequest(BaseModel):
    max_usd: float | None = None


class ShootLogAppliedRequest(BaseModel):
    report: dict = {}


async def _shoot_log_context(key: str) -> dict:
    from app import post_shoot_log as sl
    ctx = await on_drive(sl.find_context, key)
    if ctx is None:
        raise HTTPException(status_code=404, detail="No Shoot Log with that id.")
    return ctx


async def _shoot_log_job_lookup(project_path: str) -> tuple[dict | None, dict[str, int]]:
    """The POST shoot this project belongs to and its file ids, when the cloud database can say. With no signal the project simply logs on its own."""
    async def look() -> tuple[dict | None, dict[str, int]]:
        async with _pooled_postgres_conn() as postgres_conn:
            target = os.path.normpath(project_path)
            job = next((j for j in await list_post_jobs(None, postgres_conn) if j.get("premiere_project_path") and os.path.normpath(j["premiere_project_path"]) == target), None)
            if job is None:
                return None, {}
            return job, {f["destination_path"]: f["id"] for f in await list_post_job_files(job["id"], postgres_conn)}
    try:
        return await asyncio.wait_for(look(), timeout=8.0)
    except Exception as exc:
        print(f"[shoot log] couldn't check for a POST shoot: {type(exc).__name__}")
        return None, {}


async def _shoot_log_audit(name: str, details: dict) -> None:
    """The usual audit line, best effort: no signal must not stop the log."""
    async def write() -> None:
        async with _pooled_postgres_conn() as postgres_conn:
            await record_tool_call(name, details, "ok", postgres_conn)
    try:
        await asyncio.wait_for(write(), timeout=5.0)
    except Exception as exc:
        print(f"[shoot log] audit line skipped: {type(exc).__name__}")


@app.post("/post/shoot-log/start")
async def post_shoot_log_start(body: ShootLogStartRequest, _: None = Depends(verify_token)) -> dict:
    """Log This Shoot in the plugin: registers the project's clips and starts the free part in the background (camera data, viewing frames, checks). Calling it again carries on where
    it stopped. Reads footage only; spends nothing."""
    from app import post_shoot_log as sl
    ctx = await on_drive(sl.context_for_project, body.project_path)
    job, file_ids = await _shoot_log_job_lookup(body.project_path) if ctx is None or ctx.get("is_shoot") else (None, {})
    if ctx is None:
        ctx = await on_drive(sl.new_context, body.project_path, job, writing=True)
    try:
        started = sl.start_logging(ctx, [c.model_dump() for c in body.clips], file_ids)
    except sl.ShootLogError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    await _shoot_log_audit("post_shoot_log_start_ui", {"project": os.path.basename(body.project_path), "clips": started["clips"]})
    return {"key": ctx["key"], "review_path": f"/static/shoot_log.html?log={ctx['key']}", **started}


@app.get("/post/shoot-log/{key}")
async def post_shoot_log_view(key: str, _: None = Depends(verify_token)) -> dict:
    """Everything the review page shows."""
    from app import post_shoot_log as sl
    return await on_drive(sl.view, await _shoot_log_context(key), timeout=30.0)


@app.post("/post/shoot-log/{key}/stop")
async def post_shoot_log_stop(key: str, _: None = Depends(verify_token)) -> dict:
    from app import post_shoot_log as sl
    ctx = await _shoot_log_context(key)
    return {"run": sl.request_stop(ctx["key"])}


@app.post("/post/shoot-log/{key}/override")
async def post_shoot_log_override(key: str, body: ShootLogOverrideRequest, _: None = Depends(verify_token)) -> dict:
    """One choice of his. They go in their own file and always win over Claude's answers."""
    from app import post_shoot_log as sl
    ctx = await _shoot_log_context(key)
    try:
        return await on_drive(sl.add_override, ctx, body.clip, body.field, body.value, writing=True)
    except sl.ShootLogError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/post/shoot-log/{key}/tag")
async def post_shoot_log_tag(key: str, body: ShootLogTagRequest, _: None = Depends(verify_token)) -> dict:
    """Tag clips with Claude: an explicit click that spends money, stopped by a limit. Frames from the clips go to Anthropic. Never Frank-reachable."""
    from app import post_shoot_log as sl
    from app.post_moments import MomentsError, VisionUnavailableError, check_credit
    ctx = await _shoot_log_context(key)
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    client = AsyncAnthropic(api_key=api_key)
    try:
        await check_credit(client, sl.MODEL)
    except VisionUnavailableError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except MomentsError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    try:
        started = sl.start_tagging(ctx, client, body.max_usd)
    except sl.ShootLogError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    await _shoot_log_audit("post_shoot_log_tag_ui", {"shoot": ctx["name"], "started": started["started"], "estimate": started.get("estimate")})
    return started


@app.get("/post/shoot-log/{key}/thumb/{clip_id}/{index}")
async def post_shoot_log_thumb(key: str, clip_id: int, index: int, _: None = Depends(verify_token)) -> FileResponse:
    from app import post_shoot_log as sl
    out = sl.thumb_path(await _shoot_log_context(key), str(clip_id), index)
    if not await on_drive(out.exists):
        raise HTTPException(status_code=404, detail="That frame hasn't been made.")
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/post/shoot-log/{key}/preview/{clip_id}")
async def post_shoot_log_preview(key: str, clip_id: int, _: None = Depends(verify_token)) -> FileResponse:
    """A small watchable copy, made the first time he plays the clip. The source file comes from the log, never from the request."""
    from app import post_shoot_log as sl
    ctx = await _shoot_log_context(key)
    clip = (await on_drive(sl.load_log, ctx))["clips"].get(str(clip_id))
    if clip is None:
        raise HTTPException(status_code=404, detail="That clip isn't in this log.")
    try:
        return FileResponse(await sl.render_preview(ctx, clip), media_type="video/mp4")
    except sl.ShootLogError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/post/shoot-log/{key}/previews")
async def post_shoot_log_previews(key: str, _: None = Depends(verify_token)) -> dict:
    from app import post_shoot_log as sl
    return await on_drive(sl.preview_state, await _shoot_log_context(key), timeout=30.0)


@app.post("/post/shoot-log/{key}/previews/start")
async def post_shoot_log_previews_start(key: str, _: None = Depends(verify_token)) -> dict:
    """Starts or resumes making previews in the background. Free, and never touches the footage."""
    from app import post_shoot_log as sl
    return sl.start_previews(await _shoot_log_context(key))


@app.post("/post/shoot-log/{key}/previews/pause")
async def post_shoot_log_previews_pause(key: str, _: None = Depends(verify_token)) -> dict:
    from app import post_shoot_log as sl
    return sl.pause_previews(await _shoot_log_context(key))


@app.get("/post/shoot-log/{key}/export.csv")
async def post_shoot_log_csv(key: str, _: None = Depends(verify_token)) -> Response:
    from app import post_shoot_log as sl
    ctx = await _shoot_log_context(key)
    text = await on_drive(sl.to_csv, ctx, timeout=30.0)
    return Response(text, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="shoot-log-{ctx["key"]}.csv"'})


@app.post("/post/shoot-log/apply-plan")
async def post_shoot_log_apply_plan(body: ShootLogProjectRequest, _: None = Depends(verify_token)) -> dict:
    """Apply Shoot Log in the plugin asks what to do for the open project. Read-only here; the plugin does the Premiere side."""
    from app import post_shoot_log as sl
    ctx = await on_drive(sl.context_for_project, body.project_path)
    if ctx is None:
        raise HTTPException(status_code=404, detail="This project hasn't been logged yet. Click Log This Shoot first.")
    return await on_drive(sl.apply_plan, ctx, timeout=30.0)


@app.post("/post/shoot-log/{key}/applied")
async def post_shoot_log_applied(key: str, body: ShootLogAppliedRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_shoot_log as sl
    ctx = await _shoot_log_context(key)
    await on_drive(sl.record_applied, ctx, body.report, timeout=30.0, writing=True)
    await _shoot_log_audit("post_shoot_log_applied_ui", {"shoot": ctx["name"], **body.report})
    return {"ok": True}


# ------------------------------------------------------------------------------------------------ coverage (app/post_coverage.py)
class CoverageNewRequest(BaseModel):
    name: str
    client: str | None = None
    log_key: str | None = None
    template: str | None = None


class CoverageSaveTemplateRequest(BaseModel):
    name: str


class CoverageAddTemplateRequest(BaseModel):
    template: str


class CoverageDetailsRequest(BaseModel):
    name: str | None = None
    client: str | None = None


class CoverageItemRequest(BaseModel):
    moment: str | None = None
    time: str | None = None
    description: str | None = None
    shot_size: str | None = None
    priority: str | None = None
    owner: str | None = None
    kind: str | None = None   # "video", "photo", "" (not said), or "both" when adding (two shots)


class CoverageDraftRequest(BaseModel):
    text: str = ""
    files: list[dict] = []


class CoverageApproveRequest(BaseModel):
    approved: bool = True


class CoverageLinkRequest(BaseModel):
    log_key: str | None = None


class CoverageCheckRequest(BaseModel):
    recheck: bool = False
    max_usd: float | None = None


class CoverageOverrideRequest(BaseModel):
    item: str
    status: str


def _coverage_call(fn, *args, **kwargs):
    """Runs a plan operation, turning what it refuses into a 400 that says why."""
    from app.post_shoot_log import ShootLogError
    try:
        return fn(*args, **kwargs)
    except ShootLogError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _coverage_client() -> AsyncAnthropic:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    return AsyncAnthropic(api_key=api_key)


async def _coverage_credit(client: AsyncAnthropic) -> None:
    from app import post_coverage
    from app.post_moments import MomentsError, VisionUnavailableError, check_credit
    try:
        await check_credit(client, post_coverage.MODEL)
    except VisionUnavailableError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except MomentsError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/post/coverage")
async def post_coverage_overview(_: None = Depends(verify_token)) -> dict:
    """Every coverage plan, and the logged shoots a plan can be linked to."""
    from app import post_coverage
    return post_coverage.overview()


@app.post("/post/coverage")
async def post_coverage_new(body: CoverageNewRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    return _coverage_call(post_coverage.new_plan, body.name, body.client, body.log_key, body.template)


@app.get("/post/coverage/{plan_id}")
async def post_coverage_view(plan_id: str, _: None = Depends(verify_token)) -> dict:
    """Everything the coverage page shows."""
    from app import post_coverage
    from app.post_shoot_log import ShootLogError
    try:
        return await on_drive(post_coverage.view, plan_id, timeout=30.0)
    except ShootLogError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/post/coverage/{plan_id}/save-template")
async def post_coverage_save_template(plan_id: str, body: CoverageSaveTemplateRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    out = _coverage_call(post_coverage.save_template, plan_id, body.name)
    await _on_set_sync_templates()
    return out


@app.post("/post/coverage/{plan_id}/add-template")
async def post_coverage_add_template(plan_id: str, body: CoverageAddTemplateRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    out = _coverage_call(post_coverage.add_from_template, plan_id, body.template)
    await _on_set_push_quietly(plan_id)
    return out


@app.delete("/post/coverage-templates/{template_id}")
async def post_coverage_delete_template(template_id: str, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    _coverage_call(post_coverage.delete_template, template_id)
    await _on_set_sync_templates()
    return {"ok": True}


@app.post("/post/coverage/{plan_id}/details")
async def post_coverage_details(plan_id: str, body: CoverageDetailsRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    out = _coverage_call(post_coverage.rename, plan_id, body.name, body.client)
    await _on_set_push_quietly(plan_id)
    return out


@app.post("/post/coverage/{plan_id}/items")
async def post_coverage_add_item(plan_id: str, body: CoverageItemRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    out = _coverage_call(post_coverage.add_item, plan_id, body.model_dump(exclude_none=True))
    await _on_set_push_quietly(plan_id)
    return out


@app.post("/post/coverage/{plan_id}/items/{item_id}")
async def post_coverage_update_item(plan_id: str, item_id: str, body: CoverageItemRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    out = _coverage_call(post_coverage.update_item, plan_id, item_id, body.model_dump(exclude_none=True))
    await _on_set_push_quietly(plan_id)
    return out


@app.delete("/post/coverage/{plan_id}/items/{item_id}")
async def post_coverage_delete_item(plan_id: str, item_id: str, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    _coverage_call(post_coverage.delete_item, plan_id, item_id)
    await _on_set_push_quietly(plan_id)
    return {"ok": True}


@app.post("/post/coverage/{plan_id}/approve")
async def post_coverage_approve(plan_id: str, body: CoverageApproveRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    return _coverage_call(post_coverage.approve, plan_id, body.approved)


@app.post("/post/coverage/{plan_id}/link")
async def post_coverage_link(plan_id: str, body: CoverageLinkRequest, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    return _coverage_call(post_coverage.link_log, plan_id, body.log_key)


@app.post("/post/coverage/{plan_id}/draft")
async def post_coverage_draft(plan_id: str, body: CoverageDraftRequest, _: None = Depends(verify_token)) -> dict:
    """Drafts the shot list from a brief: an explicit click that spends money and sends the brief to Anthropic. Never Frank-reachable."""
    from app import post_coverage
    _coverage_call(post_coverage.load_plan, plan_id)
    _coverage_call(post_coverage.brief_blocks, body.text, body.files)
    client = _coverage_client()
    await _coverage_credit(client)
    job = _coverage_call(post_coverage.start_draft, plan_id, client, body.text, body.files)
    await _shoot_log_audit("post_coverage_draft_ui", {"plan": plan_id, "files": [Path(str(f.get("name"))).name for f in body.files]})
    return {"job": job}


@app.post("/post/coverage/{plan_id}/check")
async def post_coverage_check(plan_id: str, body: CoverageCheckRequest, _: None = Depends(verify_token)) -> dict:
    """Checks the footage against the shot list: an explicit click that spends money, stopped by a limit. Frames go to Anthropic. Never Frank-reachable."""
    from app import post_coverage
    _coverage_call(post_coverage.load_plan, plan_id)
    client = _coverage_client()
    await _coverage_credit(client)
    started = _coverage_call(post_coverage.start_check, plan_id, client, body.recheck, body.max_usd)
    await _shoot_log_audit("post_coverage_check_ui", {"plan": plan_id, "started": started["started"], "estimate": started.get("estimate")})
    return started


@app.post("/post/coverage/{plan_id}/stop")
async def post_coverage_stop(plan_id: str, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    return {"job": post_coverage.request_stop(plan_id)}


@app.post("/post/coverage/{plan_id}/override")
async def post_coverage_override(plan_id: str, body: CoverageOverrideRequest, _: None = Depends(verify_token)) -> dict:
    """A person's verdict on a shot. Goes in its own file and always wins over the check."""
    from app import post_coverage
    _coverage_call(post_coverage.add_override, plan_id, body.item, body.status)
    return {"ok": True}


def _coverage_pdf_response(data: bytes, name: str) -> Response:
    safe = re.sub(r"[^A-Za-z0-9 ._-]", "", name).strip() or "coverage"
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{safe}.pdf"'})


@app.get("/post/coverage/{plan_id}/report.pdf")
async def post_coverage_report_pdf(plan_id: str, _: None = Depends(verify_token)) -> Response:
    from app import post_coverage
    await _on_set_read(plan_id)   # the latest ticks, if there's signal; the last ones seen if not
    data = await on_drive(_coverage_call, post_coverage.report_pdf, plan_id, timeout=60.0)
    return _coverage_pdf_response(data, f"Coverage report - {post_coverage.load_plan(plan_id)['name']}")


@app.get("/post/coverage/{plan_id}/shot-list.pdf")
async def post_coverage_shot_list_pdf(plan_id: str, _: None = Depends(verify_token)) -> Response:
    from app import post_coverage
    data = await on_drive(_coverage_call, post_coverage.shot_list_pdf, plan_id, timeout=60.0)
    return _coverage_pdf_response(data, f"Shot list - {post_coverage.load_plan(plan_id)['name']}")


# ---- on set: the phone checklist (Shoot Logger Phase 3). Everything under /set/ is public and opens with a phone link, not the main token; see app/on_set_db.py for the rules it keeps.
_SET_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


class SetTick(BaseModel):
    event_id: str = Field(min_length=8, max_length=64)
    item: str = Field(min_length=1, max_length=20)
    done: bool
    by: str = Field(min_length=1, max_length=40)
    note: str = Field(default="", max_length=200)
    at: str | None = Field(default=None, max_length=40)


class SetTicksRequest(BaseModel):
    events: list[SetTick] = Field(max_length=50)


def _set_token(request: Request) -> str:
    """The phone link's token, once it's passed the checks that cost nothing. Comes before any database work."""
    from app import on_set_db
    token = request.headers.get("x-set-token", "")
    verdict = on_set_db.admit(token)
    if verdict == "no":
        raise HTTPException(status_code=404, detail=on_set_db.NOT_ACTIVE, headers=_SET_HEADERS)
    if verdict == "slow":
        raise HTTPException(status_code=429, detail="Too many requests. Try again in a minute.", headers=_SET_HEADERS)
    return token


@app.get("/set/state")
async def set_state(request: Request, since: int = Query(0, ge=0, le=2**53), v: int = Query(0, ge=0, le=2**53)) -> JSONResponse:
    """What one phone link can see: its list, and the ticks since the last time it asked."""
    from app import on_set_db
    token = _set_token(request)
    async with _pooled_postgres_conn() as conn:
        link = await on_set_db.find_link(token, conn)
        if link is None:
            raise HTTPException(status_code=404, detail=on_set_db.NOT_ACTIVE, headers=_SET_HEADERS)
        ticks = await on_set_db.ticks_since(link["plan_id"], since, conn)
    return JSONResponse(on_set_db.state_payload(link, ticks, since, v), headers=_SET_HEADERS)


async def _set_body(request: Request, model: Any, limit: int | None = None) -> Any:
    """A public route's body, read only after its checks have passed, and only up to a limit."""
    from app import on_set_db
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > (limit or on_set_db.MAX_BODY_BYTES):
            raise HTTPException(status_code=413, detail="That's too much at once.", headers=_SET_HEADERS)
    try:
        return model.model_validate_json(bytes(raw))
    except ValidationError:
        raise HTTPException(status_code=422, detail="That couldn't be read.", headers=_SET_HEADERS) from None


@app.post("/set/ticks")
async def set_ticks(request: Request) -> JSONResponse:
    """Ticks from one phone link. All it can do is add them, to its own list."""
    from app import on_set_db
    token = _set_token(request)
    body = await _set_body(request, SetTicksRequest)
    async with _pooled_postgres_conn() as conn:
        link = await on_set_db.find_link(token, conn)
        if link is None:
            raise HTTPException(status_code=404, detail=on_set_db.NOT_ACTIVE, headers=_SET_HEADERS)
        out = await on_set_db.add_ticks(link, [e.model_dump() for e in body.events], conn)
    return JSONResponse(out, headers=_SET_HEADERS)


# ---- the owner's phone: making and changing lists with no Mac. A login of its own, from a one-time QR code on the Mac, that reaches shot lists and nothing else. See app/on_set_manage.py.
class SetClaimRequest(BaseModel):
    code: str = Field(min_length=20, max_length=100)


class SetNewListRequest(BaseModel):
    name: str = Field(max_length=200)
    client: str = Field(default="", max_length=200)
    shoot_date: str = Field(max_length=20)
    template: str | None = Field(default=None, max_length=40)


class SetListDetailsRequest(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    client: str | None = Field(default=None, max_length=200)
    shoot_date: str | None = Field(default=None, max_length=20)


class SetItemRequest(BaseModel):
    moment: str | None = Field(default=None, max_length=200)
    time: str | None = Field(default=None, max_length=40)
    description: str | None = Field(default=None, max_length=400)
    size: str | None = Field(default=None, max_length=40)
    priority: str | None = Field(default=None, max_length=40)
    owner: str | None = Field(default=None, max_length=80)
    kind: str | None = Field(default=None, max_length=10)


class SetMomentTimeRequest(BaseModel):
    moment: str = Field(max_length=200)
    time: str = Field(default="", max_length=40)


class SetDraftRequest(BaseModel):
    text: str = Field(default="", max_length=20000)
    files: list[dict] = Field(default=[], max_length=6)


_SET_LOGIN_COOKIE = "onset_manager"
_SET_LOGIN_DAYS = 400


def _set_manager_key(request: Request) -> str:
    """The phone login's key, once it's passed the checks that cost nothing. Comes before any database work. It only ever comes from its cookie, so no address or message can carry it."""
    from app import on_set_db
    key = request.cookies.get(_SET_LOGIN_COOKIE, "")
    verdict = on_set_db.admit(key)
    if verdict == "no":
        raise HTTPException(status_code=404, detail=on_set_db.NOT_SET_UP, headers=_SET_HEADERS)
    if verdict == "slow":
        raise HTTPException(status_code=429, detail="Too many requests. Try again in a minute.", headers=_SET_HEADERS)
    return key


async def _set_manage(key: str, work: Any) -> JSONResponse:
    """Runs one action for the owner's phone."""
    from app import on_set_db, on_set_manage
    async with _pooled_postgres_conn() as conn:
        if await on_set_db.find_manager(key, conn) is None:
            raise HTTPException(status_code=404, detail=on_set_db.NOT_SET_UP, headers=_SET_HEADERS)
        try:
            out = await work(conn)
        except on_set_manage.ListError as exc:
            raise HTTPException(status_code=400, detail=str(exc), headers=_SET_HEADERS) from None
    if out is None:
        raise HTTPException(status_code=404, detail="That list doesn't exist.", headers=_SET_HEADERS)
    return JSONResponse(out, headers=_SET_HEADERS)


@app.post("/set/manage/claim")
async def set_manage_claim(request: Request) -> JSONResponse:
    """Swaps the one-time code from the Mac's QR for this phone's lasting login. It goes in a cookie the page's own scripts can't read and other sites can't trigger, so forwarding any address hands over nothing."""
    from app import on_set_db
    body = await _set_body(request, SetClaimRequest)
    verdict = on_set_db.admit(body.code)
    if verdict == "slow":
        raise HTTPException(status_code=429, detail="Too many requests. Try again in a minute.", headers=_SET_HEADERS)
    async with _pooled_postgres_conn() as conn:
        key = await on_set_db.claim_setup(body.code, conn) if verdict == "ok" else None
    if key is None:
        raise HTTPException(status_code=404, detail="That QR code has been used or has run out. Make a new one on the Mac.", headers=_SET_HEADERS)
    response = JSONResponse({"ok": True}, headers=_SET_HEADERS)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(_SET_LOGIN_COOKIE, key, max_age=_SET_LOGIN_DAYS * 86400, path="/set/manage", httponly=True, samesite="strict", secure=secure)
    return response


@app.get("/set/manage/lists")
async def set_manage_lists(request: Request) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.overview(conn))


@app.post("/set/manage/lists")
async def set_manage_new_list(request: Request) -> JSONResponse:
    from app import on_set_manage
    key = _set_manager_key(request)
    body = await _set_body(request, SetNewListRequest)
    return await _set_manage(key, lambda conn: on_set_manage.create_list(body.name, body.client, body.shoot_date, body.template, conn))


@app.get("/set/manage/lists/{plan_id}")
async def set_manage_get_list(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.get_list(plan_id, conn))


@app.post("/set/manage/lists/{plan_id}")
async def set_manage_list_details(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    key = _set_manager_key(request)
    body = await _set_body(request, SetListDetailsRequest)
    return await _set_manage(key, lambda conn: on_set_manage.update_details(plan_id, body.model_dump(), conn))


@app.post("/set/manage/lists/{plan_id}/items")
async def set_manage_add_item(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    key = _set_manager_key(request)
    body = await _set_body(request, SetItemRequest)
    return await _set_manage(key, lambda conn: on_set_manage.add_item(plan_id, body.model_dump(exclude_none=True), conn))


@app.post("/set/manage/lists/{plan_id}/items/{item_id}")
async def set_manage_update_item(request: Request, plan_id: str, item_id: str) -> JSONResponse:
    from app import on_set_manage
    key = _set_manager_key(request)
    body = await _set_body(request, SetItemRequest)
    return await _set_manage(key, lambda conn: on_set_manage.update_item(plan_id, item_id, body.model_dump(exclude_none=True), conn))


@app.delete("/set/manage/lists/{plan_id}/items/{item_id}")
async def set_manage_delete_item(request: Request, plan_id: str, item_id: str) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.delete_item(plan_id, item_id, conn))


@app.post("/set/manage/lists/{plan_id}/moment")
async def set_manage_moment_time(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    key = _set_manager_key(request)
    body = await _set_body(request, SetMomentTimeRequest)
    return await _set_manage(key, lambda conn: on_set_manage.set_moment_time(plan_id, body.moment, body.time, conn))


@app.post("/set/manage/lists/{plan_id}/draft")
async def set_manage_draft(request: Request, plan_id: str) -> JSONResponse:
    """Drafts a list from a brief: a tap that spends a little, within a daily limit, and sends the brief to Anthropic. A big body is only read once the login has been checked, and no connection is held while it arrives."""
    from app import on_set_db, on_set_manage
    key = _set_manager_key(request)
    async with _pooled_postgres_conn() as conn:
        manager = await on_set_db.find_manager(key, conn)
    if manager is None:
        raise HTTPException(status_code=404, detail=on_set_db.NOT_SET_UP, headers=_SET_HEADERS)
    body = await _set_body(request, SetDraftRequest, on_set_manage.MAX_DRAFT_BODY_BYTES)
    client = _coverage_client()
    return await _set_manage(key, lambda conn: on_set_manage.start_draft(plan_id, manager, body.text, body.files, client, _pooled_postgres_conn, conn))


@app.post("/set/manage/lists/{plan_id}/link")
async def set_manage_link_on(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.turn_on(plan_id, conn))


@app.delete("/set/manage/lists/{plan_id}/link")
async def set_manage_link_off(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.stop_link(plan_id, conn))


@app.delete("/set/manage/lists/{plan_id}")
async def set_manage_delete(request: Request, plan_id: str) -> JSONResponse:
    from app import on_set_manage
    return await _set_manage(_set_manager_key(request), lambda conn: on_set_manage.delete_list(plan_id, conn))


class CoverageOnSetRequest(BaseModel):
    shoot_date: str


class CoveragePhoneRequest(BaseModel):
    label: str = "My phone"


async def _on_set_sync_templates() -> None:
    """Copies the Mac's saved lists up, so a phone can start from them. Best effort: with no signal, a phone keeps what it last had."""
    from app import on_set_db, post_coverage
    async def send() -> None:
        async with _pooled_postgres_conn() as conn:
            await on_set_db.ensure_tables(conn)
            await on_set_db.replace_templates([post_coverage.load_template(t["id"]) for t in post_coverage.list_templates()], conn)
    try:
        await asyncio.wait_for(send(), timeout=10.0)
    except Exception as exc:
        print(f"[on set] couldn't copy templates up: {type(exc).__name__}")


@app.get("/post/coverage-phone")
async def post_coverage_phone(_: None = Depends(verify_token)) -> dict:
    """Phones that can make lists with no Mac."""
    from app import on_set_db
    async def fetch() -> list:
        async with _pooled_postgres_conn() as conn:
            return await on_set_db.list_managers(conn)
    try:
        return {"phones": await asyncio.wait_for(fetch(), timeout=8.0), "offline": False}
    except Exception as exc:
        print(f"[on set] couldn't read phones: {type(exc).__name__}")
        return {"phones": [], "offline": True}


@app.post("/post/coverage-phone")
async def post_coverage_phone_setup(body: CoveragePhoneRequest, _: None = Depends(verify_token)) -> dict:
    """Makes a one-time QR code that gives a phone its login. An explicit click, because that phone can then make and change shot lists from anywhere."""
    from app import on_set_db, post_coverage
    label = on_set_db._clean_text(body.label, 40) or "My phone"
    async def make() -> tuple:
        async with _pooled_postgres_conn() as conn:
            await on_set_db.ensure_tables(conn)
            return await on_set_db.new_setup(label, conn)
    try:
        manager_id, code = await asyncio.wait_for(make(), timeout=15.0)
    except Exception as exc:
        print(f"[on set] couldn't make a phone setup: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=503, detail="Couldn't reach the cloud. Check your signal and try again.") from None
    await _on_set_sync_templates()
    await _shoot_log_audit("post_coverage_phone_setup_ui", {"phone": manager_id, "label": label})
    return {"id": manager_id, "url": f"{post_coverage.CONFIG['on_set']['public_url'].rstrip('/')}/static/on_set_manage.html#s={code}", "minutes": on_set_db.SETUP_MINUTES}


@app.delete("/post/coverage-phone/{manager_id}")
async def post_coverage_phone_off(manager_id: str, _: None = Depends(verify_token)) -> dict:
    """Turns a phone's login off, straight away. Links it already sent keep working: stop those separately."""
    from app import on_set_db
    async def stop() -> None:
        async with _pooled_postgres_conn() as conn:
            await on_set_db.revoke_manager(manager_id, conn)
    try:
        await asyncio.wait_for(stop(), timeout=10.0)
    except Exception as exc:
        print(f"[on set] couldn't turn a phone off: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="Couldn't reach the cloud, so that phone can still make lists. Check your signal and try again.") from None
    await _shoot_log_audit("post_coverage_phone_off_ui", {"phone": manager_id})
    return {"ok": True}


@app.post("/post/coverage-phone/sync")
async def post_coverage_phone_sync(_: None = Depends(verify_token)) -> dict:
    """Brings any lists made on a phone into Coverage Plans. With no signal it just finds nothing new."""
    from app import on_set_db, post_coverage
    contents = lambda templates: {t["id"]: (t["name"], t["items"]) for t in templates}
    async def fetch() -> list:
        async with _pooled_postgres_conn() as conn:
            # Saving or deleting a template sends it up there and then. A starter that arrives in an update has only this to send it. With no phone set up the cloud copy is empty, and stays that way.
            cloud = await on_set_db.load_templates(conn)
            local = [post_coverage.load_template(t["id"]) for t in post_coverage.list_templates()]
            if cloud and contents(cloud) != contents(local):
                await on_set_db.replace_templates(local, conn)
            return await on_set_db.all_lists(conn)
    try:
        rows = await asyncio.wait_for(fetch(), timeout=8.0)
    except Exception as exc:
        print(f"[on set] couldn't look for phone lists: {type(exc).__name__}")
        return {"imported": 0, "offline": True}
    imported = changed = 0
    for row in rows:
        if row["source"] == "phone" and post_coverage.import_phone_list(row, row["share_token"]):
            imported += 1
        # A list that isn't open here still has to show the right date and link state in the picker: the same read an open list does, when there's something to take in.
        moved = post_coverage.relink_on_set(row)
        local = post_coverage.on_set_local(row["plan_id"])
        if local and not local.get("token") and not post_coverage.load_on_set_ticks(row["plan_id"]):
            # Made and stopped on a phone before this Mac ever saw it: with no address, an open list's read can't fetch its ticks, and the report needs them.
            async def stopped_ticks(plan_id: str = row["plan_id"]) -> list:
                async with _pooled_postgres_conn() as conn:
                    return await on_set_db.ticks_since(plan_id, 0, conn)
            try:
                post_coverage.save_on_set_ticks(row["plan_id"], on_set_db.current_ticks(await asyncio.wait_for(stopped_ticks(), timeout=8.0)))
            except Exception as exc:
                print(f"[on set] couldn't read a stopped list's ticks: {type(exc).__name__}")
        behind = local.get("sent_version") is not None and row["list_version"] > local["sent_version"]
        if local.get("token") and (row["revoked_at"] or behind):
            read = await _on_set_read(row["plan_id"])
            moved = moved or bool(row["revoked_at"]) or bool(read.get("adopted"))
        changed += moved
    # Deleted on a phone: nothing in the cloud says so but its absence, and the picker shouldn't go on calling it live.
    in_cloud = {row["plan_id"] for row in rows}
    for plan in post_coverage.list_plans():
        if plan["id"] not in in_cloud and post_coverage.on_set_local(plan["id"]).get("token"):
            read = await _on_set_read(plan["id"])
            changed += not read["live"]
    return {"imported": imported, "changed": changed, "offline": False}


def _on_set_shoot_date(raw: str) -> str:
    from datetime import date
    try:
        return date.fromisoformat(raw).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Pick the shoot date.") from None


async def _on_set_publish(plan_id: str, token: str, shoot_date: str) -> None:
    """Sends the list as it stands to phones, and notes that it did."""
    from app import on_set_db, post_coverage
    plan = post_coverage.load_plan(plan_id)
    conf = post_coverage.CONFIG["on_set"]
    expires = on_set_db.expiry_for(shoot_date, conf["link_days_after_shoot"])
    async def send() -> dict:
        async with _pooled_postgres_conn() as conn:
            await on_set_db.ensure_tables(conn)
            return await on_set_db.publish(plan_id, token, plan["name"], plan.get("client") or "", shoot_date, post_coverage.on_set_items(plan), conf["settings"], expires, conn)
    link = await asyncio.wait_for(send(), timeout=15.0)
    post_coverage.save_on_set_local(plan_id, {"token": token, "shoot_date": shoot_date, "expires_at": expires, "sent_hash": post_coverage.on_set_hash(plan, shoot_date), "sent_version": link["list_version"]})


async def _on_set_push_quietly(plan_id: str) -> None:
    """After an edit, if the plan has a live link: phones get the new list. With no signal the page says they have an older one, and offers to send it."""
    from app import post_coverage
    from app.on_set_db import now_iso
    local = post_coverage.on_set_local(plan_id)
    if not local.get("token") or local.get("expires_at", "") <= now_iso():   # an edit must never bring a run-out link back to life
        return
    try:
        await _on_set_publish(plan_id, local["token"], local["shoot_date"])
    except Exception as exc:
        print(f"[on set] couldn't update phones: {type(exc).__name__}")


async def _on_set_read(plan_id: str) -> dict:
    """The phone link's state for this Mac: fresh from the shared database if there's signal, the last ticks seen if not."""
    from app import on_set_db, post_coverage
    local = post_coverage.on_set_local(plan_id)
    out: dict = {"live": False, "ever": bool(local), "offline": False, "ticks": post_coverage.load_on_set_ticks(plan_id), "shoot_date": local.get("shoot_date"), "expires_at": local.get("expires_at")}
    if not local.get("token"):
        return out
    out.update({"live": True, "url": post_coverage.on_set_url(local["token"]), "in_sync": local.get("sent_hash") == post_coverage.on_set_hash(post_coverage.load_plan(plan_id), local["shoot_date"])})
    async def fetch() -> tuple:
        async with _pooled_postgres_conn() as conn:
            return await on_set_db.get_link(plan_id, conn), await on_set_db.ticks_since(plan_id, 0, conn), await on_set_db.get_share(plan_id, conn)
    try:
        link, events, share = await asyncio.wait_for(fetch(), timeout=8.0)
    except Exception as exc:
        print(f"[on set] couldn't read ticks: {type(exc).__name__}")
        out["offline"] = True
        return out
    out["ticks"] = on_set_db.current_ticks(events)
    post_coverage.save_on_set_ticks(plan_id, out["ticks"])
    if link is None or link["revoked_at"]:
        # Stopped from a phone. The address has to stay dead, so this Mac forgets it too.
        post_coverage.save_on_set_local(plan_id, {**local, "token": None})
        out["live"] = False
        out.pop("url", None)
        out.pop("in_sync", None)
        return out
    plan = post_coverage.load_plan(plan_id)
    fresh = dict(local)
    # Changed on a phone since this Mac last sent it. Unsent edits here are left alone, and the page offers to send them.
    if local.get("sent_version") is not None and link["list_version"] > local["sent_version"] and post_coverage.on_set_hash(plan, local["shoot_date"]) == local.get("sent_hash"):
        post_coverage.adopt_on_set_list(plan_id, link)
        plan = post_coverage.load_plan(plan_id)
        fresh.update({"shoot_date": link["shoot_date"], "sent_version": link["list_version"], "sent_hash": post_coverage.on_set_hash(plan, link["shoot_date"])})
        out["adopted"] = True
    if share and share["token"] != local["token"]:
        fresh["token"] = share["token"]
    fresh["expires_at"] = link["expires_at"]
    if fresh != local:
        post_coverage.save_on_set_local(plan_id, fresh)
    out.update({"url": post_coverage.on_set_url(fresh["token"]), "shoot_date": fresh["shoot_date"], "expires_at": fresh["expires_at"], "in_sync": fresh.get("sent_hash") == post_coverage.on_set_hash(plan, fresh["shoot_date"]), "expired": link["expires_at"] <= on_set_db.now_iso()})
    return out


@app.get("/post/coverage/{plan_id}/on-set")
async def post_coverage_on_set(plan_id: str, _: None = Depends(verify_token)) -> dict:
    from app import post_coverage
    _coverage_call(post_coverage.load_plan, plan_id)
    return await _on_set_read(plan_id)


@app.post("/post/coverage/{plan_id}/on-set")
async def post_coverage_on_set_make(plan_id: str, body: CoverageOnSetRequest, _: None = Depends(verify_token)) -> dict:
    """Makes the phone link, or changes its date or resends the list. An explicit click: this puts a copy of the shot list where anyone with the link can read it."""
    from app import on_set_db, post_coverage
    plan = _coverage_call(post_coverage.load_plan, plan_id)
    local = post_coverage.on_set_local(plan_id)
    shoot_date = _on_set_shoot_date(body.shoot_date)
    if not plan["items"]:
        raise HTTPException(status_code=400, detail="There are no shots on this list yet.")
    if not local.get("token") and not plan.get("approved_at"):
        raise HTTPException(status_code=400, detail="Approve the list first, so the crew doesn't get a draft.")
    try:
        await _on_set_publish(plan_id, local.get("token") or on_set_db.new_token(), shoot_date)
    except Exception as exc:
        print(f"[on set] couldn't make the link: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=503, detail="Couldn't reach the cloud. Check your signal and try again.") from None
    await _shoot_log_audit("post_coverage_on_set_ui", {"plan": plan_id, "shoot_date": shoot_date})
    return await _on_set_read(plan_id)


@app.delete("/post/coverage/{plan_id}/on-set")
async def post_coverage_on_set_stop(plan_id: str, _: None = Depends(verify_token)) -> dict:
    """Stops the link. Phones lose the list on their next request, ticks stay for the report, and making a link again gives a new address."""
    from app import on_set_db, post_coverage
    _coverage_call(post_coverage.load_plan, plan_id)
    local = post_coverage.on_set_local(plan_id)
    if local.get("token"):
        final = await _on_set_read(plan_id)
        async def stop() -> None:
            async with _pooled_postgres_conn() as conn:
                await on_set_db.revoke(plan_id, conn)
        try:
            await asyncio.wait_for(stop(), timeout=10.0)
        except Exception as exc:
            print(f"[on set] couldn't stop the link: {type(exc).__name__}")
            raise HTTPException(status_code=503, detail="Couldn't reach the cloud, so the link is still live. Check your signal and try again.") from None
        post_coverage.save_on_set_local(plan_id, {"token": None, "shoot_date": final.get("shoot_date"), "expires_at": None, "sent_hash": None})
        await _shoot_log_audit("post_coverage_on_set_stop_ui", {"plan": plan_id})
    return await _on_set_read(plan_id)


@app.delete("/post/coverage/{plan_id}")
async def post_coverage_delete(plan_id: str, _: None = Depends(verify_token)) -> dict:
    """Deletes a list from the cloud and this Mac for good. A live link has to be stopped first. The cloud goes first: if it's still there, a list made on a phone would only come back."""
    from app import on_set_db, post_coverage
    _coverage_call(post_coverage.load_plan, plan_id)
    if (post_coverage.job_state(plan_id) or {}).get("state") == "running":
        raise HTTPException(status_code=409, detail="A job is running on this list. Stop it or let it finish first.")
    if post_coverage.on_set_local(plan_id).get("token"):
        await _on_set_read(plan_id)   # it may have been stopped on the phone since this Mac last looked
    status = post_coverage.on_set_status(plan_id)
    if status and status["state"] == "live":
        raise HTTPException(status_code=409, detail="Stop the link first. A live list can't be deleted.")
    if status:
        async def remove() -> Any:
            async with _pooled_postgres_conn() as conn:
                await on_set_db.ensure_tables(conn)
                return await on_set_db.delete_list(plan_id, conn)
        try:
            gone = await asyncio.wait_for(remove(), timeout=15.0)
        except Exception as exc:
            print(f"[on set] couldn't delete a list: {type(exc).__name__}")
            raise HTTPException(status_code=503, detail="Couldn't reach the cloud, so nothing was deleted. Check your signal and try again.") from None
        if gone is False:
            raise HTTPException(status_code=409, detail="This list has a live link again, made on your phone. Stop it first.")
    _coverage_call(post_coverage.delete_plan, plan_id)
    await _shoot_log_audit("post_coverage_delete_ui", {"plan": plan_id})
    return {"ok": True}


class ProjectPlanRequest(BaseModel):
    project_path: str                 # the saved .prproj the plugin has open


@app.post("/post/project-plan")
async def post_project_plan(body: ProjectPlanRequest, _: None = Depends(verify_token)) -> dict:
    """The latest learned plan for a project that is NOT a POST shoot (learning/transfer_cut.py: made from an edit he cut by hand in that project), for the
    plugin's Build My Edit. 404 when there is none. Read-only."""
    from learning.transfer_cut import load_project_plan
    plan = await on_drive(load_project_plan, body.project_path)
    if plan is None:
        raise HTTPException(status_code=404, detail="No learned plan for this project.")
    return plan


class ProjectPlanBuiltRequest(BaseModel):
    project_path: str
    sequence_name: str
    placed: int


@app.post("/post/project-plan/built")
async def post_project_plan_built(body: ProjectPlanBuiltRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """The plugin reports that it built a learned plan: which sequence, how many shots placed (kept with the plan, so the build can be checked and compared)."""
    from app.post_edit_plan import edit_dir
    from learning.transfer_cut import workspace
    folder = edit_dir(workspace(body.project_path))
    line = {"at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "sequence_name": body.sequence_name, "placed": body.placed}
    await on_drive(lambda: (folder.mkdir(parents=True, exist_ok=True), open(folder / "builds.jsonl", "a").write(json.dumps(line) + "\n")), writing=True)
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await record_tool_call("post_project_plan_built_ui", {"project": os.path.basename(body.project_path), **line}, "ok", postgres_conn)
    return {"recorded": True}


@app.post("/post/jobs/{job_id}/learn-from-edit")
async def post_job_learn_from_edit(job_id: int, body: LearnFromEditRequest, _: None = Depends(verify_token)) -> dict:
    """Reads the edit Josh finished from the SAVED Premiere project, compares it with the job's saved plan (kept / changed / dropped, and how his moments line up with
    Claude's described ones) and logs it to backend/data/learning/feedback/. Read-only on the project and the plan. Triggered from the plugin's "Learn From My Edit"
    button (which saves the project first); never Frank-reachable."""
    from app.post_learn import LearnError, learn_from_edit
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:
        result = await learn_from_edit(job, body.sequence_name, body.project_path)
    except LearnError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_job_learn_from_edit_ui", {"job_id": job_id, "sequence": result["sequence"], "shots": result["summary"]["his_shots"]}, "ok", postgres_conn)
    return result


@app.post("/post/jobs/{job_id}/edit-preview")
async def post_job_edit_preview(job_id: int, _: None = Depends(verify_token)) -> dict:
    """Renders the saved plan to a small vertical MP4 with the music, so it can be watched before Premiere."""
    from app.post_edit_plan import EditPlanError, edit_dir, load_saved_plan, render_preview
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    plan = await on_drive(load_saved_plan, job)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Job #{job_id} has no edit plan yet -- plan one first.")
    out = edit_dir(job) / "edit_preview.mp4"
    try:
        await render_preview(plan, plan["music"]["cut_path"], str(out), str(edit_dir(job) / "preview_work"))
    except EditPlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    from app.post_edit_plan import write_preview_fingerprint
    await on_drive(write_preview_fingerprint, job, plan, writing=True)  # lets the planning screen tell whether this preview still matches the plan
    return {"preview_path": str(out), "shots": len(plan["shots"]), "seconds": plan["duration_seconds"]}


_EDIT_REVIEW_LOCK = asyncio.Lock()  # one decision at a time: each one reads, changes and rewrites the plan file


async def _review_context(job_id: int, request: Request):
    """(job, plan, clips-with-moments) for the review routes; HTTP errors for the usual misses."""
    from app.post_edit_plan import attach_moments, load_job_clips, load_saved_plan, mark_rejected
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    plan = await on_drive(load_saved_plan, job)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Job #{job_id} has no edit plan yet -- plan one first.")
    clips = await on_drive(attach_moments, await load_job_clips(job_id, postgres_conn), job)
    await on_drive(mark_rejected, clips, job, timeout=30.0)
    if plan.get("mode") in ("highlight", "story"):
        from app.post_steady import analyse_clips  # a corporate plan's swaps come from the steadiness analysis (cached per job, so this is a read, not a re-analysis)
        await analyse_clips(clips, job)
    return job, plan, clips, postgres_conn


@app.get("/post/jobs/{job_id}/edit-review")
async def post_job_edit_review(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Every slot of the saved plan with its current moment and a few alternatives (see post_review.py)."""
    from app.post_review import build_review
    job, plan, clips, _conn = await _review_context(job_id, request)
    review = build_review(plan, clips)
    review["job"] = {"id": job["id"], "shoot_name": job["shoot_name"]}
    return review


@app.get("/post/jobs/{job_id}/edit-review/clip")
async def post_job_edit_review_clip(
    job_id: int, file_id: int, start: float, seconds: float, request: Request, speed: float = 1.0, _: None = Depends(verify_token)
) -> FileResponse:
    """A small silent looping preview of one candidate moment (rendered once, then cached on disk). The source
    file comes from the job's own records, never from the request."""
    from app.post_edit_plan import edit_dir
    from app.post_review import ReviewError, clip_cache_path, render_review_clip
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    row = next((f for f in await list_post_job_files(job_id, postgres_conn) if f["id"] == file_id), None)
    if row is None or not await on_drive(Path(row["destination_path"]).exists):
        raise HTTPException(status_code=404, detail=f"File {file_id} isn't available on job {job_id}")
    start, seconds = max(0.0, min(start, 7200.0)), max(0.1, min(seconds, 5.0))
    if speed not in (1.0, 0.5):
        raise HTTPException(status_code=400, detail="speed has to be 1.0 (normal) or 0.5 (half speed)")
    try:
        out = await render_review_clip(row["destination_path"], start, seconds, clip_cache_path(edit_dir(job), file_id, start, seconds, speed), speed)
    except ReviewError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return FileResponse(out, media_type="video/mp4")


class ReviewChoiceRequest(BaseModel):
    slot_index: int
    file_id: int
    source_in: float
    action: str  # "swap" (use this moment) or "approve" (keep the current one)


def _save_review_choice(job: dict, job_id: int, plan: dict, action: str, outcome: dict) -> str | None:
    from app.post_edit_plan import edit_dir, plan_to_json
    from app.post_review import log_record
    (edit_dir(job) / "edit_plan_latest.json").write_text(plan_to_json(plan))
    return log_record(edit_dir(job), job_id, plan, action, outcome)   # the learning event's id, for a reason given afterwards


@app.post("/post/jobs/{job_id}/edit-review/choice")
async def post_job_edit_review_choice(job_id: int, body: ReviewChoiceRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Puts the chosen moment into the plan (or approves the current one), saves the plan, and logs the decision
    with everything that was passed over."""
    from app.post_edit_plan import edit_dir, plan_to_json
    from app.post_review import ReviewError, apply_choice, build_review, log_record
    async with _EDIT_REVIEW_LOCK:
        job, plan, clips, postgres_conn = await _review_context(job_id, request)
        try:
            outcome = apply_choice(plan, clips, body.slot_index, body.file_id, body.source_in, body.action)
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        event_id = await on_drive(_save_review_choice, job, job_id, plan, body.action, outcome, writing=True)
        review = build_review(plan, clips)
    await record_tool_call("post_job_edit_review_ui", {"job_id": job_id, "slot": body.slot_index, "action": body.action}, "ok", postgres_conn)
    return {"slot": next(s for s in review["slots"] if s["index"] == body.slot_index), "approved": review["approved"], "total": review["total"], "swapped": review["swapped"],
            "slowed": review["slowed"], "event_id": event_id}


class ReviewSpeedRequest(BaseModel):
    slot_index: int
    speed: float  # 1.0 = normal, 0.5 = half speed (only for 48+ fps clips)


def _save_review_speed(job: dict, job_id: int, plan: dict, outcome: dict) -> None:
    from app.post_edit_plan import edit_dir, plan_to_json
    from app.post_review import log_speed_record
    (edit_dir(job) / "edit_plan_latest.json").write_text(plan_to_json(plan))
    log_speed_record(edit_dir(job), job_id, plan, outcome)


@app.post("/post/jobs/{job_id}/edit-review/speed")
async def post_job_edit_review_speed(job_id: int, body: ReviewSpeedRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Slows one shot to half speed, or puts it back to normal (see post_review.set_speed). The shot keeps its slot; the plan is saved and the decision logged."""
    from app.post_review import ReviewError, build_review, set_speed
    async with _EDIT_REVIEW_LOCK:
        job, plan, clips, postgres_conn = await _review_context(job_id, request)
        try:
            outcome = set_speed(plan, clips, body.slot_index, body.speed)
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await on_drive(_save_review_speed, job, job_id, plan, outcome, writing=True)
        review = build_review(plan, clips)
    await record_tool_call("post_job_edit_review_speed_ui", {"job_id": job_id, "slot": body.slot_index, "speed": body.speed}, "ok", postgres_conn)
    return {"slot": next(s for s in review["slots"] if s["index"] == body.slot_index), "approved": review["approved"], "total": review["total"], "swapped": review["swapped"], "slowed": review["slowed"]}


def _save_review_change(job: dict, plan: dict, events: list[dict], archive: bool = False) -> int:
    """Writes the plan (archiving the one it replaces first when `archive`: a regeneration changes many shots at once, so Plan history can bring them back) and the
    change's learning events. Returns how many events were written (-1 = not recorded)."""
    from app import post_learning_events as le
    from app.post_edit_plan import archive_previous_plan, edit_dir, plan_to_json
    if archive:
        archive_previous_plan(edit_dir(job))
    (edit_dir(job) / "edit_plan_latest.json").write_text(plan_to_json(plan))
    return le.record_for_job(edit_dir(job), events)


class ReviewLockRequest(BaseModel):
    slot_index: int
    locked: bool = True


@app.post("/post/jobs/{job_id}/edit-review/lock")
async def post_job_edit_review_lock(job_id: int, body: ReviewLockRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Locks a shot so Regenerate leaves it alone (it also counts as reviewed), or unlocks it. Saved in the plan; logged as a learning event."""
    from app.post_review import ReviewError, build_review, review_events, set_lock
    async with _EDIT_REVIEW_LOCK:
        job, plan, clips, postgres_conn = await _review_context(job_id, request)
        try:
            outcome = set_lock(plan, body.slot_index, body.locked)
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await on_drive(_save_review_change, job, plan, review_events(job_id, plan, "locked" if body.locked else "unlocked", outcome), writing=True)
        review = build_review(plan, clips)
    await record_tool_call("post_job_edit_review_lock_ui", {"job_id": job_id, "slot": body.slot_index, "locked": body.locked}, "ok", postgres_conn)
    return {"slot": next(s for s in review["slots"] if s["index"] == body.slot_index), "approved": review["approved"], "total": review["total"], "locked": review["locked"]}


class ReviewRegenerateRequest(BaseModel):
    from_index: int
    to_index: int


@app.post("/post/jobs/{job_id}/edit-review/regenerate")
async def post_job_edit_review_regenerate(job_id: int, body: ReviewRegenerateRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Re-picks the shots from `from_index` to `to_index` that Josh hasn't decided on (locked, kept, picked and slowed shots stay) with the planner's own picker
    (post_review.regenerate_section); shots outside the range and cut timing never change. Each changed shot offers back the moment it had just before. The plan it
    replaces is archived first (Plan history can restore it). Saved in the plan; logged as learning events."""
    from app.post_review import ReviewError, build_review, regenerate_section, review_events
    async with _EDIT_REVIEW_LOCK:
        job, plan, clips, postgres_conn = await _review_context(job_id, request)
        try:
            outcome = await asyncio.to_thread(regenerate_section, plan, clips, body.from_index, body.to_index)   # a picker pass: off the event loop, so chat stays responsive
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        events = review_events(job_id, plan, "regenerated", outcome)
        written = await on_drive(_save_review_change, job, plan, events, bool(outcome["regenerated"]), writing=True)   # archive only when something changed
        review = build_review(plan, clips)
    await record_tool_call("post_job_edit_review_regenerate_ui", {"job_id": job_id, "from": body.from_index, "to": body.to_index, "changed": len(outcome["regenerated"])}, "ok", postgres_conn)
    changed = {c["index"] for c in outcome["regenerated"]}
    return {"regenerated": sorted(changed), "unchanged": outcome["unchanged"], "locked_kept": outcome["locked_kept"], "kept_yours": outcome["kept_yours"],
            "slots": [s for s in review["slots"] if s["index"] in changed], "approved": review["approved"], "total": review["total"], "swapped": review["swapped"],
            "event_ids": {str(e["slot"]["index"]): e["id"] for e in events} if written >= 0 else {}}


class ReviewReasonRequest(BaseModel):
    slot_index: int
    reasons: list[str]          # codes from GET /post/learning/reason-codes
    note: str | None = None     # optional, at most 280 characters
    explains: str | None = None  # the change's event id (event_id from the choice route, event_ids from regenerate); default: the shot's latest change


@app.post("/post/jobs/{job_id}/edit-review/reason")
async def post_job_edit_review_reason(job_id: int, body: ReviewReasonRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Why Josh changed a shot (optional chips after a swap, nudge or regeneration). Logged as a learning event that names the change; "Client asked for it" takes
    that change out of his taste evidence. The plan itself is not changed."""
    from app import post_learning_events as le
    from app.post_edit_plan import edit_dir
    from app.post_review import ReviewError, reason_event
    async with _EDIT_REVIEW_LOCK:
        job, plan, _clips, postgres_conn = await _review_context(job_id, request)
        try:
            event = await on_drive(reason_event, edit_dir(job), job_id, plan, body.slot_index, body.reasons, body.note, body.explains)
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        written = await on_drive(le.record_for_job, edit_dir(job), [event], writing=True)
    await record_tool_call("post_job_edit_review_reason_ui", {"job_id": job_id, "slot": body.slot_index, "reasons": body.reasons}, "ok" if written >= 0 else "not recorded", postgres_conn)
    if written < 0:
        raise HTTPException(status_code=500, detail="The reason couldn't be saved (the job's drive may be unavailable).")
    return {"recorded": True, "taste_signal": event["taste_signal"], "explains": event["context"]["explains_outcome"]}


@app.get("/post/learning/reason-codes")
async def post_learning_reason_codes(_: None = Depends(verify_token)) -> dict:
    """The reasons the review page offers after a change, with their labels. 'client_request' never counts as Josh's taste."""
    from app import post_learning_events as le
    return {"reasons": [{"code": k, "label": v, "taste": k not in le.NOT_TASTE_REASONS} for k, v in le.REASON_CODES.items()]}


@app.get("/post/jobs/{job_id}/learning-events")
async def post_job_learning_events(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """What the job's learning file holds: counts by category, confidence, outcome and reason, and per kind of moment how often the planned one was kept.
    Read-only; nothing here changes a plan (a learned ordering must pass the adoption gate first)."""
    from app import post_learning_events as le
    from app.post_edit_plan import edit_dir
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    events = await on_drive(le.load_events, edit_dir(job) / le.EVENTS_FILE)
    return {"summary": le.summarize(events), "reasons": le.reason_counts(events), "kind_evidence": le.kind_evidence(events),
            "proposed_adjustments": le.ranking_adjustments(events), "note": "Counting only. Nothing here changes a plan until it passes the held-out adoption gate."}


# ---------------------------------------------------------------------------------------------------- variants (post_variants.py)
@app.get("/post/style-library")
async def post_style_library_route(_: None = Depends(verify_token)) -> dict:
    """The Editing Style Library: every direction, what is measured and what is guidance, whether it can be built as a variant, and what it executes versus only proposes."""
    from app import post_style_library as lib
    from app.post_variants import DEFAULT_DIRECTIONS, MAX_VARIANTS, MIN_VARIANTS
    return {"styles": lib.list_styles(), "default_directions": list(DEFAULT_DIRECTIONS), "min_variants": MIN_VARIANTS, "max_variants": MAX_VARIANTS}


class EditVariantsRequest(BaseModel):
    count: int = 3                         # 2 to 4
    styles: list[str] | None = None        # library slugs (or 'hybrid:a+b:NN'); default: the first `count` default directions
    target_seconds: float | None = None    # default: your usual length
    music_path: str | None = None          # default: the newest track in the job's music folder
    music_in_seconds: float | None = None  # default: the stretch of the song with the most strong hits
    seed: int = 7
    quick: bool = True                     # plan from the clips already read (cached); false reads any clip not read yet first


@app.post("/post/jobs/{job_id}/edit-variants")
async def post_job_edit_variants(job_id: int, body: EditVariantsRequest, _: None = Depends(verify_token)) -> dict:
    """Plans 2-4 genuinely different edits of the job from ONE analysis (same song window, length and clips; no Claude API call) and saves them beside the plan with
    a comparison. The job's current plan is not touched until one is chosen (POST .../edit-variants/use). A slow route (song analysis) -- manages its own connection."""
    from app.post_variants import VariantError, plan_variants_for_job
    async with _pooled_postgres_conn() as postgres_conn:
        try:
            summary = await plan_variants_for_job(job_id, count=body.count, styles=body.styles, target_seconds=body.target_seconds, music_path=body.music_path,
                                                  music_in_seconds=body.music_in_seconds, seed=body.seed, quick=body.quick, postgres_conn=postgres_conn)
        except VariantError as exc:
            raise HTTPException(status_code=404 if str(exc).startswith("No POST job") else 400, detail=str(exc))
        await record_tool_call("post_job_edit_variants_ui", {"job_id": job_id, "set_id": summary["set_id"], "styles": [v["style"] for v in summary["variants"]]}, "ok", postgres_conn)
    return summary


@app.get("/post/jobs/{job_id}/edit-variants")
async def post_job_edit_variants_list(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """The job's saved variant sets, newest first, with the newest set's full comparison."""
    from app.post_edit_plan import edit_dir
    from app.post_variants import list_sets, load_set
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    sets = await on_drive(list_sets, edit_dir(job))
    latest = await on_drive(load_set, edit_dir(job), sets[0]["set_id"]) if sets else None
    return {"job": {"id": job["id"], "shoot_name": job["shoot_name"]}, "sets": sets, "latest": latest}


@app.get("/post/jobs/{job_id}/edit-variants/{set_id}")
async def post_job_edit_variants_set(job_id: int, set_id: str, request: Request, _: None = Depends(verify_token)) -> dict:
    """One saved variant set: every variant's direction, measured shape, what it executes and only proposes, and how alike the variants are."""
    from app.post_edit_plan import edit_dir
    from app.post_variants import VariantError, load_set
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:
        return await on_drive(load_set, edit_dir(job), set_id)
    except VariantError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/post/jobs/{job_id}/edit-variants/{set_id}/{index}")
async def post_job_edit_variants_one(job_id: int, set_id: str, index: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """One variant as a complete plan (the same shape the plugin builds from)."""
    from app.post_edit_plan import edit_dir
    from app.post_variants import VariantError, load_variant
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:
        return await on_drive(load_variant, edit_dir(job), set_id, index)
    except VariantError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class UseVariantRequest(BaseModel):
    set_id: str
    index: int


def _use_variant_and_log(edit_dir_: Path, job_id: int, set_id: str, index: int) -> dict:
    from app import post_learning_events as le
    from app.post_variants import load_set, use_variant
    summary = load_set(edit_dir_, set_id)
    plan = use_variant(edit_dir_, set_id, index)
    offered = [v["style"] for v in summary.get("variants", [])]
    le.record_for_job(edit_dir_, [le.make_event(category="explicit_feedback", confidence="confirmed", outcome="chosen", source="variants_page", job_id=job_id,
                                                ts=le.now_precise(), context={"set_id": set_id, "index": index, "chosen": plan["variant"]["style"], "offered": offered})])
    return plan


@app.post("/post/jobs/{job_id}/edit-variants/use")
async def post_job_edit_variants_use(job_id: int, body: UseVariantRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Makes one variant the job's plan (what Build My Edit builds). The plan it replaces is archived first (Plan history lists it; Restore brings it back).
    Logged as a learning event (which direction he chose, from which)."""
    from app.post_edit_plan import edit_dir, load_job_clips
    from app.post_variants import VariantError, load_variant, validate_plan
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None   # a fast route: the request's own connection
    job = await get_post_job(job_id, postgres_conn)
    clips = await load_job_clips(job_id, postgres_conn) if job is not None else []
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    try:   # checked before it replaces the plan: its clips must still be the job's, inside their length, and on the drive
        candidate = await on_drive(load_variant, edit_dir(job), body.set_id, body.index)
    except VariantError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    existing = await on_drive(lambda: {c["path"] for c in clips if c.get("path") and Path(c["path"]).exists()}, timeout=60.0)
    problems = validate_plan(candidate, clips, existing)
    if problems:
        raise HTTPException(status_code=400, detail="This variant can't be used as it stands, so your current plan was left alone: " + " ".join(problems[:3]))
    async with _EDIT_REVIEW_LOCK:
        try:
            plan = await on_drive(_use_variant_and_log, edit_dir(job), job_id, body.set_id, body.index, timeout=30.0, writing=True)
        except VariantError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
    await record_tool_call("post_job_edit_variants_use_ui", {"job_id": job_id, "set_id": body.set_id, "index": body.index}, "ok", postgres_conn)
    return {"chosen": plan["variant"]["name"], "style": plan["style"], "shots": len(plan["shots"]), "seconds": plan.get("duration_seconds")}


@app.get("/post/jobs/{job_id}/edit-preview/file")
async def post_job_edit_preview_file(job_id: int, request: Request, _: None = Depends(verify_token)) -> FileResponse:
    """The last rendered preview video (see POST /edit-preview)."""
    from app.post_edit_plan import edit_dir
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    path = edit_dir(job) / "edit_preview.mp4"
    if not await on_drive(path.exists):
        raise HTTPException(status_code=404, detail="No preview rendered yet.")
    return FileResponse(path, media_type="video/mp4")


@app.get("/post/jobs/{job_id}/edit-options")
async def post_job_edit_options(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """What the planning screen offers for this job: styles, songs in its music folder, its clips (with what each
    shows when known), the logo that would be used, and the saved plan with its review/accent/preview state."""
    from app.post_edit_plan import edit_options
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    return await edit_options(job, postgres_conn)


def _save_thumbnail(out: Path, jpeg: bytes) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    tmp.write_bytes(jpeg)
    tmp.replace(out)


_THUMB_LIMIT = asyncio.Semaphore(3)  # a screen of thumbnails is requested at once; don't run a dozen ffmpegs together


@app.get("/post/jobs/{job_id}/clips/{file_id}/thumb")
async def post_job_clip_thumb(job_id: int, file_id: int, request: Request, _: None = Depends(verify_token)) -> FileResponse:
    """A small JPEG of one of the job's clips (a frame from ~40% in), made once and cached next to the edit plans.
    The source file comes from the job's own records, never from the request."""
    from app.post_edit_plan import edit_dir
    from app.post_media import _extract_still
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    out = edit_dir(job) / "thumbs" / f"{file_id}.jpg"
    if await on_drive(out.exists):
        return FileResponse(out, media_type="image/jpeg")
    row = next((f for f in await list_post_job_files(job_id, postgres_conn) if f["id"] == file_id), None)
    if row is None or not await on_drive(Path(row["destination_path"]).exists):
        raise HTTPException(status_code=404, detail=f"File {file_id} isn't available on job {job_id}")
    meta = next((m for m in await list_post_job_file_metadata(job_id, postgres_conn) if m["file_id"] == file_id), None)
    duration = float((meta or {}).get("duration_seconds") or 0)
    jpeg = None
    for at in ([max(0.0, min(duration * 0.4, duration - 0.15))] if duration else []) + [0.5, 0.0]:
        jpeg = await _extract_still(row["destination_path"], at, _THUMB_LIMIT)
        if jpeg:
            break
    if not jpeg:
        raise HTTPException(status_code=500, detail="Couldn't make a thumbnail for that clip.")
    await on_drive(_save_thumbnail, out, jpeg, writing=True)
    return FileResponse(out, media_type="image/jpeg")


class FindMomentsRequest(BaseModel):
    max_clips: int | None = None  # spend cap: send at most this many clips (the screen passes the number its estimate showed)


@app.get("/post/jobs/{job_id}/shot-roles")
async def post_job_shot_roles_status(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Whether this shoot's described moments have been sorted into shot roles (place, people, details, movement, main moment: the
    sections of the Rabit Haus recap), whether that still covers every described moment, and what sorting would cost. No Claude call."""
    from app.post_edit_plan import edit_dir
    from app.post_roles import status
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    return await on_drive(status, edit_dir(job))


@app.post("/post/jobs/{job_id}/shot-roles")
async def post_job_sort_shot_roles(job_id: int, _: None = Depends(verify_token)) -> dict:
    """Sorts every described moment of the shoot into a shot role with ONE text-only Claude call (no frames; about 6 cents for 78 clips).
    Spends real API credits, so it's only ever started by Josh's click on the variants page; never Frank-reachable. Replaces any earlier sorting."""
    from anthropic import AsyncAnthropic
    from app.post_edit_plan import edit_dir
    from app.post_roles import RolesError, sort_roles, status
    from app.post_shot_composition import VisionUnavailableError
    api_key = _require_api_key()
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    from app.post_moments import load_moments
    folder = edit_dir(job)
    moments = await on_drive(load_moments, folder)   # the drive is read off the event loop (a hung drive must not freeze the app)
    try:
        record = await sort_roles(AsyncAnthropic(api_key=api_key), folder, job_id=job_id, moments=moments)
    except VisionUnavailableError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except RolesError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_job_sort_shot_roles_ui", {"job_id": job_id, "moments": record["moments_sorted"], "usd": record["usd"]}, "ok", postgres_conn)
    return {"sorted": record["moments_sorted"], "missing": len(record["missing"]), "usd": record["usd"], "note": record["note"],
            "status": await on_drive(status, folder)}


class EditChatRequest(BaseModel):
    text: str


class EditChatRunRequest(BaseModel):
    card_id: str


_EDIT_CHAT_CARDS: dict[str, dict] = {}   # cards shown to Josh in this process, by id: a run starts only from a card the backend itself made


async def _edit_chat_card(request_: dict, styles: list[dict]) -> dict:
    """The card for an understood request: the shoot's describe status, its song, the shot-roles status for a sectioned style, and the costed steps."""
    from app.post_chat_edit import build_card, resolve_song
    from app.post_edit_plan import describe_status, edit_dir, list_music_files, load_job_clips, split_rejected
    from app.post_roles import status as roles_status
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(request_["job_id"], postgres_conn)
        clips = await load_job_clips(request_["job_id"], postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {request_['job_id']}")
    style = next(s for s in styles if s["slug"] == request_["style"])

    def read() -> tuple:
        kept = split_rejected(clips, job)[0]
        return describe_status(job, kept), list_music_files(job), (roles_status(edit_dir(job)) if style["sections"] else None)
    describe, songs, roles = await on_drive(read, timeout=60.0)
    return build_card(request=request_, job=job, style=style, song=resolve_song(songs, request_.get("song")), describe=describe, roles=roles)


@app.post("/post/edit-chat/understand")
async def post_edit_chat_understand(body: EditChatRequest, _: None = Depends(verify_token)) -> dict:
    """Describe an edit, step 1 (reel autopilot phase 6a): one Haiku call turns Josh's sentence into a request (shoot, style, song, length, cap), then the
    card says what doing it takes and costs. Nothing is spent beyond that call until he presses Go. Desktop-only, never reachable from Frank."""
    return await _understand_edit_text(body.text)


async def _understand_edit_text(text: str) -> dict:
    """Shared by the Mac's box and the phone relay (the Mac's relay loop calls it for a sentence typed on the phone). Raises HTTPException with a plain message."""
    from anthropic import AsyncAnthropic
    from app.post_chat_edit import CHAT_MODEL, ChatEditError, style_choices, understand
    from app.post_edit_plan import _style_card, edit_dir
    from app.post_moments import record_usage, usd
    from app.post_shot_composition import VisionUnavailableError
    from app.post_style import available_styles
    from app.post_style_library import list_styles
    api_key = _require_api_key()
    async with _pooled_postgres_conn() as postgres_conn:
        jobs = [j for j in await list_post_jobs(None, postgres_conn) if j.get("media_analyzed_at")]
    styles = style_choices([_style_card(r) for r in available_styles()], list_styles())
    try:
        request_ = await understand(AsyncAnthropic(api_key=api_key), text, jobs, styles)
    except VisionUnavailableError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except ChatEditError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    spent, _basis = usd(CHAT_MODEL, request_["usage"]["in"], request_["usage"]["out"])
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_edit_chat_understand_ui", {"job_id": request_["job_id"], "style": request_["style"], "usd": spent}, "ok", postgres_conn)
    need = [w for w, missing in (("which shoot", request_["job_id"] is None), ("which style", request_["style"] is None)) if missing]
    if need:
        return {"request": request_, "card": None, "understand_usd": spent,
                "message": f"I couldn't tell {' or '.join(need)}. " + (request_.get("unclear") or "Name it in your sentence and try again.")}
    card = await _edit_chat_card(request_, styles)
    import time as _time
    card["id"] = f"{int(_time.time() * 1000)}"
    card["understand_usd"] = spent
    _EDIT_CHAT_CARDS.clear()
    _EDIT_CHAT_CARDS[card["id"]] = card
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(request_["job_id"], postgres_conn)
    if job is not None:
        try:
            await on_drive(record_usage, edit_dir(job), job_id=job["id"], operation="describe_an_edit", model=CHAT_MODEL,
                           usage=request_["usage"], extra={"text": text[:200]}, writing=True)
        except Exception as exc:   # the ledger must never block the card
            print(f"[edit-chat] couldn't record usage: {type(exc).__name__}")
    return {"request": request_, "card": card, "understand_usd": spent, "message": None}


@app.post("/post/edit-chat/run")
async def post_edit_chat_run(body: EditChatRunRequest, _: None = Depends(verify_token)) -> dict:
    """Describe an edit, step 2: Josh pressed Go on a card. Runs its steps in the background, never past the card's cap; poll GET /post/edit-chat/run."""
    return await _start_edit_chat_run(body.card_id)


async def _start_edit_chat_run(card_id: str) -> dict:
    """Shared by the Mac's box and the phone relay. Raises HTTPException with a plain message."""
    from anthropic import AsyncAnthropic
    from app import post_chat_edit as chat
    card = _EDIT_CHAT_CARDS.get(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="That card has expired. Describe the edit again.")
    if not card["ready"]:
        raise HTTPException(status_code=400, detail="This card can't run as it stands: " + (" ".join(card["warnings"]) or "it's over your cap."))
    client = AsyncAnthropic(api_key=_require_api_key())
    job_id = card["job"]["id"]

    async def job_now() -> dict:
        async with _pooled_postgres_conn() as postgres_conn:
            job = await get_post_job(job_id, postgres_conn)
        if job is None:
            raise chat.ChatEditError(f"Shoot #{job_id} is gone.")
        return job

    async def describe_step(step: dict, card_: dict) -> dict:
        from app import post_moments
        from app.post_edit_plan import edit_dir, load_job_clips, split_rejected
        job = await job_now()
        async with _pooled_postgres_conn() as postgres_conn:
            clips = await load_job_clips(job_id, postgres_conn)
        clips = (await on_drive(split_rejected, clips, job, timeout=30.0))[0]
        await post_moments.check_credit(client, DESCRIBE_MODEL)
        post_moments.start_run(job_id, client, DESCRIBE_MODEL, clips, edit_dir(job), max_calls=step["clips"], planned_total=step["clips"])
        await post_moments._RUNS[job_id]["task"]
        state = post_moments.run_state(job_id) or {}
        used = state.get("usage") or {}
        spent, _b = post_moments.usd(DESCRIBE_MODEL, int(used.get("in", 0)), int(used.get("out", 0)))
        if state.get("state") != "done":
            raise chat.ChatEditError(state.get("message") or "Describing the clips stopped.")
        return {"usd": spent, "note": state.get("message")}

    async def sort_step(step: dict, card_: dict) -> dict:
        from app.post_edit_plan import edit_dir
        from app.post_moments import load_moments
        from app.post_roles import sort_roles
        job = await job_now()
        moments = await on_drive(load_moments, edit_dir(job))
        record = await sort_roles(client, edit_dir(job), job_id=job_id, moments=moments)
        return {"usd": record["usd"], "note": f"Sorted {record['moments_sorted']} moments."}

    async def plan_step(step: dict, card_: dict) -> dict:
        from app.post_edit_plan import EditPlanError, edit_dir, load_job_clips, plan_for_job
        song = (card_.get("song") or {}).get("path")
        review = f"/static/edit_review.html?job={job_id}"
        if card_["style"]["kind"] == "reference":
            async with _pooled_postgres_conn() as postgres_conn:
                try:
                    plan = await plan_for_job(job_id, style=[card_["style"]["slug"]], music_path=song, target_seconds=card_.get("seconds"), postgres_conn=postgres_conn)
                except EditPlanError as exc:
                    raise chat.ChatEditError(str(exc)) from exc
            return {"usd": 0.0, "note": f"{plan['checks']['shot_count']} shots.",
                    "result": {"shots": plan["checks"]["shot_count"], "seconds": plan.get("duration_seconds"), "style": card_["style"]["name"], "review_path": review}}
        from app.post_variants import VariantError, load_variant, plan_variants_for_job, validate_plan
        companion = "music-led-montage" if card_["style"]["slug"] != "music-led-montage" else "event-highlights"
        async with _pooled_postgres_conn() as postgres_conn:
            try:
                summary = await plan_variants_for_job(job_id, count=2, styles=[card_["style"]["slug"], companion], target_seconds=card_.get("seconds"),
                                                      music_path=song, postgres_conn=postgres_conn)
            except VariantError as exc:
                raise chat.ChatEditError(str(exc)) from exc
            job = await get_post_job(job_id, postgres_conn)
            clips = await load_job_clips(job_id, postgres_conn)
        candidate = await on_drive(load_variant, edit_dir(job), summary["set_id"], 1)
        existing = await on_drive(lambda: {c["path"] for c in clips if c.get("path") and Path(c["path"]).exists()}, timeout=60.0)
        problems = validate_plan(candidate, clips, existing)
        if problems:
            raise chat.ChatEditError("The plan came out unusable, so your current plan was left alone: " + " ".join(problems[:3]))
        async with _EDIT_REVIEW_LOCK:
            plan = await on_drive(_use_variant_and_log, edit_dir(job), job_id, summary["set_id"], 1, timeout=30.0, writing=True)
        sections = plan.get("checks", {}).get("section_role_matches")
        return {"usd": 0.0, "note": f"{len(plan['shots'])} shots" + (f", {round(100 * sections)}% in their section" if sections is not None else "") + ".",
                "result": {"shots": len(plan["shots"]), "seconds": plan.get("duration_seconds"), "style": card_["style"]["name"], "review_path": review,
                           "variant_set": summary["set_id"], "blur_moves": len(((plan.get("finishing") or {}).get("transitions")) or [])}}

    try:
        state = chat.start(card, {"describe": describe_step, "sort_roles": sort_step, "plan": plan_step})
    except chat.ChatEditError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_edit_chat_run_ui", {"job_id": job_id, "style": card["style"]["slug"], "cap": card["usd_cap"], "estimate": card["usd_total"]}, "started", postgres_conn)
    return {"run": state}


class EditChatRelayRequest(BaseModel):
    text: str


@contextlib.asynccontextmanager
async def _relay_db():
    """The relay's database: ALWAYS the shared one when the app runs on Postgres. A request that arrives before the pool exists (the cloud server waking up)
    gets a plain 503 instead of falling back to this server's own SQLite file -- found live 2026-11-18: the phone's first sentence went into the cloud
    server's local file, where the Mac can never see it, so the phone showed "Mac offline" for good. Only a backend running on SQLite uses SQLite."""
    if DATA_BACKEND != "postgres":
        yield None
        return
    pool = getattr(app.state, "postgres_pool", None)
    if pool is None:
        raise HTTPException(status_code=503, detail="The cloud database isn't ready yet (the server is starting). Try again in a moment.")
    async with pool.connection() as conn:
        yield conn


@app.get("/post/edit-chat/relay")
async def post_edit_chat_relay_latest(request: Request, _: None = Depends(verify_token)) -> dict:
    """Describe an edit from the phone (phase 6b): the newest request and whether the Mac is online to act on it. Served by the cloud and the Mac alike."""
    from app.post_chat_relay import latest
    async with _relay_db() as conn:
        return await latest(conn)


@app.post("/post/edit-chat/relay")
async def post_edit_chat_relay_submit(body: EditChatRelayRequest, request: Request, _: None = Depends(verify_token)) -> dict:
    """Leaves a sentence for the Mac to understand. Spends nothing here: the Mac makes the one Haiku call when it picks it up."""
    from app.post_chat_relay import latest, submit
    async with _relay_db() as conn:
        try:
            req = await submit(body.text, conn)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await record_tool_call("post_edit_chat_relay_submit_ui", {"request_id": req["id"]}, "ok", conn)
        return {"request": req, "mac_online": (await latest(conn))["mac_online"]}


@app.post("/post/edit-chat/relay/{request_id}/go")
async def post_edit_chat_relay_go(request_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Josh pressed Go on the phone: the Mac starts the card's steps on its next pass (never past the card's cap)."""
    from app.post_chat_relay import press_go
    async with _relay_db() as conn:
        try:
            req = await press_go(request_id, conn)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await record_tool_call("post_edit_chat_relay_go_ui", {"request_id": request_id, "cap": (req.get("card") or {}).get("usd_cap")}, "ok", conn)
        return {"request": req}


@app.post("/post/edit-chat/relay/{request_id}/cancel")
async def post_edit_chat_relay_cancel(request_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    from app.post_chat_relay import cancel
    try:
        async with _relay_db() as conn:
            return {"request": await cancel(request_id, conn)}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


RELAY_POLL_SECONDS = 3.0


async def _edit_chat_relay_pass(conn, state: dict) -> None:
    """One pass of the Mac's side of the phone relay: beat, drop stale sentences, follow the run it started, understand a new sentence, start a Go."""
    from app import post_chat_relay as relay
    from app.post_chat_edit import run_state
    await relay.heartbeat(conn)
    await relay.expire_stale(conn)
    if state.get("running_id") is not None:
        run = run_state()
        if run is not None:
            finished = run["state"] != "running"
            await relay.update(state["running_id"], conn, run=run, status=(run["state"] if finished else None), message=run.get("message"))
            if finished:
                state["running_id"] = None
    req = await relay.claim("new", "understanding", conn)
    if req is not None:
        try:
            out = await _understand_edit_text(req["text"])
            if out.get("card"):
                await relay.update(req["id"], conn, status="understood", card=out["card"], message=None)
            else:
                await relay.update(req["id"], conn, status="unclear", message=out.get("message") or "I couldn't tell what you meant.")
        except HTTPException as exc:
            await relay.update(req["id"], conn, status="failed", message=str(exc.detail))
    if state.get("running_id") is None:
        req = await relay.claim("go", "starting", conn)
        if req is not None:
            try:
                await _start_edit_chat_run(str((req.get("card") or {}).get("id")))
                state["running_id"] = req["id"]
                await relay.update(req["id"], conn, status="running", run=run_state())
            except HTTPException as exc:
                detail = str(exc.detail)
                if exc.status_code == 404:
                    detail = "That card expired on the Mac (it restarted, or a newer edit was described there). Describe it again."
                await relay.update(req["id"], conn, status="failed", message=detail)


MAC_ACTIONS_POLL_SECONDS = 2.0


async def _mac_actions_loop(app: FastAPI) -> None:
    """Mac-only: runs what Frank queued from the phone (mac_tools.py) and beats so the phone knows the Mac is on. Makes its tables once, so the very
    first phone request already sees the Mac online."""
    from app import mac_actions
    from app.mac_tools import relay_pass
    made = False
    while True:
        try:
            async with _pooled_postgres_conn() as conn:
                if not made:
                    await mac_actions.ensure_tables(conn)
                    made = True
                ran = await relay_pass(conn)
            await asyncio.sleep(0.2 if ran else MAC_ACTIONS_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:   # a failed pass (network, database) never stops the loop
            print(f"[mac relay] pass failed: {type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(10)


async def _edit_chat_relay_loop(app: FastAPI) -> None:
    """Mac-only: picks up sentences typed on the phone, every few seconds. Waits quietly until the phone has sent one (the tables are made then)."""
    from app.post_chat_relay import tables_exist
    state: dict = {"running_id": None}
    while True:
        try:
            async with _pooled_postgres_conn() as conn:
                if await tables_exist(conn):
                    await _edit_chat_relay_pass(conn, state)
                    await asyncio.sleep(RELAY_POLL_SECONDS)
                    continue
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception as exc:   # a pass that fails (network, database) never stops the loop
            print(f"[edit-chat relay] pass failed: {type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(10)


@app.get("/post/edit-chat/run")
async def post_edit_chat_run_state(_: None = Depends(verify_token)) -> dict:
    """The state of the current Describe-an-edit run (in memory; cheap to poll)."""
    from app.post_chat_edit import run_state
    return {"run": run_state()}


@app.get("/post/jobs/{job_id}/moments-status")
async def post_job_moments_status(job_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """How many of the job's clips have a description (what the clip shows + its best moments), what describing the rest
    would cost at most, and the state of a run in progress. No Claude call."""
    from app.post_edit_plan import describe_status, load_job_clips, split_rejected
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    job = await get_post_job(job_id, postgres_conn)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
    clips = (await on_drive(split_rejected, await load_job_clips(job_id, postgres_conn), job, timeout=30.0))[0]
    return await on_drive(describe_status, job, clips)


@app.get("/post/jobs/{job_id}/find-moments/run")
async def post_job_find_moments_run(job_id: int, _: None = Depends(verify_token)) -> dict:
    """Just the state of a describe run (in memory: no database, no disk), cheap enough to poll every couple of seconds."""
    from app.post_moments import run_state
    return {"run": run_state(job_id)}


@app.post("/post/jobs/{job_id}/find-moments")
async def post_job_find_moments(job_id: int, body: FindMomentsRequest, _: None = Depends(verify_token)) -> dict:
    """Describes the job's undescribed clips with Claude (frames every 0.5-1 s, one call per clip) IN THE BACKGROUND and
    returns at once; poll /moments-status. This spends real API credits, so: the balance is checked first with a
    one-token call, at most `max_clips` clips are sent, finished clips are kept if it stops, and it can be cancelled.
    Desktop-triggered only, never Frank-reachable."""
    from anthropic import AsyncAnthropic
    from app.post_edit_plan import edit_dir, load_job_clips, split_rejected
    from app.post_moments import MomentsError, check_credit, estimate_cost, load_moments, missing_clips, start_run
    from app.post_shot_composition import VisionUnavailableError
    api_key = _require_api_key()
    async with _pooled_postgres_conn() as postgres_conn:
        job = await get_post_job(job_id, postgres_conn)
        if job is None:
            raise HTTPException(status_code=404, detail=f"No POST job with id {job_id}")
        if not job.get("media_analyzed_at"):
            raise HTTPException(status_code=400, detail=f"Job #{job_id} needs Analyze Media run first.")
        clips = await load_job_clips(job_id, postgres_conn)
    clips = (await on_drive(split_rejected, clips, job, timeout=30.0))[0]   # no point paying to describe a clip he has rejected
    folder = edit_dir(job)
    missing = missing_clips(clips, await on_drive(load_moments, folder))
    if not missing:
        return {"started": False, "message": "Every clip already has a description.", "estimate": estimate_cost(0), "run": None}
    count = len(missing) if body.max_clips is None else min(len(missing), body.max_clips)
    if count <= 0:
        raise HTTPException(status_code=400, detail="max_clips must be at least 1.")
    client = AsyncAnthropic(api_key=api_key)
    try:
        await check_credit(client, DESCRIBE_MODEL)
    except VisionUnavailableError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except MomentsError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    try:
        run = start_run(job_id, client, DESCRIBE_MODEL, clips, folder, max_calls=count, planned_total=count)
    except MomentsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    async with _pooled_postgres_conn() as postgres_conn:
        await record_tool_call("post_job_find_moments_ui", {"job_id": job_id, "clips": count}, "started", postgres_conn)
    return {"started": True, "run": run, "estimate": estimate_cost(count, DESCRIBE_MODEL)}


@app.post("/post/jobs/{job_id}/find-moments/cancel")
async def post_job_find_moments_cancel(job_id: int, _: None = Depends(verify_token)) -> dict:
    """Stops sending new clips (calls already in flight finish). Clips already described are kept."""
    from app.post_moments import request_cancel
    return {"run": request_cancel(job_id)}


class TranscriptSubmitRequest(BaseModel):
    transcript_json: dict
    language: str | None = None


@app.post("/post/jobs/{job_id}/files/{file_id}/transcript")
async def post_job_file_transcript_create(
    job_id: int, file_id: int, body: TranscriptSubmitRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    """Phase 6 -- the plugin's own real transcription result (Premiere's
    native, on-device Transcript API -- see post_transcripts.py's own
    docstring), reported back after a successful
    transcribeClipProjectItem() + exportToJSON() call. Never re-
    transcribes or second-guesses Premiere's real output -- only
    summarizes and reformats it (SRT)."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    files = await list_post_job_files(job_id, postgres_conn)
    file_row = next((f for f in files if f["id"] == file_id), None)
    if file_row is None:
        raise HTTPException(status_code=404, detail=f"No file with id {file_id} on job {job_id}")

    summary = summarize_transcript(body.transcript_json)
    srt_content = generate_srt(body.transcript_json)
    # Placed next to the source clip in _INGESTED/, matching filename --
    # the simplest, most conventional caption-file placement, no new
    # profile-folder-template change needed.
    srt_path = str(Path(file_row["destination_path"]).with_suffix(".srt"))
    try:
        await on_drive(Path(srt_path).write_text, srt_content, writing=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Couldn't write .srt file: {exc}")

    transcript_id = await create_or_replace_post_job_file_transcript(
        file_id, summary["language"] or body.language, json.dumps(body.transcript_json),
        summary["word_count"], summary["speaker_count"], summary["has_profanity"], summary["has_filler_words"],
        srt_path, postgres_conn,
    )
    await record_tool_call("post_job_transcript_create_ui", {"job_id": job_id, "file_id": file_id}, "ok", postgres_conn)
    return {"id": transcript_id, "summary": summary, "srt_path": srt_path}


@app.get("/post/jobs/{job_id}/files/{file_id}/transcript")
async def post_job_file_transcript_get(job_id: int, file_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    row = await get_post_job_file_transcript(file_id, postgres_conn)
    if row is None:
        raise HTTPException(status_code=404, detail="No transcript stored for this file yet.")
    transcript_json = json.loads(row["transcript_json"])
    return {**row, "transcript_json": transcript_json, "readable_text": format_readable_transcript(transcript_json)}


@app.get("/post/jobs/{job_id}/files/{file_id}/smart-selects")
async def post_job_file_smart_selects_get(job_id: int, file_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 8a -- real, deterministic candidate soundbites derived
    from the file's already-stored real transcript (clean, complete
    sentences with no profanity/filler tags). Never generates anything
    new -- 404s with the same message the transcript route already uses
    if nothing's been transcribed yet."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    row = await get_post_job_file_transcript(file_id, postgres_conn)
    if row is None:
        raise HTTPException(status_code=404, detail="No transcript stored for this file yet.")
    transcript_json = json.loads(row["transcript_json"])
    return {"candidates": find_smart_select_candidates(transcript_json)}


@app.get("/post/jobs/{job_id}/files/{file_id}/highlights")
async def post_job_file_highlights_get(job_id: int, file_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    """Phase 9 -- the non-dialogue counterpart to /smart-selects. Reads
    back the real, already-computed candidates from Detect Highlights
    (run_highlight_detection); never re-derives anything here. 404s
    unless a 'complete' row exists for this file."""
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    row = await get_post_job_file_highlights(file_id, postgres_conn)
    if row is None:
        raise HTTPException(status_code=404, detail="No highlight analysis stored for this file yet.")
    return {"candidates": json.loads(row["candidates_json"])}


@app.post("/post/jobs/{job_id}/files/{file_id}/visual-analysis")
async def post_job_file_visual_analysis_create(job_id: int, file_id: int, _: None = Depends(verify_token)) -> dict:
    """Phase 8b -- a real Claude vision call, so this manages its own
    short-lived pooled connection checkouts rather than holding one
    through the slow API call, same discipline as every other real
    Claude-calling route in this app (e.g. ventures_validate). Desktop-
    only trigger by convention (real API cost per run), never Frank-
    reachable -- no tool exists for this anywhere in post_tools.py."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY not set.")
    async with _pooled_postgres_conn() as postgres_conn:
        files = await list_post_job_files(job_id, postgres_conn)
        file_row = next((f for f in files if f["id"] == file_id), None)
        if file_row is None:
            raise HTTPException(status_code=404, detail=f"No file with id {file_id} on job {job_id}")
        metadata_by_file_id = {m["file_id"]: m for m in await list_post_job_file_metadata(job_id, postgres_conn)}
    meta = metadata_by_file_id.get(file_id) or {}

    frame_paths = await extract_representative_frames(file_row["destination_path"], meta.get("duration_seconds"))
    if not frame_paths:
        raise HTTPException(status_code=500, detail="Couldn't extract any real frames from this file.")
    try:
        image_blocks = [
            build_content_block("image/jpeg", Path(p).name, Path(p).read_bytes()) for p in frame_paths
        ]
        client = AsyncAnthropic(api_key=api_key)
        analysis_text = await analyze_frames(client, image_blocks, file_row["relative_path"])
    finally:
        for p in frame_paths:
            try:
                Path(p).unlink()
            except OSError:
                pass

    async with _pooled_postgres_conn() as postgres_conn:
        analysis_id = await create_or_replace_post_job_file_visual_analysis(
            file_id, analysis_text, len(frame_paths), postgres_conn,
        )
        await record_tool_call("post_job_visual_analysis_create_ui", {"job_id": job_id, "file_id": file_id}, "ok", postgres_conn)
    return {"id": analysis_id, "analysis_text": analysis_text, "frame_count": len(frame_paths)}


@app.get("/post/jobs/{job_id}/files/{file_id}/visual-analysis")
async def post_job_file_visual_analysis_get(job_id: int, file_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    row = await get_post_job_file_visual_analysis(file_id, postgres_conn)
    if row is None:
        raise HTTPException(status_code=404, detail="No visual analysis stored for this file yet.")
    return row


# ---- the private journal (2026-11-07) -------------------------------------------------------------------------------------------------------
# Everything here arrives already encrypted by his iPhone or Mac, with a key only they hold (app/journal_db.py). These routes store and hand back
# sealed bytes and never see a note, a recording or a category. Not a Frank tool, not in Frank's context, not in search: keep it that way.

class JournalSetupRequest(BaseModel):
    key_check: str


def _journal_item(item_id: str) -> str:
    from app import journal_db
    if not journal_db.ITEM_ID.match(item_id or ""):
        raise HTTPException(status_code=404, detail="No such journal item.")
    return item_id


@app.get("/journal/state")
async def journal_state(_: None = Depends(verify_token)) -> dict:
    """Whether a journal exists yet, and its key's check value, so a device can tell its key is the right one."""
    from app import journal_db
    async with _pooled_postgres_conn() as conn:
        check = await journal_db.key_check(conn)
    return {"set_up": check is not None, "key_check": check}


@app.post("/journal/setup")
async def journal_setup(body: JournalSetupRequest, _: None = Depends(verify_token)) -> dict:
    """The first device records its key's check value. Another device with a different key is refused, so there's only ever one journal and one key."""
    from app import journal_db
    if not journal_db.KEY_CHECK.match(body.key_check):
        raise HTTPException(status_code=422, detail="That isn't a key check.")
    async with _pooled_postgres_conn() as conn:
        stored = await journal_db.set_key_check(body.key_check, conn)
    if stored != body.key_check:
        raise HTTPException(status_code=409, detail="You already have a journal, with a different key. Enter its recovery key to open it here.")
    return {"set_up": True}


@app.get("/journal/index")
async def journal_index(_: None = Depends(verify_token)) -> dict:
    from app import journal_db
    async with _pooled_postgres_conn() as conn:
        return {"items": await journal_db.index(conn)}


@app.get("/journal/items/{item_id}")
async def journal_get(item_id: str, _: None = Depends(verify_token)) -> Response:
    from app import journal_db
    async with _pooled_postgres_conn() as conn:
        found = await journal_db.get_item(_journal_item(item_id), conn)
    if found is None:
        raise HTTPException(status_code=404, detail="No such journal item.")
    data, version = found
    return Response(content=data, media_type="application/octet-stream", headers={"X-Journal-Version": str(version), "Cache-Control": "no-store"})


@app.put("/journal/items/{item_id}")
async def journal_put(item_id: str, request: Request, version: int = Query(..., ge=1), _: None = Depends(verify_token)) -> JSONResponse:
    """Saves a sealed item if its version is newer than the one stored. An older one gets a 409 with the version to beat."""
    from app import journal_db
    _journal_item(item_id)
    limit = journal_db.limit_of(item_id)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(status_code=413, detail="That's too big to save.")
    if not data:
        raise HTTPException(status_code=422, detail="Nothing to save.")
    async with _pooled_postgres_conn() as conn:
        saved, stored = await journal_db.put_item(item_id, bytes(data), version, conn)
    if not saved:
        return JSONResponse(status_code=409, content={"detail": "A newer copy is already saved.", "version": stored})
    return JSONResponse({"version": stored})


@app.delete("/journal/items/{item_id}")
async def journal_delete(item_id: str, version: int = Query(..., ge=1), _: None = Depends(verify_token)) -> JSONResponse:
    from app import journal_db
    _journal_item(item_id)
    async with _pooled_postgres_conn() as conn:
        deleted, stored = await journal_db.delete_item(item_id, version, conn)
    if not deleted:
        return JSONResponse(status_code=409, content={"detail": "A newer copy is already saved.", "version": stored})
    return JSONResponse({"version": stored})


@app.get("/personal/dashboard")
async def personal_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the desktop "Personal" section -- goals/habits only, see
    # app/personal_db.py's own docstring for scope. Stage 4 prep: this is
    # the one route currently wired to the dual-backend proof of concept --
    # every other route here is untouched and always reads SQLite.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await personal_dashboard_snapshot(postgres_conn)


class PersonalGoalCreate(BaseModel):
    title: str
    target_date: str | None = None
    notes: str | None = None


@app.post("/personal/goals")
async def personal_goal_create(
    body: PersonalGoalCreate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs Personal's new "+Add" goal form (2026-09-17, Editability Pass
    # 1) -- add_goal already existed as a Frank chat tool (personal_tools.py's
    # ADD_GOAL_TOOL); this is a direct UI path to the same function, not a
    # chat-mediated one, same shape as Joshx's own UI-driven writes below.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    title = await add_goal(body.title, body.target_date, body.notes, postgres_conn)
    await record_tool_call("add_goal_ui", body.model_dump(), "ok", postgres_conn)
    return {"title": title}


class PersonalHabitCreate(BaseModel):
    title: str
    cadence: str | None = None
    notes: str | None = None


@app.post("/personal/habits")
async def personal_habit_create(
    body: PersonalHabitCreate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Same reasoning as personal_goal_create above -- add_habit already
    # existed as a Frank tool (ADD_HABIT_TOOL), this is a direct UI path.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    title = await add_habit(body.title, body.cadence, body.notes, postgres_conn)
    await record_tool_call("add_habit_ui", body.model_dump(), "ok", postgres_conn)
    return {"title": title}


class PersonalGoalStatus(BaseModel):
    status: str


@app.delete("/personal/goals/{goal_id}")
async def personal_goal_remove(goal_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # The Personal screen's Remove button (2026-11-07): exactly this goal, by id, never a title match. Hidden, not wiped.
    from app.personal_db import remove_goal_by_id
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    title = await remove_goal_by_id(goal_id, postgres_conn)
    if title is None:
        raise HTTPException(status_code=404, detail="That goal isn't there any more.")
    await record_tool_call("delete_goal_ui", {"id": goal_id, "title": title}, "ok", postgres_conn)
    return {"removed": title}


@app.post("/personal/goals/{goal_id}/status")
async def personal_goal_status(goal_id: int, body: PersonalGoalStatus, request: Request, _: None = Depends(verify_token)) -> dict:
    # The Personal screen's Done / Not done button (2026-11-07). The same status Frank's update_goal_status sets.
    from app.personal_db import GOAL_STATUSES, set_goal_status_by_id
    if body.status not in GOAL_STATUSES:
        raise HTTPException(status_code=422, detail="A goal is either active or done.")
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    title = await set_goal_status_by_id(goal_id, body.status, postgres_conn)
    if title is None:
        raise HTTPException(status_code=404, detail="That goal isn't there any more.")
    await record_tool_call("update_goal_status_ui", {"id": goal_id, "title": title, "status": body.status}, "ok", postgres_conn)
    return {"title": title, "status": body.status}


@app.delete("/personal/habits/{habit_id}")
async def personal_habit_remove(habit_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # The Personal screen's Remove button (2026-11-07): exactly this habit, by id. Hidden, not wiped.
    from app.personal_db import remove_habit_by_id
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    title = await remove_habit_by_id(habit_id, postgres_conn)
    if title is None:
        raise HTTPException(status_code=404, detail="That habit isn't there any more.")
    await record_tool_call("delete_habit_ui", {"id": habit_id, "title": title}, "ok", postgres_conn)
    return {"removed": title}


@app.get("/joshx/dashboard")
async def joshx_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the desktop "Joshx" section -- Josh's independent freelance
    # creative business, completely separate from Alpha Mode Media. Phase
    # 1 scope only (clients/leads/projects) -- see app/joshx_db.py's own
    # docstring.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await joshx_dashboard_snapshot(postgres_conn)


@app.get("/joshx/analytics")
async def joshx_analytics(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the new performance-metrics tiles (2026-09-06, systems audit
    # §3) -- deliberately a separate endpoint from /joshx/dashboard, not
    # new keys on it, matching compute_performance_metrics()'s own
    # docstring on why that boundary matters.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await joshx_performance_metrics(postgres_conn)


class JoshxProjectStatusUpdate(BaseModel):
    status: str


class JoshxProjectPaymentStatusUpdate(BaseModel):
    payment_status: str


@app.patch("/joshx/projects/{project_id}/status")
async def joshx_project_status_update(
    project_id: int, body: JoshxProjectStatusUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs the Joshx detail view's status picker (2026-08-31) -- the
    # first UI-driven write in Joshx; every other Joshx write happens via
    # a Frank chat tool (see joshx_tools.py's update_joshx_project_status,
    # which stays fuzzy-name-matched and untouched by this). This one is
    # id-based (set_project_status_by_id, not the fuzzy _find_row_id
    # path) since the UI already knows the exact row id it's displaying,
    # and validated server-side against the known vocabulary -- the
    # chat-tool path trusts Frank's own judgment, this one can't.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    if body.status not in PROJECT_STATUS_VALUES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {body.status!r}")
    updated = await set_project_status_by_id(project_id, body.status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No project with id {project_id}")
    await record_tool_call(
        "update_joshx_project_status_ui", {"project_id": project_id, "status": body.status}, "ok", postgres_conn
    )
    return {"project_id": project_id, "status": body.status}


@app.patch("/joshx/projects/{project_id}/payment-status")
async def joshx_project_payment_status_update(
    project_id: int, body: JoshxProjectPaymentStatusUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    if body.payment_status not in PROJECT_PAYMENT_STATUS_VALUES:
        raise HTTPException(status_code=400, detail=f"Invalid payment_status: {body.payment_status!r}")
    updated = await set_project_payment_status_by_id(project_id, body.payment_status, postgres_conn)
    if not updated:
        raise HTTPException(status_code=404, detail=f"No project with id {project_id}")
    await record_tool_call(
        "update_joshx_project_payment_status_ui",
        {"project_id": project_id, "payment_status": body.payment_status},
        "ok",
        postgres_conn,
    )
    return {"project_id": project_id, "payment_status": body.payment_status}


class JoshxLeadConvert(BaseModel):
    project_name: str


@app.post("/joshx/leads/{lead_id}/convert-to-project")
async def joshx_lead_convert(
    lead_id: int, body: JoshxLeadConvert, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs the lead detail view's "Convert to Project" action
    # (2026-09-18, direct follow-up to leads becoming clickable) --
    # id-based, same reasoning as joshx_lead_delete below. Reuses
    # convert_lead_to_project's existing lead_id kwarg (added alongside
    # this route) rather than duplicating its field-carry-forward/
    # status-flip transaction logic.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    if not body.project_name.strip():
        raise HTTPException(status_code=400, detail="project_name is required")
    result = await convert_lead_to_project(lead_id=lead_id, project_name=body.project_name, postgres_conn=postgres_conn)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No lead with id {lead_id}")
    await record_tool_call(
        "convert_joshx_lead_to_project_ui", {"lead_id": lead_id, "project_name": body.project_name}, "ok", postgres_conn
    )
    return result


@app.delete("/joshx/leads/{lead_id}")
async def joshx_lead_delete(lead_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the LEADS section's delete action (2026-08-31) -- soft
    # delete (leads.deleted_at), same reasoning as operations_db.py's
    # delete_task: a lead becoming a real project isn't tracked as a
    # link anywhere, so nothing auto-hides it once it's booked; this is
    # the explicit "get it off my list" action for a dormant one.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_lead_by_id(lead_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No lead with id {lead_id}")
    await record_tool_call("delete_joshx_lead_ui", {"lead_id": lead_id}, "ok", postgres_conn)
    return {"lead_id": lead_id, "deleted": True}


@app.delete("/joshx/clients/{client_id}")
async def joshx_client_delete(client_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    # "Everything must be deletable if needed" (2026-08-31) -- same
    # soft-delete shape as the lead/project delete routes.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_client_by_id(client_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No client with id {client_id}")
    await record_tool_call("delete_joshx_client_ui", {"client_id": client_id}, "ok", postgres_conn)
    return {"client_id": client_id, "deleted": True}


@app.delete("/joshx/projects/{project_id}")
async def joshx_project_delete(project_id: int, request: Request, _: None = Depends(verify_token)) -> dict:
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    deleted = await delete_project_by_id(project_id, postgres_conn)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No project with id {project_id}")
    await record_tool_call("delete_joshx_project_ui", {"project_id": project_id}, "ok", postgres_conn)
    return {"project_id": project_id, "deleted": True}


@app.get("/people/dashboard")
async def people_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the "PEOPLE" section inside Personal -- Josh's real personal/
    # professional relationship network, deliberately separate from
    # Joshx/Alpha Mode Media clients. See app/people_db.py's own docstring.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await people_dashboard_snapshot(postgres_conn)


class PersonCreate(BaseModel):
    name: str
    relationship_type: str | None = None
    company: str | None = None
    email: str | None = None
    phone: str | None = None


@app.post("/people")
async def person_create(body: PersonCreate, request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs People's new "+Add" form (2026-09-17, Editability Pass 1) --
    # add_person already existed as a Frank tool (people_tools.py's
    # ADD_PERSON_TOOL) and is itself an upsert keyed on name (case-
    # insensitive) -- reused as-is, not reimplemented, since typing an
    # existing name correctly updating that person rather than
    # duplicating is already its documented, desired behavior.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    fields = body.model_dump(exclude={"name"}, exclude_none=True)
    name = await add_person(body.name, postgres_conn, **fields)
    await record_tool_call("add_person_ui", body.model_dump(), "ok", postgres_conn)
    return {"name": name}


class PersonUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    relationship_type: str | None = None
    company: str | None = None
    notes: str | None = None
    next_follow_up_date: str | None = None
    follow_up_cadence_days: int | None = None


@app.patch("/people/{person_id}")
async def person_update(
    person_id: int, body: PersonUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs People's new inline-edit fields (2026-09-17, Editability Pass
    # 1) -- id-based (update_person, not add_person's fuzzy name match)
    # since the UI already knows the exact row it's displaying, same
    # reasoning as Joshx's own id-based status/payment-status routes above.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    fields = body.model_dump(exclude_none=True)
    try:
        updated = await update_person(person_id, postgres_conn, **fields)
    except ValueError as error:
        # name is UNIQUE -- update_person already checks before writing,
        # so this means the new name collides with a different person.
        raise HTTPException(status_code=409, detail=str(error)) from error
    if not updated:
        raise HTTPException(status_code=404, detail=f"No person with id {person_id}")
    await record_tool_call("update_person_ui", {"person_id": person_id, **fields}, "ok", postgres_conn)
    return {"person_id": person_id, **fields}


@app.get("/finance/dashboard")
async def finance_dashboard(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the desktop "Finance" section -- Josh's personal investment
    # tracking, Luno automatic + four manually-logged accounts. See
    # app/finance_db.py's own docstring for scope.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    # Real gap fixed live (2026-09-11): Luno's balances used to only ever
    # reflect the once-a-day, Mac-scheduler-only snapshot -- live_finance_dashboard
    # (app/finance.py) fetches the current real balance at request time
    # instead, same freshness compute_luno_zar_value below already gives
    # prices. See its own docstring for the full incident.
    snapshot = await live_finance_dashboard(postgres_conn)
    # Real overall Luno value, computed live against Luno's own price
    # feed (2026-08-24) -- see app/finance.py's compute_luno_zar_value()
    # docstring for why this can't just be a naive sum of raw balances.
    for account in snapshot["accounts"]:
        if account["name"] == "Luno" and account["holdings"]:
            account["luno_value"] = await compute_luno_zar_value(account["holdings"])
        elif account["name"] == "Nasdaq / Markets":
            # Real-time equity/floating P&L (2026-08-24) -- Josh wanted
            # to see this live during open trades, not just once a day.
            # Real gap found live (2026-09-12): the plain local-file read
            # only ever worked from the Mac itself -- Render (what iOS
            # talks to) always got None. get_hf_markets_live_status_for_dashboard
            # falls back to the Mac's periodically-pushed cloud copy when
            # the local file isn't there. See app/finance.py's docstring.
            account["hf_markets_live"] = await get_hf_markets_live_status_for_dashboard(postgres_conn)
    return snapshot


class FinanceBalanceUpdate(BaseModel):
    balance: float


@app.post("/finance/accounts/{account_name}/balance")
async def finance_account_balance_update(
    account_name: str, body: FinanceBalanceUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs Finance's new inline-edit balances for the 4 manual accounts
    # (2026-09-17, Editability Pass 1) -- log_balance already existed as
    # a Frank tool (finance_tools.py's LOG_FINANCE_BALANCE_TOOL); this is
    # a direct UI path to the same function, not a chat-mediated one.
    # account_name is fuzzy-matched by log_balance itself (same as the
    # chat tool), not a strict id lookup -- the UI already has the exact
    # name string from the fetched dashboard, so this is safe in practice.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    matched_name = await log_balance(account_name, body.balance, postgres_conn=postgres_conn)
    if matched_name is None:
        raise HTTPException(status_code=404, detail=f"No account matching {account_name!r}")
    await record_tool_call(
        "log_balance_ui", {"account_name": account_name, "balance": body.balance}, "ok", postgres_conn
    )
    return {"account_name": matched_name, "balance": body.balance}


@app.get("/finance/concentration")
async def finance_concentration(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the new concentration-bars section (2026-09-06, systems audit
    # §4) -- two separate views (ZAR accounts, Luno holdings), never one
    # blended number. See app/finance.py's compute_concentration_metrics()
    # docstring for why.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_concentration_metrics(postgres_conn)


@app.get("/finance/history")
async def finance_history(
    account_id: int,
    request: Request,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    _: None = Depends(verify_token),
) -> list[dict]:
    # Backs the new per-account history drill-down (2026-09-06, systems
    # audit §4's date-range filtering) -- every logged snapshot for one
    # account, optionally bounded by from/to ('YYYY-MM-DD'). Omitting both
    # returns the full history, honest given real accounts here span
    # barely two weeks so far.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await get_balance_history(account_id, from_, to, postgres_conn)


@app.get("/search")
async def search_endpoint(q: str, _: None = Depends(verify_token)) -> list[dict]:
    # The magnifying-glass button's real destination on both platforms --
    # see app/search.py's own docstring for scope (which domains, which
    # fields, the per-domain result cap) and why Memory/Operations/
    # Triggers/Trading Division/Calendar are deliberately excluded.
    return await search_all(q)


@app.get("/focus")
async def focus_endpoint(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the War Room's Mission Status card's "Focus: ..." line --
    # see db.py's get_focus_objective docstring for the deliberately
    # minimal scope (just this one line, no on/off mode, no automatic
    # deprioritization).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await get_focus_objective(postgres_conn)


@app.post("/activity/log")
async def activity_log_endpoint(
    body: ActivityLogRequest, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Shadow Mode's write path -- called by ActivityTracker.swift whenever
    # the frontmost app changes, not a Frank tool. See shadow_mode.py's
    # docstring for why capture and recall are split this way.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await log_activity(body.app_name, postgres_conn)
    # Stage 8 prep: a real activity post is real evidence the Mac Local
    # Node is alive, same signal the dedicated heartbeat below sends --
    # free liveness update, no change to this route's own request/
    # response shape.
    await mark_local_node_seen(postgres_conn)
    return {"status": "ok"}


@app.post("/local-node/heartbeat")
async def local_node_heartbeat(request: Request, _: None = Depends(verify_token)) -> dict:
    # Stage 8 prep (2026-09-10): independent of app-switch events --
    # /activity/log only fires when the frontmost app actually changes, so
    # a Mac that's on but idle (no switching) looks identical to a Mac
    # that's off, from the backend's point of view. This is the real,
    # schedule-driven signal ActivityTracker.swift's new periodic loop
    # sends regardless of user activity, answering the audit's own
    # "Is the Mac Local Node online?" observability question.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await mark_local_node_seen(postgres_conn)
    return {"status": "ok"}


@app.get("/insights")
async def insights_endpoint(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Real data behind the right rail's "Frank's Insights" card -- was
    # literal placeholder text before (see app/insights.py's docstring).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_insights(postgres_conn=postgres_conn)


@app.get("/brief")
async def brief_endpoint(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs "The Brief" (Face-Lift item 09) -- see app/brief.py's own
    # docstring. Calling this marks the brief as viewed (updates
    # app_state.last_brief_viewed_at), so this is a real state-changing
    # read, not side-effect-free -- deliberate, since "what changed"
    # always means "since you last actually looked."
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_brief(postgres_conn)


@app.get("/triggers/rules")
async def trigger_rules_endpoint(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Read-only visibility into the Proactive Triggers Layer's rule rows
    # (app/triggers_db.py) -- exists so the rule set can be inspected
    # without opening a SQLite file by hand. GET /triggers/status (below)
    # is the richer endpoint the actual Triggers UI uses; this one stays
    # as the plain rule-only view it always was.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await list_trigger_rules(postgres_conn)


class TriggerRuleUpdate(BaseModel):
    enabled: bool


@app.patch("/triggers/rules/{rule_type}")
async def trigger_rule_update_endpoint(
    rule_type: str, body: TriggerRuleUpdate, request: Request, _: None = Depends(verify_token)
) -> dict:
    # Backs the Triggers UI's per-rule toggle (2026-08-21) -- the first UI
    # control that mutates trigger_rules directly, rather than Frank being
    # the only way state changes (unlike Personal/Alpha Mode's Frank-only
    # writes, this is plain settings-style state with no reason to route
    # through a conversation).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await set_rule_enabled(rule_type, body.enabled, postgres_conn)
    return {"rule_type": rule_type, "enabled": body.enabled}


@app.get("/triggers/status")
async def trigger_status_endpoint(request: Request, _: None = Depends(verify_token)) -> dict:
    # Backs the Triggers UI's main view -- every rule plus its currently
    # live-matching items, each flagged with whether it'd actually be in
    # *today's* digest per the decaying cadence (app/triggers.py's
    # compute_status(), entirely read-only -- viewing this can't consume
    # a cadence slot or alter what the next real digest sends).
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_trigger_status(postgres_conn)


@app.post("/triggers/run-now")
async def trigger_run_now_endpoint(request: Request, _: None = Depends(verify_token)) -> dict:
    # Manual escape hatch for testing the digest without waiting for the
    # scheduler's send_hour gate (app/triggers.py's maybe_run_daily_digest)
    # -- runs the real rule checks and, if anything's due, actually sends
    # the email. Does not touch digest_schedule.last_sent_date, so it
    # won't interfere with the once-a-day scheduled run.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await run_daily_digest(postgres_conn)


@app.get("/alpha-mode/dashboard")
async def alpha_mode_dashboard_endpoint(_: None = Depends(verify_token)) -> dict:
    # Backs the sidebar's real "Alpha Mode Media" section -- see
    # alpha_mode_supabase.dashboard_snapshot's docstring.
    return await alpha_mode_dashboard_snapshot()


@app.get("/situation-room")
async def situation_room_endpoint(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # Backs War Room's escalated alert banner -- see
    # app/situation_room.py's docstring for how this differs from the
    # routine /insights list.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await compute_situation_room_alerts(postgres_conn)


@app.delete("/memory/{memory_id}")
async def forget_memory(memory_id: int, request: Request, _: None = Depends(verify_token)) -> dict[str, bool]:
    # Manual forgetting from the UI — same soft-delete Frank's own
    # forget_memory tool uses, just addressed by ID instead of title since
    # the UI already has it.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    forgotten = await forget_memory_by_id(memory_id, postgres_conn)
    return {"forgotten": forgotten}


@app.get("/history")
async def history(request: Request, _: None = Depends(verify_token)) -> list[dict]:
    # The active conversation's transcript — always the most recently
    # created one (app/db.py's get_active_conversation_id). This is what
    # backs the real chat thread built into WarRoomView.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    conversation_id = await get_active_conversation_id(postgres_conn)
    return await load_history(conversation_id, postgres_conn)


@app.post("/conversations")
async def new_conversation(request: Request, _: None = Depends(verify_token)) -> dict[str, int]:
    # "New chat" — memory (app/memory.py) still carries continuity forward;
    # this just starts a fresh transcript, and becomes the active one.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    conversation_id = await create_new_conversation(postgres_conn)
    return {"conversation_id": conversation_id}


@app.get("/conversations")
async def conversations(request: Request, q: str | None = None, _: None = Depends(verify_token)) -> list[dict]:
    # Backs the conversation history browser — reopening an older chat
    # needs a way to find it, indefinitely, as history accumulates over
    # time. `q`, when given, searches real message content across each
    # conversation, not just its preview.
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    return await list_conversations(query=q, postgres_conn=postgres_conn)


@app.post("/conversations/{conversation_id}/activate")
async def activate_conversation(
    conversation_id: int, request: Request, _: None = Depends(verify_token)
) -> dict[str, int]:
    # Reopening an older conversation — makes it active without needing to
    # be the newest row (that's the whole reason app_state exists instead
    # of just "active = newest").
    postgres_conn = getattr(request.state, "postgres_conn", None) if DATA_BACKEND == "postgres" else None
    await set_active_conversation(conversation_id, postgres_conn)
    return {"conversation_id": conversation_id}


async def _speak_via_elevenlabs(client: httpx.AsyncClient, text: str) -> bytes:
    """Raises on any failure — caller decides what that means (fall back
    to Piper, in this case). Not swallowing errors here since the caller
    needs to distinguish "ElevenLabs not configured" (skip straight to
    Piper) from "ElevenLabs configured but the call itself failed" (also
    falls back, but worth knowing which happened if this ever needs
    debugging). Takes the shared client (app.state.elevenlabs_client) as a
    parameter rather than opening its own — a fresh connection per call
    was a real, confirmed latency bug (see lifespan's comment)."""
    response = await client.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}",
        headers={"xi-api-key": ELEVENLABS_API_KEY, "Content-Type": "application/json"},
        json={"text": text, "model_id": "eleven_turbo_v2_5"},
    )
    response.raise_for_status()
    return response.content


class VoiceTurnCheckRequest(BaseModel):
    transcript: str
    frank_last: str | None = None


@app.post("/voice/turn-check")
async def voice_turn_check_route(request: VoiceTurnCheckRequest, _: None = Depends(verify_token)) -> dict:
    """Has Josh finished talking? (conversational voice, 2026-11-14). Off unless VOICE_TURN_CHECK_ENABLED is set -- see
    voice_conversation.py for why and what it costs. Always answers 200; verdict None means "decide without me"."""
    return await voice_turn_check(request.transcript, request.frank_last)


@app.post("/speak")
async def speak(request: SpeakRequest, http_request: Request, _: None = Depends(verify_token)) -> Response:
    # ElevenLabs first (genuinely human, stylized voice — the reason it's
    # worth paying for), Piper as the always-available fallback (free,
    # local, no account to lapse) — see the ELEVENLABS_API_KEY comment
    # above for why both paths are kept rather than picking one. Any
    # ElevenLabs failure (missing permission, quota, payment issue,
    # network) falls through silently from Frank's perspective — he still
    # speaks, just via the fallback voice — logged server-side so it's
    # debuggable without being surfaced as a hard error to the UI.
    if ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID:
        try:
            audio = await _speak_via_elevenlabs(http_request.app.state.elevenlabs_client, request.text)
            return Response(content=audio, media_type="audio/mpeg")
        except Exception as error:
            print(f"[speak] ElevenLabs failed, falling back to Piper: {error}")

    # Real bug found live (2026-09-12): Piper's voice model is a ~115MB
    # file downloaded once onto this Mac's disk (data/piper_voices/,
    # .gitignore'd -- see piper_tts.py's own docstring), never deployed to
    # Render. On Render, if ElevenLabs is also unconfigured/failing (the
    # actual trigger Josh hit -- a wrong ELEVENLABS_API_KEY/VOICE_ID from
    # the original deployment setup, same class of mistake as Supabase/
    # Anthropic/Luno's env vars before it), this fallback used to raise
    # PiperVoice.load()'s FileNotFoundError completely uncaught, surfacing
    # as a bare 500 with no server-side log line at all -- unlike
    # ElevenLabs' own failure two lines up, which at least explains
    # itself. Piper genuinely has no fallback of its own (it *is* the
    # fallback), so this can't recover -- but it can fail exactly as
    # loudly and debuggably as the ElevenLabs path above, instead of a
    # silent, unexplained crash.
    try:
        audio = await asyncio.to_thread(synthesize_wav_bytes, request.text)
        return Response(content=audio, media_type="audio/wav")
    except Exception as error:
        print(f"[speak] Piper also failed (no voice available at all): {error}")
        raise HTTPException(status_code=503, detail="Frank's voice is unavailable right now.") from error


# Frank's background information, kept ready and refreshed in the background (app/frank_context.py). Same sections, same
# order as when it was built per message.
FRANK_CONTEXT = FrankContext([
    build_memory_block,
    build_alpha_mode_block,
    build_operations_block,
    build_personal_block,
    build_joshx_block,
    build_people_block,
    build_finance_block,
    lambda conn: build_trading_division_block(),
])


@app.websocket("/ws")
async def websocket_chat(websocket: WebSocket) -> None:
    await websocket.accept()
    # Checked out once per websocket connection, not once per HTTP
    # request like every other route now does (2026-09-22 pool
    # migration) -- a websocket can stay open far longer than any single
    # HTTP request, so a per-message checkout would mean holding and
    # releasing a pooled connection dozens of times during one
    # conversation for no real benefit. This keeps the exact "computed
    # once per connection" design already documented below, just backed
    # by a pool checkout (validated at connect time) instead of one
    # shared, never-reverified global a background task could swap out
    # from under it -- the same race that caused a real, confirmed live
    # bug in the (now-removed) single-connection design.
    postgres_conn = None
    if DATA_BACKEND == "postgres" and hasattr(app.state, "postgres_pool"):
        postgres_conn = await app.state.postgres_pool.getconn()
    try:
        await _websocket_chat_session(websocket, postgres_conn)
    finally:
        # Real bug found live (2026-09-28), confirmed from 64 real
        # occurrences across this backend's own log history: a websocket
        # can still be mid-cleanup when the app's own lifespan shutdown
        # runs concurrently and tears down app.state.postgres_pool
        # (close() + del, see the lifespan handler above) -- by the time
        # this finally block runs, the pool attribute is simply gone.
        # Harmless in practice (the pool's own close() already invalidated
        # every connection it held, including this one) but it printed a
        # real, scary-looking traceback on every one of this app's own
        # shutdowns/restarts, obscuring genuine errors in the log.
        if postgres_conn is not None and hasattr(app.state, "postgres_pool"):
            try:
                await app.state.postgres_pool.putconn(postgres_conn)
            except AttributeError:
                pass


async def _websocket_chat_session(websocket: WebSocket, postgres_conn) -> None:
    ws_token = websocket.query_params.get("token")
    if ws_token != AUTH_TOKEN and not await verify_device_session(ws_token or "", postgres_conn):
        await websocket.send_text("[backend error: invalid or missing auth token]")
        await websocket.close()
        return

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        await websocket.send_text(
            "[backend error: ANTHROPIC_API_KEY not set. Copy backend/.env.example "
            "to backend/.env and add a real key.]"
        )
        await websocket.close()
        return

    client = AsyncAnthropic(api_key=api_key)
    # Computed once per connection, not per turn -- see websocket_chat's
    # own comment above for why one pooled checkout for the whole
    # connection's lifetime is still the right call here. Reused below both
    # for building Frank's own system-prompt context (build_personal_block)
    # and for the personal-domain tool-dispatch branch further down --
    # a real bug found live (2026-09-10): build_personal_block() was
    # calling summarize() with no connection at all, meaning Frank's own
    # system-prompt view of his goals/habits stayed on SQLite even after
    # DATA_BACKEND=postgres went live, silently stale the moment a write
    # actually landed in Postgres instead.
    # Whichever conversation is active as of connect time — a client that
    # started a new chat right before reconnecting picks up the fresh one.
    conversation_id = await get_active_conversation_id(postgres_conn)
    # image_path is dropped here, deliberately -- load_history() includes it
    # for GET /history's benefit (the UI's "📎 image attached" placeholder for
    # an old message), but Claude's own `messages=` list only accepts
    # role/content, and reloading old history should show a past image was
    # attached, not re-send it as real vision context on every reconnect
    # (confirmed decision 2026-08-05 -- see load_history()'s docstring).
    history: list[dict[str, str]] = [
        {"role": row["role"], "content": row["content"]} for row in await load_history(conversation_id, postgres_conn)
    ]
    # Real gap found live (2026-09-24, connection-pool instability
    # investigation): psycopg3 defaults to autocommit=False, so the reads
    # above (verify_device_session/get_active_conversation_id/load_history)
    # leave this connection "idle in transaction" from Postgres's own
    # perspective. Every other route is fine because its own per-request
    # pooled connection gets reset (rolled back) automatically the moment
    # the request's `async with pool.connection()` block exits -- but this
    # websocket holds ONE checked-out connection for its ENTIRE session
    # (see websocket_chat's own comment above), so without an explicit
    # commit here, the connection sits "idle in transaction" -- not
    # returned, not usable by anything else -- for however long the socket
    # waits for Josh's first message. `save_message`'s own commit() closes
    # this out on the FIRST message either way, but a chat window just
    # left open with history loaded and nothing typed yet could hold this
    # open indefinitely, real confirmed cause of exhausting the pool's
    # max_size=10 (found live via a pg_stat_activity query: multiple
    # sessions sitting "idle in transaction" on this exact query).
    if postgres_conn is not None:
        await postgres_conn.commit()

    # Real gap found live (2026-09-11): nothing on either side sent any
    # traffic while the socket just sat waiting for Josh to type --
    # harmless on the Mac's old direct Tailscale connection (nothing in
    # between to time it out), but the real public-internet path to
    # Render almost certainly has a reverse proxy that drops an idle
    # WebSocket after some timeout, with no clean close frame the client
    # would recognize -- confirmed live as "endless connection errors"
    # the moment the app sat idle a while. A periodic keepalive keeps the
    # connection looking active to any intermediary. `[ping]` needs an
    # explicit, dedicated case on the client (BackendClient.swift) --
    # confirmed by reading it that any *unrecognized* bracketed text
    # falls into the same branch that appends to the visible reply *and*
    # clears `runningTool`, so a plain no-op text would both pollute the
    # transcript and wrongly hide the tool-running indicator mid-call.
    keepalive_task = asyncio.create_task(_websocket_keepalive(websocket))
    try:
        while True:
            raw_message = await websocket.receive_text()
            try:
                payload = json.loads(raw_message)
                user_text = payload.get("text", "")
                # Spoken turn (2026-11-14, conversational voice): Frank answers like he's on a call -- see voice_conversation.py.
                spoken_turn = payload.get("voice") is True
                all_attachments = payload.get("attachments", [])
                attachments_payload = all_attachments[:MAX_ATTACHMENTS_PER_MESSAGE]
                dropped_count = len(all_attachments) - len(attachments_payload)
            except json.JSONDecodeError:
                user_text = raw_message
                spoken_turn = False
                attachments_payload = []
                dropped_count = 0

            # Real bug found live (2026-09-05, multi-attach): oversized/
            # too-many attachments must never fail deep inside the
            # Anthropic SDK call with a confusing raw error -- rejected
            # ones become an honest in-band text block instead, same "the
            # user should always be told why" discipline as everywhere
            # else attachments can fail (see document_attachments.py). The
            # count cap specifically used to just silently slice the list
            # -- confirmed live, Frank had no way to know 2 of 8 attached
            # files never arrived at all. Now says so explicitly too.
            content_blocks: list[dict] = []
            saved_attachments: list[dict] = []
            total_bytes = 0
            if dropped_count > 0:
                content_blocks.append(
                    {"type": "text", "text": f"[{dropped_count} attached file(s) were dropped -- only the first {MAX_ATTACHMENTS_PER_MESSAGE} per message are sent.]"}
                )
            for attachment in attachments_payload:
                media_type = attachment.get("media_type", "")
                filename = attachment.get("filename") or "attachment"
                data = attachment.get("data")
                if not data:
                    continue
                raw_bytes = base64.b64decode(data)
                total_bytes += len(raw_bytes)
                if len(raw_bytes) > MAX_ATTACHMENT_BYTES or total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
                    content_blocks.append(
                        {"type": "text", "text": f"[Attached file '{filename}' was too large and was not sent.]"}
                    )
                    continue
                ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
                stored_name = f"{uuid.uuid4()}{Path(filename).suffix}"
                (ATTACHMENTS_DIR / stored_name).write_bytes(raw_bytes)
                content_blocks.append(build_content_block(media_type, filename, raw_bytes))
                saved_attachments.append({"filename": stored_name, "original_name": filename, "media_type": media_type})

            user_content = [*content_blocks, {"type": "text", "text": user_text}] if content_blocks else user_text

            history.append({"role": "user", "content": user_content})
            await save_message(
                conversation_id, "user", user_text, attachments=saved_attachments or None, postgres_conn=postgres_conn
            )

            # Background information (memory, Alpha Mode, Joshx, personal, people, finance, operations, trading) comes from
            # the ready copy kept by FRANK_CONTEXT (2026-11-14): building it per message took ~30 s on the Mac.
            system_prompt = (
                SYSTEM_PROMPT
                + ATTACHMENT_CAPABILITY_NOTE
                + await FRANK_CONTEXT.get(postgres_conn)
                + (VOICE_STYLE_NOTE if spoken_turn else "")
            )

            try:
                assistant_reply, generated_documents = await run_claude_turn(
                    client, system_prompt, history, websocket, conversation_id, postgres_conn, attachments=content_blocks
                )
            except WebSocketDisconnect:
                # Real bug found live (2026-08-27): the socket can now die
                # while run_claude_turn is blocked somewhere deeper than
                # this loop's own receive_text() -- specifically,
                # Engineering Agent's propose_file_edit awaiting an
                # approval decision that never arrives (app backgrounded/
                # quit while a card was showing). Re-raise rather than
                # falling into the generic `except Exception` below: that
                # branch's own `continue` would loop back to this
                # function's `receive_text()` a second time on an already-
                # disconnected socket, and Starlette doesn't raise a
                # second WebSocketDisconnect for that -- it raises a bare
                # RuntimeError instead (confirmed live), which would
                # surface as an ugly uncaught traceback instead of the
                # same clean shutdown every other disconnect gets via the
                # outer `except WebSocketDisconnect: pass` below.
                history.pop()
                raise
            except anthropic.APIStatusError as error:
                # Reliability pass (2026-09-07): a real Anthropic billing
                # failure (out of credits) used to fall straight into the
                # generic branch below and show as one confusing raw SDK
                # error string in the chat transcript, with zero
                # persistent signal anywhere else in the app -- the status
                # header stayed "SYSTEM NOMINAL" throughout. Originally
                # checked only `error.type == "billing_error"`, assumed
                # from a synthetic test -- a real credit-exhaustion error
                # hit live during a later feature's own testing that same
                # night proved the actual value Anthropic sends for this
                # exact "credit balance is too low" case is
                # "invalid_request_error", not "billing_error" (confirmed
                # directly from the real response body). Kept the
                # structured-type check (real "billing_error" cases may
                # exist for other billing conditions) and added a message
                # substring fallback for the case actually observed live,
                # rather than trusting the assumed value alone. Must be
                # caught before the generic `except Exception` below,
                # since APIStatusError is a subclass of it.
                is_credit_exhaustion = getattr(error, "type", None) == "billing_error" or (
                    "credit balance" in str(error).lower()
                )
                if is_credit_exhaustion:
                    await set_credits_exhausted(postgres_conn)
                    message = (
                        "Frank is temporarily unavailable — the Anthropic account has run "
                        "out of credits. Add credits at console.anthropic.com/settings/billing, "
                        "then try again."
                    )
                else:
                    message = f"\n[backend error: {error}]"
                await _safe_send(websocket, message)
                history.pop()
                continue
            except Exception as error:
                # A client-initiated stop (BackendClient.stopGenerating())
                # closes the socket mid-stream, which is exactly what
                # causes this branch to fire in the first place -- trying
                # to report the error back over an already-closed socket
                # would just raise a second, noisier exception, so that
                # attempt is best-effort only.
                await _safe_send(websocket, f"\n[backend error: {error}]")
                # Don't record a failed/interrupted turn in memory or on
                # disk — this branch means Claude/the database itself
                # genuinely failed (not just delivery to a dead socket,
                # which run_claude_turn's own sends now tolerate without
                # raising at all) -- keeps conversation state consistent
                # for the next message (or the reconnect stopGenerating()
                # makes).
                history.pop()
                continue

            # Reliability pass (2026-09-07): clears any earlier billing
            # alert the moment a turn actually succeeds again -- cheap
            # single-row UPDATE, correct as a no-op when nothing was set.
            await clear_credits_exhausted(postgres_conn)
            history.append({"role": "assistant", "content": assistant_reply})
            await save_message(
                conversation_id,
                "assistant",
                assistant_reply,
                attachments=generated_documents or None,
                postgres_conn=postgres_conn,
            )
            await _safe_send(websocket, "\n[done]")
    except WebSocketDisconnect:
        pass
    finally:
        keepalive_task.cancel()


async def _websocket_keepalive(websocket: WebSocket, interval_seconds: float = 20.0) -> None:
    """Sends a `[ping]` text frame on a fixed interval for the life of one
    /ws connection -- pure keepalive traffic, ignored by the client (see
    BackendClient.swift's dedicated `\\n[ping]` case), just here to stop an
    intermediary on the real Render network path from treating a socket
    that's idle between messages as dead. Exits cleanly on cancellation
    (the connection's own `finally` above) or once the socket is actually
    gone (`send_text` raises once the connection is closed, same as any
    other send after disconnect elsewhere in this handler)."""
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            await websocket.send_text("\n[ping]")
    except (asyncio.CancelledError, Exception):
        pass


async def _safe_send(websocket: WebSocket, text: str) -> None:
    """Best-effort delivery to a live socket (2026-09-11) -- swallows any
    failure so a client that went away (backgrounded/exited the app)
    never aborts the turn actually generating and being saved. Real gap
    found live: every send inside run_claude_turn's streaming/tool loop
    used to raise straight through to websocket_chat's outer generic
    `except Exception`, which deliberately discards the *entire* turn
    ("don't record a failed/interrupted turn") -- meaning Josh exiting
    the app mid-reply threw away Frank's real, otherwise-complete answer
    instead of just failing to deliver it live. A handful of error-
    reporting sends already did this exact try/except ad hoc; this is
    that same pattern, applied uniformly everywhere a dead socket could
    otherwise cut a turn short."""
    try:
        await websocket.send_text(text)
    except Exception:
        pass


async def run_claude_turn(
    client: AsyncAnthropic,
    system_prompt: str,
    history: list,
    websocket: WebSocket,
    conversation_id: int,
    postgres_conn: Any = None,
    attachments: list[dict] | None = None,
) -> tuple[str, list[dict]]:
    """Runs one user turn to completion, including any save_memory round
    trips — Frank may call the tool, see the result, then keep talking. Text
    streams to the websocket as it arrives, across every round. `history` is
    mutated in place with any intermediate tool_use/tool_result turns (valid
    context for the rest of this live connection); the caller is responsible
    for appending the single final assistant text turn once this returns,
    since that's the flat, plain-text form persisted to SQLite.

    Also returns any PDFs generated this turn (2026-09-09, "viewable &
    saveable" fix) — same generic `attachments` shape/column db.py's
    save_message already has, just populated for the assistant role for
    the first time, so a generated-document button survives reopening the
    conversation instead of only existing for the live [document_generated]
    websocket sentinel.

    attachments (2026-08-10, Design Critic; generalized 2026-09-05 for
    multi-attach documents) are this turn's already-built content blocks,
    if any -- Frank already sees them directly (they're part of `history`'s
    own content blocks), but a delegated specialist's own isolated Claude
    call doesn't share that history, so if Frank delegates to a
    vision-aware agent (currently just Design Agent), the same blocks are
    forwarded to it directly -- whatever kinds they are (image/PDF/
    extracted-text), uniformly, no per-kind logic needed here. Only ever
    this turn's attachments, not an earlier one in the same conversation --
    same "don't re-inject an old attachment" reasoning as reopening a past
    conversation."""
    assistant_text = ""
    generated_documents: list[dict] = []
    while True:
        async with client.messages.stream(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            messages=history,
            tools=[
                SAVE_MEMORY_TOOL,
                FORGET_MEMORY_TOOL,
                *FOCUS_TOOLS,
                *SCHEDULED_NOTIFICATION_TOOLS,
                *DECISION_JOURNAL_TOOLS,
                *MEMORY_GRAPH_TOOLS,
                *SHADOW_MODE_TOOLS,
                *DEBATE_TOOLS,
                *LEGACY_VAULT_TOOLS,
                *ALPHA_MODE_TOOLS,
                *OPERATIONS_TOOLS,
                *ALPHA_MODE_AGENT_TOOLS,
                *DESIGN_AGENT_TOOLS,
                *CREATIVE_DIRECTOR_AGENT_TOOLS,
                *COMMUNICATIONS_AGENT_TOOLS,
                *MEMORY_AGENT_TOOLS,
                *RESEARCH_AGENT_TOOLS,
                *ENGINEERING_AGENT_TOOLS,
                *TRADING_DIVISION_AGENT_TOOLS,
                *PERSONAL_TOOLS,
                *JOSHX_TOOLS,
                *POST_TOOLS,
                *PEOPLE_TOOLS,
                *FINANCE_TOOLS,
                *DOCUMENTS_TOOLS,
                *CONNECTED_APPS_TOOLS,
                *CALENDAR_TOOLS,
                *EMAIL_TOOLS,
                *MAC_TOOLS,
                *AUTOMATION_TOOLS,
                *DATA_ANALYSIS_TOOLS,
                *WEB_TOOLS,
            ],
        ) as stream:
            async for event in stream:
                if event.type == "text":
                    assistant_text += event.text
                    await _safe_send(websocket, event.text)
                elif event.type == "content_block_start" and event.content_block.type == "server_tool_use":
                    # Real gap found live (2026-09-06): web_search/web_fetch
                    # are server-executed -- Anthropic runs them and injects
                    # results back into this same stream, so they never
                    # produce a tool_use block and never reach the dispatch
                    # loop below where every other tool's [tool_start]
                    # indicator fires (tool_labels.py's label_for_tool).
                    # Left alone, a direct web search would be a silent
                    # pause -- the exact thing the tool-execution-indicator
                    # feature shipped earlier tonight to prevent. Detected
                    # here instead, off the raw event stream, purely for
                    # indicator purposes -- nothing is dispatched or
                    # executed on this branch.
                    label = SERVER_TOOL_LABELS.get(event.content_block.name, "Searching the web")
                    await _safe_send(websocket, f"\n[tool_start]{json.dumps({'label': label})}")
            final_message = await stream.get_final_message()

        if final_message.stop_reason != "tool_use":
            if final_message.stop_reason == "max_tokens":
                # Real bug found live (2026-09-29): this branch used to
                # return silently regardless of WHY the turn ended --
                # for a genuine mid-tool-call truncation, that meant
                # discarding the in-flight tool_use block entirely
                # (never dispatched, never added to history) and
                # returning only whatever narration text streamed
                # first, with no record anywhere of what actually
                # happened. Frank would then see his own past "building
                # it now" text on the next turn with no matching
                # tool_result, and correctly conclude (but never
                # disclose to Josh in the moment) that nothing had
                # really happened. Logged server-side for fast future
                # diagnosis, and now disclosed honestly to Josh instead
                # of silently passed off as a complete reply.
                print(f"[run_claude_turn] stop_reason=max_tokens -- turn truncated, {len(assistant_text)} char(s) streamed before cutoff")
                cutoff_notice = "\n\n*(My response got cut off before finishing -- ask me to continue, or ask for a shorter version.)*"
                assistant_text += cutoff_notice
                await _safe_send(websocket, cutoff_notice)
            return assistant_text, generated_documents

        history.append({"role": "assistant", "content": final_message.content})
        tool_results = []
        for block in final_message.content:
            if block.type != "tool_use":
                continue
            await _safe_send(websocket, f"\n[tool_start]{json.dumps({'label': label_for_tool(block.name)})}")
            if block.name in FOCUS_TOOL_NAMES:
                result = await execute_focus_tool_call(block.name, block.input, postgres_conn)
            elif block.name in SCHEDULED_NOTIFICATION_TOOL_NAMES:
                result = await execute_scheduled_notification_tool_call(block.name, block.input, websocket)
            elif block.name in DECISION_JOURNAL_TOOL_NAMES:
                result = await execute_decision_journal_tool_call(block.name, block.input, postgres_conn)
            elif block.name in MEMORY_GRAPH_TOOL_NAMES:
                result = await execute_memory_graph_tool_call(block.name, block.input, postgres_conn)
            elif block.name in SHADOW_MODE_TOOL_NAMES:
                result = await execute_shadow_mode_tool_call(block.name, block.input, postgres_conn)
            elif block.name in DEBATE_TOOL_NAMES:
                result = await execute_debate_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent below --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in LEGACY_VAULT_TOOL_NAMES:
                result = await execute_legacy_vault_tool_call(block.name, block.input, postgres_conn)
            elif block.name in ALPHA_MODE_TOOL_NAMES:
                result = await execute_alpha_mode_tool_call(block.name, block.input, websocket, postgres_conn)
            elif block.name in OPERATIONS_TOOL_NAMES:
                # postgres_conn computed once near the top of websocket_chat,
                # reused here -- see that comment for why.
                result = await execute_operations_tool_call(block.name, block.input, client, websocket, postgres_conn)
                if block.name == "consult_operations_agent":
                    # This was already streamed live to the websocket
                    # inside execute_operations_tool_call -- append it to
                    # the persisted transcript too, or reopening this
                    # conversation later would be missing exactly what
                    # was shown on screen, keeping only Frank's own
                    # follow-up remark.
                    assistant_text += result
            elif block.name in ALPHA_MODE_AGENT_TOOL_NAMES:
                result = await execute_alpha_mode_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in DESIGN_AGENT_TOOL_NAMES:
                result = await execute_design_agent_tool_call(
                    block.name, block.input, client, websocket, attachments=attachments
                )
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in CREATIVE_DIRECTOR_AGENT_TOOL_NAMES:
                result = await execute_creative_director_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in COMMUNICATIONS_AGENT_TOOL_NAMES:
                result = await execute_communications_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in MEMORY_AGENT_TOOL_NAMES:
                result = await execute_memory_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in RESEARCH_AGENT_TOOL_NAMES:
                result = await execute_research_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in ENGINEERING_AGENT_TOOL_NAMES:
                result = await execute_engineering_agent_tool_call(block.name, block.input, client, websocket)
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in TRADING_DIVISION_AGENT_TOOL_NAMES:
                result = await execute_trading_division_agent_tool_call(
                    block.name, block.input, client, websocket, postgres_conn
                )
                # Same reasoning as consult_operations_agent above --
                # already streamed live, needs to land in the persisted
                # transcript too.
                assistant_text += result
            elif block.name in PERSONAL_TOOL_NAMES:
                # postgres_conn computed once near the top of websocket_chat,
                # reused here -- see that comment for why.
                result = await execute_personal_tool_call(block.name, block.input, postgres_conn)
            elif block.name in JOSHX_TOOL_NAMES:
                result = await execute_joshx_tool_call(block.name, block.input, postgres_conn)
            elif block.name in POST_TOOL_NAMES:
                result = await execute_post_tool_call(block.name, block.input, postgres_conn)
            elif block.name in PEOPLE_TOOL_NAMES:
                result = await execute_people_tool_call(block.name, block.input, postgres_conn)
            elif block.name in FINANCE_TOOL_NAMES:
                result = await execute_finance_tool_call(block.name, block.input, postgres_conn)
            elif block.name in DOCUMENTS_TOOL_NAMES:
                result = await execute_documents_tool_call(block.name, block.input, postgres_conn)
            elif block.name in CONNECTED_APPS_TOOL_NAMES:
                result = await execute_connected_apps_tool_call(block.name, block.input, postgres_conn)
            elif block.name in CALENDAR_TOOL_NAMES:
                result = await execute_calendar_tool_call(block.name, block.input, websocket, postgres_conn)
            elif block.name in EMAIL_TOOL_NAMES:
                result = await execute_email_tool_call(block.name, block.input, websocket, postgres_conn)
            elif block.name in MAC_TOOL_NAMES:
                # Frank's hands on the Mac (2026-11-20, mac_tools.py). A file sent to the phone rides the same attachment as a generated PDF, so it
                # opens (and can be saved or shared) from this chat on either device and survives reopening the conversation.
                result, sent_file = await execute_mac_tool_call(block.name, block.input, websocket, postgres_conn)
                if sent_file:
                    generated_documents.append(sent_file)
                    await _safe_send(websocket, f"\n[document_generated]{json.dumps(sent_file)}")
            elif block.name in AUTOMATION_TOOL_NAMES:
                result = await execute_automation_tool_call(block.name, block.input, websocket, postgres_conn)
            elif block.name in DATA_ANALYSIS_TOOL_NAMES:
                result = await execute_data_analysis_tool_call(block.name, block.input, conversation_id, postgres_conn)
            else:
                result = await execute_tool_call(block.name, block.input, postgres_conn)
            # Real audit trail (2026-08-10, SECURITY.md's flagged gap) --
            # every tool call, regardless of which branch above produced
            # it, logged at this one point so no individual agent module
            # needed touching. See audit_db.py's own docstring for why
            # there's no "who" column.
            await record_tool_call(block.name, block.input, result, postgres_conn)
            tool_results.append(
                {"type": "tool_result", "tool_use_id": block.id, "content": result}
            )
            if block.name == "save_memory":
                notification = json.dumps(
                    {
                        "title": "Frank remembered something",
                        "body": block.input.get("title", "New memory saved"),
                    }
                )
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "forget_memory" and result.startswith("Forgot:"):
                notification = json.dumps(
                    {"title": "Frank forgot something", "body": result.removeprefix("Forgot: ")}
                )
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "set_focus_objective":
                notification = json.dumps({"title": "Focus updated", "body": block.input.get("objective", "")})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "log_decision":
                notification = json.dumps({"title": "Decision logged", "body": block.input.get("decision", "")})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "link_records" and result.startswith("Linked:"):
                notification = json.dumps({"title": "Memories linked", "body": result.removeprefix("Linked: ")})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "save_to_legacy_vault":
                notification = json.dumps({"title": "Legacy Vault updated", "body": block.input.get("title", "")})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "delete_from_legacy_vault" and result.startswith("Deleted from Legacy Vault:"):
                notification = json.dumps(
                    {"title": "Legacy Vault entry removed", "body": result.removeprefix("Deleted from Legacy Vault: ")}
                )
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name in ALPHA_MODE_TOOL_NAMES:
                notification = json.dumps({"title": "Alpha Mode Media updated", "body": result})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name in ("add_task", "update_task_status", "delete_task"):
                notification = json.dumps({"title": "Task updated", "body": result})
                await _safe_send(websocket, f"\n[notify]{notification}")
            elif block.name == "generate_pdf_document" and result.startswith("PDF saved to "):
                # Real fix (2026-09-09): "viewable & saveable" PDFs -- the
                # result string is Frank's own context, still just a raw
                # path; this is the real, structured signal the UI acts on.
                # A distinct sentinel, not folded into [notify], since this
                # attaches to the message itself (a real file to open),
                # not a transient banner.
                #
                # Real bug found live (2026-09-28): on a cloud-upload
                # failure, execute_documents_tool_call appends a
                # "(warning: cloud copy failed to upload: ...)" suffix with
                # no further "/" in it -- Path(...).name on the whole
                # remainder then returned the filename glued to that entire
                # warning text, breaking the UI's document_generated
                # attachment (a GET /documents/{filename} against that
                # garbled name always 404s) even though the real PDF saved
                # fine locally. Matched only up through the real ".pdf"
                # extension instead, so a trailing warning never leaks in.
                match = re.match(r"^(.+?\.pdf)", result.removeprefix("PDF saved to "))
                document_filename = Path(match.group(1)).name if match else None
                if document_filename:
                    document_title = block.input.get("title", document_filename)
                    generated_documents.append({"filename": document_filename, "title": document_title})
                    await _safe_send(
                        websocket,
                        f"\n[document_generated]{json.dumps({'filename': document_filename, 'title': document_title})}",
                    )

            automation_notification = await check_and_fire_automation(
                block.name, block.input, client, result, postgres_conn
            )
            if automation_notification:
                # Deliberately a separate notification, not folded into
                # the block above -- this is a rule firing as a real
                # side effect of the tool call, not the tool call's own
                # result, and the two shouldn't be conflated in the UI.
                await _safe_send(websocket, f"\n[notify]{json.dumps(automation_notification)}")
        history.append({"role": "user", "content": tool_results})
        # A tool may have changed what Frank's background information says (a memory, a goal, a balance): refresh it now.
        FRANK_CONTEXT.changed()


def run() -> None:
    import uvicorn

    # Cloud mode (2026-09-10): Render (and every similar PaaS) assigns the
    # listen port dynamically via $PORT and requires binding 0.0.0.0 --
    # checked first, before any Mac-hosted branching, so the two modes are
    # mutually exclusive by construction. 0.0.0.0 is correct here even
    # though SECURITY.md ruled it out for the Mac-hosted case below: an
    # isolated container's own network boundary is what limits real
    # exposure, not this bind address, and every route is still gated by
    # real auth regardless. No hang-watchdog in this mode -- Render
    # supervises the process itself, and the watchdog's own health-check
    # URL hardcodes BACKEND_PORT (8731), which would be the wrong port to
    # check here (the real bound port is $PORT).
    render_port = os.environ.get("PORT")
    if render_port:
        uvicorn.run(app, host="0.0.0.0", port=int(render_port), ws_max_size=WS_MAX_SIZE)
        return

    # 127.0.0.1 always, regardless of Tailscale — the desktop app must keep
    # working with zero dependency on Tailscale being installed, running,
    # or configured. Confirmed decision (2026-07-31): mobile access adds a
    # SECOND listener on this Mac's Tailscale-assigned IP (not 0.0.0.0,
    # which SECURITY.md already ruled out — that would also expose this to
    # the regular Wi-Fi/Ethernet interface, reachable by anyone else on the
    # same network). TAILSCALE_IP is optional in .env — if unset, this
    # behaves exactly as before, single listener, no behavior change.
    _start_hang_watchdog()

    tailscale_ip = os.environ.get("TAILSCALE_IP")
    if not tailscale_ip:
        uvicorn.run(app, host="127.0.0.1", port=BACKEND_PORT, ws_max_size=WS_MAX_SIZE)
        return

    asyncio.run(_run_dual(tailscale_ip))


async def _run_dual(tailscale_ip: str) -> None:
    import uvicorn

    local_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=BACKEND_PORT, ws_max_size=WS_MAX_SIZE))
    tailscale_server = uvicorn.Server(
        uvicorn.Config(app, host=tailscale_ip, port=BACKEND_PORT, ws_max_size=WS_MAX_SIZE)
    )
    await asyncio.gather(local_server.serve(), tailscale_server.serve())


_WATCHDOG_GRACE_SECONDS = 30
_WATCHDOG_CHECK_INTERVAL_SECONDS = 30
_WATCHDOG_MAX_CONSECUTIVE_FAILURES = 3


def _start_hang_watchdog() -> None:
    """Reliability pass (2026-09-07): a real incident this week saw the
    launchd-managed backend start and sit at 0% CPU indefinitely, never
    binding this port -- alive, not crashed, so launchd's own
    KeepAlive: true (which only restarts on actual process exit) never
    caught it. Confirmed via uvicorn's own source that the full FastAPI
    lifespan (every init_*_db() call, the shared httpx.AsyncClient(), both
    existing background loops) runs entirely before the port is ever
    bound -- a hang anywhere in there matches that incident exactly.

    Runs as a real OS thread, not an asyncio task, specifically so it
    keeps making progress even if the main asyncio event loop itself is
    what's deadlocked -- urllib's blocking call releases the GIL during
    the actual network wait, so this thread isn't starved by a stuck main
    thread. Checks a real GET /health round trip (accept -> ASGI dispatch
    -> route handler -> response), not just a raw TCP connect -- a bare
    connect only proves the kernel completed a handshake, which a process
    that bound the port fine and wedged afterward would still pass
    forever.

    Timing: first check at t=30s after this thread starts, then every 30s
    -- 3 consecutive failures means the kill fires at t=90s total. Calls
    os._exit(1), not sys.exit(): sys.exit() only raises SystemExit in
    this thread and would do nothing to a hung main thread; os._exit()
    terminates the whole process immediately regardless of which thread
    calls it. No zombie-port risk -- the kernel closes every file
    descriptor on process exit, and uvicorn's listening socket uses
    SO_REUSEADDR, so launchd's KeepAlive-triggered restart binds cleanly.
    Only self-heals when actually running under launchd (the packaged
    desktop app's managed backend); a bare dev process with no supervisor
    would just get hard-killed with nothing to restart it -- accepted,
    since dev mode isn't this fix's target."""

    def _watchdog() -> None:
        import time

        time.sleep(_WATCHDOG_GRACE_SECONDS)
        consecutive_failures = 0
        health_url = f"http://127.0.0.1:{BACKEND_PORT}/health?token={AUTH_TOKEN}"
        while True:
            try:
                with urllib.request.urlopen(health_url, timeout=2) as response:
                    healthy = response.status == 200
            except (urllib.error.URLError, OSError, ValueError):
                healthy = False

            if healthy:
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= _WATCHDOG_MAX_CONSECUTIVE_FAILURES:
                    print(
                        f"[watchdog] backend unresponsive for "
                        f"{_WATCHDOG_MAX_CONSECUTIVE_FAILURES} consecutive checks -- forcing exit "
                        f"so launchd's KeepAlive restarts a fresh process"
                    )
                    os._exit(1)

            time.sleep(_WATCHDOG_CHECK_INTERVAL_SECONDS)

    threading.Thread(target=_watchdog, daemon=True, name="hang-watchdog").start()


if __name__ == "__main__":
    run()
