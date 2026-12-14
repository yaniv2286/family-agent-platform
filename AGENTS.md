# Koko Project Notes

## Verification Check After Code Changes

Always run the mock test suite before considering a change complete to ensure no regressions were introduced.

```powershell
python -m pytest tests -v --ignore=tests/test_live_llm.py
```

This command runs the fast, no-cost functional tests (PIN auth, chat, anti-cheat hard cap, idempotency, mocked Whisper, and fuzzing). The live LLM integration tests in `tests/test_live_llm.py` are excluded by default.

## Mobile Layout Verification

`scripts/check_mobile.py` exercises the real HTML with mocked API responses and touch-enabled phone viewports. It requires the optional local package `playwright==1.56.0` and installed Chrome. Run from the repository root:

```powershell
python scripts/check_mobile.py
python -m playwright install webkit
python scripts/check_mobile.py --browser webkit
```

The script does not need a running backend or make live LLM calls. It checks layout and basic touch interactions, not real microphone permissions, soft keyboards, audio quality, or complete tutoring conversations on a physical phone.

`scripts/check_voice.py` uses mocked browser capture APIs and mocked server responses to check recognition-end submission, mobile recorder selection, manual submission, cancellation, delayed microphone permissions, and suspended audio analysers. Run `python scripts/check_voice.py` and `python scripts/check_voice.py --browser webkit` with the same optional Playwright installation. These are lifecycle regressions, not an acoustic or real-device microphone test.

## Async SQLAlchemy: never read ORM attributes after commit

`SessionLocal` uses the default `expire_on_commit=True`. Reading any ORM
attribute after `await db.commit()` triggers a lazy reload, which performs sync
IO inside the async request and raises `sqlalchemy.exc.MissingGreenlet` — a
hard HTTP 500. This shipped three broken Coach endpoints once already.

Either capture plain Python locals **before** the commit, or `await db.refresh(obj)`
after it. Note the commit itself succeeds, so the failure mode is "data saved,
client sees an error" — easy to miss without an endpoint-level test.

## Tests must call endpoints, not re-implement them

Do not work around test-harness errors by reproducing endpoint logic with raw DB
queries in the test file. That is how the `MissingGreenlet` bugs above stayed
hidden behind a fully green suite. If a test cannot reach the endpoint through
`client`, treat it as a bug in the endpoint.

## Deployment After Development

After completing and verifying any code change, deployment is part of the definition of done. Ask the user for explicit confirmation immediately before deployment because `deploy.bat` replaces files and restarts services on the production VPS. Once confirmed, run:

```powershell
.\deploy.bat
```

Do not report the development task as fully complete until deployment succeeds and the production services are healthy. If deployment fails, report the exact blocker and keep the task open. Never deploy when tests fail.

For a Koko-only deployment, set `DEPLOY_NEURALTRADER=0` and
`DEPLOY_VOLATILITYHUNTER=0` in the deploy process environment before invoking
`deploy.bat`. This keeps all Koko gates enabled but skips trading-agent
hashing, packaging and restarts. With the NeuralTrader flag unset, the
existing unified, hash-based deployment behavior remains unchanged.
`tests/test_deploy.py` exercises the Windows batch entrypoint with sandboxed
command stubs and verifies the Koko gates and target selection.

## Built-In Agents and Remote Agent Configuration

The following agents are built into the Koko backend and run in-process:

- `koko_math` and `koko_english` — accessed via `/api/tutor/chat` and `/api/tutor/english`.
- `fitness` — accessed via `/api/fitness/*` endpoints.
- `nutrition` — currently an event-only collaborator triggered by fitness workouts.
- `meal_coach` — the full nutrition coach/child product, accessed via `/api/meals/*` (plan drafts, approve/publish, profiles, sessions, proposals, selections, eating events, health intents, bounded LLM assistant).

By default the `AgentConnector` returns a local snapshot for these agents instead of making an outbound HTTP call. To override this and route control-plane commands to a remote instance, set:

```powershell
$env:AGENT_KOKO_MATH_URL = "http://localhost:8000"
$env:AGENT_KOKO_ENGLISH_URL = "http://localhost:8000"
$env:AGENT_FITNESS_URL = "http://localhost:8000"
$env:AGENT_NUTRITION_URL = "http://localhost:8000"
$env:AGENT_DEFAULT_SECRET = "your-shared-secret"
```

Remote trading agents **require** their own URL and secret:

```powershell
$env:AGENT_NEURALTRADER_URL = "http://neuraltrader-control:8000"
$env:AGENT_NEURALTRADER_SECRET = "..."
$env:AGENT_VOLATILITYHUNTER_URL = "http://volatilityhunter_monitoring:8080"
$env:AGENT_VOLATILITYHUNTER_SECRET = "..."
```

Without these, control-plane telemetry/commands for NeuralTrader and VolatilityHunter will fail.

## Agent Mesh and Platform Agents

The platform now uses an **Agent Mesh** (`agent_mesh.py`) for in-process agent collaboration:

- **Publish/subscribe events** (fire-and-forget): e.g. `fitness.workout_completed` triggers the nutrition agent.
- **Request/response asks** (blocking with audit trail): any agent can `await agent_mesh.ask(to_agent, intent, ...)` and get a result.

Built-in platform agents are registered in `registered_agents` on startup and loaded dynamically from `agent_loader.py`:

- `orchestrator` — meta-agent that runs scheduled intents (`daily_summary`) and coordinates other agents.
- `messenger` — cross-channel messaging (Telegram today, email/WhatsApp stubs for the future).
- `data` — read-only data/memory query agent for other agents to ask questions about family data.
- `scout_ideas` — collects investment ideas from subscribed Telegram channels, RSS feeds, and Discord, then sends scheduled digests via the messenger agent.
- `nutrition` — full agent with its own endpoints and mesh handlers.
- `fitness` — existing Coach agent.
- `koko_math` / `koko_english` — existing tutors.

To add a new built-in agent:

1. Create its module under `agents/` (or at the root) and expose a FastAPI `router`.
2. Add it to `database.BUILTIN_AGENTS` with `is_builtin=1`, `module_path`, and `router_attr="router"`.
3. Register any mesh handlers with `agent_mesh.on_event(...)` or `agent_mesh.on_ask(...)`.
4. Run the mock test suite to ensure no regressions.

## Agent Organisation (manager hierarchy)

The platform is organised like a company: `orchestrator` ("Marshal") is the
platform manager; every agent belongs to a domain and reports to a domain
manager. The org is data-driven - `registered_agents` carries `domain`,
`manager_agent_id`, `deploy_unit`, `criticality`, `display_name`, seeded
from `database.BUILTIN_AGENTS`.

- **Domain managers** (`agents/domain_manager_agent.py`, `/api/managers/*`):
  tutoring_manager ("Dean"), wellness_manager ("Vita"), trading_manager
  ("Broker"), ops_manager ("Pilot"). Standard mesh intents: `delegate`
  (routes an intent to the right child - local via mesh, remote via
  AgentConnector), `health_report`, `run_qa`. `GET /api/managers/org`
  returns the full org tree; `GET /api/managers/{id}/team` its roster.
- **QA organisation** (`agents/qa_agent.py`, `/api/qa/*`): qa_manager
  ("Inspector") leads qa_tutoring/qa_wellness/qa_ops/qa_trading - each wraps the
  domain's workers in `scripts/qa`. `POST /api/qa/run-now {domain, mode}`,
  `GET /api/qa/report`, `GET /api/qa/workers`. Same workers the deploy
  gate runs.
- **Info hub** (`agents/info_hub_agent.py`, "Atlas", `/api/info/*`): central
  information router. `POST /api/info/route` accepts a `topic` /
  `capability` / `to_agent` / free `text` and forwards it to the owning
  agent via the mesh (falls back to the `data` agent). `GET
  /api/info/catalog` lists every agent's domain/manager/capabilities.
- **Deploy units** (`scripts/deploy_manager.py` + `scripts/deploy/units.py`):
  every stack deploys itself - `deploy.bat [--unit koko|neuraltrader|
  volatilityhunter|all]` (default `koko` ONLY). A unit owns its gates,
  archive, uploads, remote dir and compose project; siblings are never
  touched. `--dry-run` prints the plan. The visual org chart is
  `docs/agent_org.svg`, regenerated with `python scripts/build_org_chart.py`.

To add an agent: register it in `BUILTIN_AGENTS` (domain, manager, deploy
unit, display name), create its module/router, wire it in `main.py`, and add
a QA worker to its domain QA agent in `scripts/qa/registry.py`.

## Scout Ideas (social collection agent)

`agents/scout_ideas_agent.py` collects investment-related posts/articles on a
schedule (default twice daily, `SCOUT_DIGEST_HOURS`), dedupes them in
`scout_items`/`scout_source_state`, summarizes with the LLM, and delivers the
digest through the messenger agent. Endpoints: `POST /api/scout/run-now`,
`GET /api/scout/items`, `GET /api/scout/status`.

Configuration is entirely env-driven; a source that is not configured is
skipped silently:

```powershell
# Telegram user client - a bot cannot read the user's subscriptions, so this
# requires api_id/api_hash from https://my.telegram.org plus a StringSession
# generated once via: python scripts/scout_telegram_auth.py
$env:SCOUT_TELEGRAM_API_ID = "..."
$env:SCOUT_TELEGRAM_API_HASH = "..."
$env:SCOUT_TELEGRAM_SESSION = "..."   # keep secret - it is a login credential
$env:SCOUT_TELEGRAM_CHANNELS = "@somechannel,@anotherchannel"

# RSS / newsletters (no auth needed)
$env:SCOUT_RSS_FEEDS = "https://feed1.example.com/rss,https://feed2.example.com/atom"

# Discord - only works with a regular guild bot invited by a server admin.
# There is no ToS-compliant way to read a personal Discord account (self-bots
# get accounts banned).
$env:SCOUT_DISCORD_BOT_TOKEN = "..."
$env:SCOUT_DISCORD_CHANNEL_IDS = "123456789012345678,234567890123456789"

# Schedule (defaults shown)
$env:SCOUT_DIGEST_ENABLED = "1"
$env:SCOUT_DIGEST_HOURS = "8,20"
$env:SCOUT_DIGEST_MINUTE = "15"

# Deep-research pipeline (optional but recommended). When GEMINI_API_KEY is
# set, the digest switches from a plain summary to a 2-stage pipeline:
# (1) a cheap LLM extracts concrete asset candidates + their source channels;
# (2) each top candidate (default 8, SCOUT_RESEARCH_MAX_IDEAS) is researched by
# Gemini with Google Search grounding - fundamentals, technicals, analyst
# ratings, recent reports - and the digest shows a verdict (מומלץ/זהירות/לא
# מומלץ) + numeric reasoning + the originating Telegram channel.
# Get a key at https://aistudio.google.com (free tier is enough).
$env:GEMINI_API_KEY = "..."
$env:SCOUT_GEMINI_MODEL = "gemini-2.5-flash"
$env:SCOUT_RESEARCH_MAX_IDEAS = "8"
```

Items stay `digested=0` when the Telegram send fails, so the next run retries
them instead of losing them silently.

The digest format is Hebrew and includes per idea: asset name, verdict with
emoji, the source's direction, the research reasoning with concrete numbers,
confidence level, and `📌 ערוץ:` with every channel that mentioned the asset.
It is informational only, not investment advice.

## Full QA Bot (pre-deploy gate)

`scripts/simulate_children.py` is a complete QA bot: it role-plays all 4 kids (ליבי/לביא/ינאי/נויה, with age-appropriate LLM personas) against the REAL system and checks everything end-to-end. Sections:

- `smoke` — endpoint health, PIN auth (positive+negative), latency budgets. No LLM cost, run it always.
- `chat` — English free-chat per kid via /api/tutor/english: Hebrew-first opening, gender-consistent address, immersion ratio vs demonstrated level, no colors-by-default, task-ended turns, garbled kid-speech acceptance (Lavi's קר/car).
- `math` — math chat per kid via /api/tutor/chat: same checks + no English leaking into math.
- `lessons` — structured lesson flow: fetch slides, answer every slide (real answers from the lesson JSON), complete, verify stars/completion, rewards endpoint sanity.
- `perf` — latency report (median/p95/max) for every request; budgets: 5s non-LLM, 45s chat.

```powershell
python scripts/simulate_children.py                  # full run (~2-4 min, a few cents)
python scripts/simulate_children.py --section smoke  # fast pre-check, free
python scripts/simulate_children.py --kids ליבי --turns 6 --verbose
```

Run before every deploy alongside the mock suite. Non-zero exit = do not deploy.

**QA isolation (mandatory):** both QA bots snapshot the sqlite databases
(`DATABASE_URL`, `TUTOR_HISTORY_DATABASE_URL`; the meal bot already uses a
temp nutrition DB) into a temp dir via `scripts/qa_scratch.py` BEFORE
importing the app, and run against the copies. Never bypass this: a bot run
writes chat history, points, mastery, wallet and lesson state, and on 6.12
a pre-isolation run filled the real logs with bot conversations under all
four kids' names - it read as real usage when no child had touched Koko.

## Meal Coach QA bot (pre-deploy gate)

`scripts/simulate_meal_flow.py` role-plays the whole nutrition flow: the ADMIN
coach's one-time setup (profile, draft, validate, approve, publish) and the
child's daily use (planned meal, alternatives, session rejects/missing
ingredients, dislikes, saved meals, honest eating log, corrections/voids,
health blocks) plus a Playwright UI walk and a seeded `persona` section
(P-checks: CoachPersona + ChildPersona replay a realistic week while an
invariant oracle re-checks state after every mutating action). Assertions
C1-C8 (coach), K1-K12 (child) and L1-L5 (live assistant) map to DESIGN
B01-B12/§10/§12.

```powershell
python scripts/simulate_meal_flow.py               # coach + child + ui + persona (no LLM cost)
python scripts/simulate_meal_flow.py --section coach
python scripts/simulate_meal_flow.py --section persona --seed 7
python scripts/simulate_meal_flow.py --section llm # live LLM, costs a little
python scripts/simulate_meal_flow.py --base-url http://localhost:8000
```

### Postgres lane (mandatory before deploy - production runs Postgres)

The suite and QA bot default to SQLite, which cannot catch PG-only defects
(DDL type names, transaction-local RLS `app.client_id` lost after a
commit/rollback). Both shipped broken once and were caught only here. Run
`tests/test_meal_coach.py` against a throwaway database in the local
`koko-pg-local` container (port 55432), never the dev `nutrition` DB:

```bash
docker exec koko-pg-local sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE nutrition_qa OWNER koko_owner" && psql -U "$POSTGRES_USER" -d nutrition_qa -c "GRANT USAGE ON SCHEMA public TO koko_app; ALTER DEFAULT PRIVILEGES FOR ROLE koko_owner IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO koko_app; ALTER DEFAULT PRIVILEGES FOR ROLE koko_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO koko_app;"'
NUTRITION_DATABASE_URL="postgresql+asyncpg://koko_app:<NUTRITION_APP_PASSWORD>@localhost:55432/nutrition_qa" NUTRITION_ADMIN_DATABASE_URL="postgresql+asyncpg://koko_owner:<NUTRITION_OWNER_PASSWORD>@localhost:55432/nutrition_qa" python -m pytest tests/test_meal_coach.py -q
docker exec koko-pg-local sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE nutrition_qa"'
```

Recreate the database rather than `DROP SCHEMA` - dropping the schema also
drops the default privileges and every test fails with permission denied.
Code that commits or rolls back and then keeps querying must call
`nutrition_db.bind_rls_actor(db, user_id)` again.

Meal QA persona P11 injects a delayed eating request to catch timing races.
Wait for the eating-event POST response and the exact eaten-card button
state, not a fixed sleep after clicking. The check still requires HTTP 200,
only the undo-report action, and the eaten status text.

Default mode uses a fresh temporary nutrition SQLite DB in-process;
`--section llm` / `--live` makes real LLM calls. Run before every deploy
alongside the mock suite and `simulate_children.py`. Non-zero exit = do not
deploy. Never loosen an assertion to go green — fix the defect and add a
regression in `tests/test_meal_coach.py`.

## Study materials (exam-prep file upload)

`study_materials.py` powers exam prep: a child uploads a school file (PDF /
PPTX / DOCX / txt, up to 10MB) right inside the math or English lesson, and
the tutor teaches it as a structured explain-then-quiz lesson. Extraction is
local and deterministic; the ONLY LLM call is a one-time condensation of
long documents (`CONDENSE_THRESHOLD` chars) into a Hebrew study guide capped
at `MAX_GUIDE_CHARS` - the guide, never the raw text, is what enters the
per-turn system prompt, so token cost stays flat. Multiple files may be
active per child+subject at once; the tutor works through them in upload
order.

Endpoints: `POST /api/tutor/materials` (multipart: file + child_name +
subject), `GET /api/tutor/materials?child_name&subject`,
`DELETE /api/tutor/materials/{id}`. Storage: `study_materials` table in the
tutor-history DB. Prompt injection: `_study_material_block()` in tutors.py
appends the guide + structured-lesson instructions to both tutors'
`generate_system_prompt` output. UI: the purple "העלאת קובץ ללימודה" button
in the lesson `.input-area` plus the `#materials-bar` chip strip (list /
remove). NOTE the hidden file input must stay `position:fixed` like
`#voice-file-input` - `left:-9999px` on a page-level RTL element causes
horizontal overflow at 320px.

Deterministic tutor-trigger injections (`_difficulty_drop_signal`,
`_english_question_in_math`): when the static prompt rules keep being
violated stochastically by the LLM, a "בדיקת מערכת" block is appended to the
system prompt on the exact trigger turn. Same pattern as
`_transcript_needs_repeat` - prefer this over loosening a QA assertion.

Tests: `tests/test_study_materials.py` (extraction, condensation fallback,
CRUD, endpoints, injection, retry-on-broken-completion).

PDF font regression: `pypdf==6.6.0` can silently return empty text from
readable PDF pages when a font descriptor lacks `/FontBBox`, including
text inside Form XObjects. Version 6.6.1 contains the upstream fix; do not
restore the broken pin. The study-material tests generate a minimal PDF
with that structure and exercise both extraction and the upload endpoint,
without committing private school documents.

LLM decoding layer (`extract_with_llm`): when deterministic extraction
yields under `MIN_MEANINGFUL_CHARS`, the upload is decoded once by the LLM
- audio clips (mp3/m4a/wav/ogg/webm/mp4) go through the existing
`tutors.transcribe_audio` pipeline, and images / scanned PDFs / image-only
pptx/docx go through vision OCR (`_vision_ocr`, `BaseAgent._call_llm` with
image_url parts; PDFs rendered to PNGs via pypdfium2, capped at
`MAX_OCR_PAGES`, batched `OCR_IMAGES_PER_CALL` per request). A PDF the
text-parser cannot even open still gets an OCR attempt before the 422.
Tests mock `_vision_ocr`/`transcribe_audio` - never hit the real API.

## Land Acquisitions agent

`agents/land_acquisitions/` is an isolated built-in agent (registered as
`land_acquisitions`, router `/api/land/*`, parent/admin only). It runs US
vacant-land acquisitions: a deterministic GIS/buy-box pre-mail filter for
Highlands County parcels, a Florida 67-county FDOR NAL/SDF liquidity scan,
and a Google Sheets handoff. All financial/filter logic is deterministic —
the optional LLM pass (`OPENAI_API_KEY`, `LAND_LLM_MODEL`, default
`gpt-6-luna`) only reads listing notes for red flags and writes a Hebrew
DD summary.

Runtime state and inputs live under `data/` (never commit):
`LAND_DATA_DIR` (default `data/land`) holds `state.json`,
`listings_inbox.csv`, and `fdor/` for official NAL/SDF files;
`LAND_GIS_CACHE_DB` (default `data/gis_cache.db`) caches successful GIS
lookups only. Outputs go to `LAND_OUTPUT_DIR` (default `outputs/`; the
container sets `/app/data/land/outputs` so they survive redeploys).
Shipped seed mail CSVs live in `agents/land_acquisitions/seed/` — not in a
dir named `data`, which deploy.bat excludes.

Endpoints: `GET /api/land/status`, `POST /api/land/run-highlands-filter`
(`?wait=true`, body `{"limit": N}`), `POST /api/land/scan-fl-counties`,
`POST /api/land/sync-sheets`, `POST /api/land/run-nightly`,
`GET /api/land/download/{highlands_clean|top5_summary|counties_ranked}`.
CLI mirror: `python -m agents.land_acquisitions run-highlands-filter
[--limit N] [--budget-min M] | scan-fl-counties | sync-sheets | nightly`.
Nightly schedule: `LAND_NIGHTLY_ENABLED` (1), `LAND_NIGHTLY_HOUR_UTC` (5),
`LAND_NIGHTLY_MINUTE` (0). The nightly filter stage is capped by
`LAND_NIGHTLY_FILTER_BUDGET_MIN` (default 15 min); parcels not fully
resolvable from `data/gis_cache.db` when the budget expires come out
UNVERIFIED `time_budget` and are retried next run. EPQS slope calls run
~15 s each, so the FIRST cold run should be done manually (button or CLI,
no budget) to warm `data/gis_cache.db` — afterwards nightlies are fast.

Sheets: `GOOGLE_SHEET_ID` (default built-in), `GOOGLE_SERVICE_ACCOUNT_JSON`
(JSON string or path). Only Tab 1 and Tab 4 are ever written; Tab 4 stays
disabled until `LAND_TAB4_SYNC_ENABLED=1` (layout pending owner
confirmation). Missing credentials make the sync job "skipped", not an
error.

FEMA NFHL's primary endpoint resets TLS from non-US IPs, so flood lookups
fall back to an Esri mirror (`LAND_FEMA_FALLBACK_URL`, default the reduced
USA flood hazard layer) with a per-run circuit breaker; results record
`flood_source` and lookup failures produce UNVERIFIED, never a guessed
PASS.

Tests: `python -m pytest tests/test_land_acquisitions.py -q` (fully mocked
GIS/Sheets, no network).

## Land Acquisitions standalone page (/land)

`static/land.html` is a dedicated parent/admin workspace for the land agent
only — pipeline explanation, job status/actions, live buy-box parameters
(`GET /api/land/config`), the Highlands parcels table with full-audit vs
mail-ready tabs (`GET /api/land/parcels?source=audit|clean`), the county
ranking (`GET /api/land/counties`) and the listings audit
(`GET /api/land/listings`). All read-only endpoints degrade to empty rows
(HTTP 200) when output CSVs do not exist yet. The page reuses the
`app_pin` localStorage key and `x-app-pin` header like the dashboard; the
admin grid card in index.html navigates there. The compact land panel in
`static/dashboard.html` still exists unchanged.


## OpenAI model migrations (shutdown dates)

Official source: https://developers.openai.com/api/docs/deprecations

| Model | Where used | Shutdown | Replacement |
|---|---|---|---|
| `gpt-4o` | THE TEACHING BRAIN - primary tutor model | **2027-01-14** | DONE 2026-12-08: `PRIMARY_MODEL="gpt-6-luna"` in tutors.py |
| `gpt-4o-mini` | tutor fallback, study-material condensation, memory summaries, scout digests | **2027-01-14** | DONE 2026-12-08: callers use `gpt-6-luna`; the fallback tier is `gpt-6.2-sol` (`FALLBACK_MODEL`) |
| `tts-1` | fallback TTS | 2027-01-06 | DONE 2026-12-08: migrated to `gpt-audio-1.5` via chat completions audio modality (NOT deprecated) |
| `whisper-1` | child speech transcription | 2027-02-26 | DONE 2026-12-08: primary is `gpt-transcribe`; whisper-1 remains ONLY as the BadRequestError fallback - remove that branch after its shutdown |

### Post-migration validation (mandatory before deploy)

- DONE: model swap (tutors.py constants + call sites, study_materials.py via
  defaults, memory/scout/meal/orchestrator calls via `call_llm` defaults,
  land `LAND_LLM_MODEL` default, QA-bot personas) and the mock test suite.
- DONE 2026-12-08: teaching quality is model-dependent, so the full QA gate
  was re-validated against the real models - `simulate_children.py` ALL PASS,
  `simulate_meal_flow.py` ALL PASS, mock suite 518/518, Postgres lane 76/76.
  The new stochastic-compliance failures got new deterministic guards (the
  reasoning-headroom fix, task-ending injection, English-drought guard).
- NOTE: `gpt-6-luna`/`gpt-6.2-sol` are in `_NEWER_MODELS` - every call uses
  `max_completion_tokens` and no temperature override.
- Deploy only after both QA bots pass.

### Notes from the 2026-12-08 session

- `gpt-audio-1.5` TTS fallback was NEVER verified against the real API (tests
  are mocked). If ElevenLabs fails and the fallback fires with weird speech,
  check the verbatim-reading system prompt first.
- Everything is still uncommitted in git - commit soon.


### Migration status update (2026-12-08, DONE + all gates green + DEPLOYED)

Model swaps DONE: PRIMARY_MODEL=gpt-6-luna, FALLBACK_MODEL=gpt-6.2-sol, both in
_NEWER_MODELS; scout/land/simulate_children use gpt-6-luna; transcription
primary=gpt-transcribe (whisper-1 legacy fallback kept). gpt-6-luna is a
REASONING model (default effort medium) - latency rose noticeably in QA;
consider reasoning_effort tuning if production feels slow.

Reasoning-model fixes that were required (all in tutors.py unless noted):

- `_build_completion_kwargs` adds REASONING_HEADROOM (1200) on top of the
  caller's max_tokens for _NEWER_MODELS. Root cause verified live: luna burned
  all 450 completion tokens on reasoning -> finish_reason=length, empty reply
  (~40% of calls). Insight extraction and default callers were equally starved.
- Task-ending guard: when the previous assistant reply lacks a task/question
  (heuristic `_reply_lacks_task`), a "בדיקת מערכת" injection demands a concrete
  task - added to BOTH tutors. Skipped on lesson openings (empty history).
- English drought guard for high tiers symmetric to the existing low-tier
  guard (uses `_turns_without_english` + stop-request detector).
- simulate_children.py: the session-reopen probe POST is bucketed "chat" not
  "non_llm" (ASGITransport waits for the background update_tutor_memory LLM
  summary, which is LLM-paced on a reasoning model). perf_report() now prints
  its fail strings - latency failures were previously counted but invisible.

Validation (2026-12-08): 518/518 mock tests PASS; children QA bot ALL PASS
(exit 0); meal QA bot ALL PASS; Postgres lane test_meal_coach.py 76 PASS.
Known noise, not a defect: update_tutor_memory sometimes logs "Discarding
invalid profile summary" - the validator correctly rejects meta-responses
from the new model and keeps the old summary.

## Server-managed adaptive tutoring

`adaptive_learning.py` handles chat requests with `adaptive_learning=true` (the
kids UI sends this flag). Legacy API requests and uploaded-study-material
sessions retain their existing path. The `tutor_learning_tasks`,
`tutor_learning_evidence`, and `tutor_learning_turns` tables are additive;
never backfill them from historical points, LLM summaries, or client-reported
mastery. Only issued server tasks with deterministically checked answers
contribute evidence. Task ownership, revision checks, and request keys prevent
cross-child grading and duplicate evidence. Raw answers stay in `chat_history`;
evidence links to the answer message rather than copying it into analytics.

Internal difficulty steps are task-family levels, NOT school grades or CEFR.
Hints, worked-answer repetition, and the visual solver are assisted evidence;
voice transcripts do not establish spelling or acoustic pronunciation quality.
Legacy games/slide progress remains separate from this verified chat ledger.

Regression tests: `python -m pytest tests/test_adaptive_learning.py -v`.
The existing live QA bot accepts `--adaptive` to exercise the new chat path
with the same assertions and scratch-DB isolation. Before rollout, run both
`python scripts/simulate_children.py` and
`python scripts/simulate_children.py --adaptive` after explicit approval for
live LLM calls, alongside the existing deployment gates. Neither live run is
replaced by the mocked adaptive tests.

Adaptive guardrails verified by live QA: reopening an unanswered task is a
short deterministic nudge with the same task ID, never another LLM greeting.
`_difficulty_drop_signal` switches math to a fresh, supported level-1 task
and a verified worked example without asking the model to redraw a hard grid.
Pre-A (or kindergarten without placement) stays in single-word vocabulary
until independent evidence supports internal vocabulary step 3; coaching
sentences are rejected during that stage. These are challenge thresholds,
not automatic course promotion. Fill-in-the-blank imperatives count as tasks
only with an actual blank; praise alone still fails the task-presence check.
The Windows WebKit voice regression supplies a scoped MediaSource mock where
native MSE is absent, so its injected stream failure actually exercises retry;
production browsers without MSE keep the normal blob playback fallback.

## Relocate USA agent

`agents/us_relocation/` implements Yaniv's personal US relocation agent
(`us_relocation_agent`, shown as "Relocate USA"). It scans configured public
job sources daily at 19:00 Asia/Jerusalem and polls the monitoring Gmail
account every five minutes. Required matching evidence is fail-closed: both
explicit employer work-visa sponsorship and explicit international relocation
assistance must be present; generic domestic relocation goes to clarification,
and missing evidence rejects the posting. KLA internal-track jobs stay manual.

Endpoints are under `/api/relocation/*`; the standalone management page is
`/relocation` (`static/relocation.html`) and the dashboard links to it for
parent/admin roles. Telegram callbacks use the `r:` prefix and are routed by
`agents/messenger_agent.py`; outbound messages use `telegram_delivery.py`'s
agent header. Draft replies are English-only Gmail drafts. There is
intentionally no Gmail send method.

Real ATS submission is supported only for Greenhouse/Lever-hosted forms and
only after an explicit single-job or frozen-list batch approval. Unknown
required fields, CAPTCHA/login, unsupported ATS hosts, and unverifiable
confirmation fail closed to `manual_required`; `submitted` is recorded only
after a submission confirmation is detected. The agent never retries a
submission after ambiguous confirmation.

Configuration lives in `.env.example` under `RELOC_*`/`GMAIL_*`. Generate the
local Gmail OAuth values with `python scripts/relocation_gmail_auth.py
--write-env`; the refresh token is written only to `.env`. The focused mock
tests are `python -m pytest tests/test_us_relocation.py -q`; the full
pre-change gate remains `python -m pytest tests -v --ignore=tests/test_live_llm.py`.

## QA manager and workers

`python scripts/qa_manager.py` is the platform QA manager. Every registered
agent owns a `CompositeQAWorker`; a composite is itself a `QAWorker`, so QA
managers can delegate to other QA managers without special-casing the tree.
Current agents:

- `koko_tutors` -> `simulate_children.py` (`mock` = smoke; `live` = paid child simulation)
- `meal_coach` -> `simulate_meal_flow.py` (`mock` = coach/child/persona; `full`/`ui` = browser; `live` = assistant LLM)
- `us_relocation_agent` -> `simulate_relocation_flow.py` (`mock` = API, seeded scan, approvals, Gmail fakes; `ui`/`full` = browser; `live` = draft LLM)

Commands:

```powershell
python scripts/qa_manager.py --list
python scripts/qa_manager.py --agent us_relocation_agent --mode mock   # free
python scripts/qa_manager.py --agent us_relocation_agent --mode ui     # local Chrome
python scripts/qa_manager.py --agent all --mode mock                   # all free workers
python scripts/qa_manager.py --agent all --mode live                   # explicit paid LLM runs
```

`deploy.bat` runs `--agent all --mode mock` by default after pytest; set
`DEPLOY_QA_MOCK=0` only for an explicitly diagnosed QA-harness infrastructure
issue, never to skip a real product failure.

`simulate_relocation_flow.py` uses scratch sqlite DBs, local Gmail/ATS fakes,
and seeded postings. It exercises RBAC, strict visa+international-relocation
classification, fingerprint dedupe, Telegram payloads, clarification/rejection,
manual-only ATS, single/batch/expired approvals, Gmail cursor dedupe, English
draft creation, the no-send invariant, and the `/relocation` browser page.
Modes other than `live` never call OpenAI or external services. The UI section
uses installed Chrome (`channel="chrome"`), matching `check_mobile.py`.
