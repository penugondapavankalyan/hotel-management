# Hotel Agent — Implementation Plan

Source of truth: "CBIT PTE LTD • Run the hotel for a day" (PDF) plus decisions confirmed in planning chat.

## 1. Top-Level Overview

**Goal.** A single autonomous Python program, built on FastAPI, that runs a 20-room hotel through the hotel system's REST API for one hotel day (06:00–22:00). It reacts to events (bookings, arrivals, check-outs, guest messages, cleaning/repair completions) and decides: which room each guest gets, when to clean, when to repair, and how to reply to messages.

**Confirmed decisions**

| Topic | Decision |
|---|---|
| Language | Python 3.11+ |
| Framework | **FastAPI served by uvicorn is the application runtime for the whole project** (confirmed by user). The app is created by `create_app(settings)` in `main.py`. Every long-lived component (hotel API client, Ollama client, DB engine, event-loop background task) starts and stops in the FastAPI `lifespan`. Shared components live on `app.state`. Any HTTP endpoints the project exposes are FastAPI routes, which currently means only `GET /health` |
| Architecture | One modular-monolith package `src/hotel_agent/`, one process, one entry point, a sub-package per subsystem |
| Local DB | SQLite via async SQLAlchemy ORM with the `aiosqlite` driver (confirmed by user). DB file path in `configurations.json`. Engine and session factory are created in the FastAPI `lifespan` |
| LLM | Ollama Cloud (`https://ollama.com`), small instruct model (~3–8B), model name in `configurations.json`; API key and base URL in `.env` |
| LLM use | (a) interpret booking comments into room preferences, (b) classify messages (`topics`, `escalate`) and draft a short reply. Code guardrails + rule-based fallback if LLM fails |
| Secrets | `.env` only: hotel API base URL + key, Ollama base URL + key. `.env.example` committed |
| Config | Non-secret tunables in `configurations.json` |
| Requirements file | `requirements.txt` with pinned dependencies only |
| Mid-day notice | **Out of scope.** `notice` events are only logged, with no action taken |
| User roles (manager/guest) | **Out of scope** for now. No manual-change interface |
| Tests | **Out of scope** for now |
| Polling | Configurable (`poll_interval_seconds`, default 1s for `/events`); `/rooms` fetched only when needed; token-bucket limiter keeps requests under 5/s; hotel-time to real-time ratio measured at runtime and logged. Defaults to be confirmed after first practice run |

**Why a modular monolith.** The workload is one polling loop against one API with at most 5 requests/second. Separate services would add network, process, and deployment overhead with no benefit. Sub-packages keep each subsystem isolated and replaceable.

### Domain rules taken from the PDF
- 20 rooms, 4 floors. Floor = first digit of the room number (304 is floor 3).
- Last digit 1 or 2 is single, 3 or 4 is double, 5 is family. A guest may get a bigger room than booked, never smaller.
- Confirmed by user: a booking with `children` > 0 needs a family room (type 5).
- `step_free` guests must be on floor 1.
- Room given to an arriving guest must be free, clean, and suitable. A guest with no room waits 30 hotel minutes, then leaves.
- Booking comments that affect suitability must be followed.
- A room is dirty after check-out. Clean within 4 hours. 2 cleaners, 30 min per room. Never send a cleaner into an occupied room.
- Reply to every message within 2 hours, or 30 minutes if someone could get hurt. Each message can be replied to once.
- Broken item in a room: send the repair person within 2 hours. One repair person, 45 min per job.
- Don't move guests without a good reason.
- Only a manager can agree to a refund. Never promise one. `escalate=true` when the guest wants money back or someone could get hurt, otherwise `false`.
- Reply `topics` (list, all that apply): `room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`.
- API: base `https://ai-interview.azzurrohotels.com:3007/api/hotel/v1`, header `Authorization: Bearer KEY`, JSON, every answer has `hotel_time`, max 5 requests/second, "old system, treat with care".
- Endpoints: `GET /status`, `GET /rooms`, `GET /bookings` (refreshed hourly, may be stale), `GET /events?after=N` (max 50 per call, use `next` value), `POST /assign {booking_id, room}` (does not validate, and moves a staying guest), `POST /clean {room}`, `POST /repair {room}`, `POST /reply {message_id, text, topics, escalate}`.
- Event types: `booking.created`, `booking.changed`, `booking.cancelled`, `guest.arrived`, `guest.checked_out`, `message.received`, `cleaning.finished`, `repair.finished`, `notice`.
- Scoring: arriving-guest rooms 30, following comments 15, cleaning 10, messages and repairs 20, notice 25 (notice is deliberately skipped for now).

### Room assignment design (confirmed)
1. On `booking.created` / `booking.changed`: assign immediately from current conditions. Prefer a room that is free and clean now and fits the guest. Use the smallest suitable type, floor 1 for `step_free`, and apply the comment preference.
2. Fallback only when no such room exists: choose a room whose current guest checks out before the arrival time (`checkout_due`), and schedule cleaning so it is clean before arrival.
3. On `guest.arrived`: re-check. Re-assign if the room is invalid, or if a better room is available. A move happens only with good reason, as the brief says not to move guests needlessly.
4. A single validator runs before every `POST /assign` (the API does not check). It rejects bad choices with error codes: `ROOM_OCCUPIED`, `ROOM_DIRTY`, `ROOM_TOO_SMALL`, `STEP_FREE_VIOLATION`, `ROOM_RESERVED`, and so on.
5. On `booking.cancelled`: release the reservation and re-evaluate waiting bookings.

### Target layout

```
hotel-management/
├── .env.example
├── .gitignore
├── configurations.json
├── requirements.txt
├── README.md
├── hotel-agent-plan.md
└── src/hotel_agent/
    ├── main.py                 # FastAPI app factory (create_app), lifespan wiring, uvicorn entry point
    ├── config/                 # loads .env + configurations.json, validates
    ├── api/                    # HTTP client, rate limiter, response schemas
    ├── db/                     # SQLAlchemy engine, models, repositories
    ├── domain/                 # room model, rules, validator, error codes
    ├── services/               # allocator, cleaning, repair, messaging
    ├── llm/                    # Ollama client, prompts, classifier, guardrails, fallback
    └── core/                   # event loop, event dispatcher, logging
```

### Efficiency principles
- Event-driven. Poll `/events` only, and read `/rooms` or `/bookings` on demand or hourly for reconciliation.
- Local SQLite state is the working copy, so decisions don't need repeated API reads.
- One LLM call per comment and per message, short prompts, JSON-only output, low token limits, a cache keyed on text, and a short timeout before falling back to rules.
- Single `httpx` client with connection reuse. Token-bucket limiter shared by all callers.
- Idempotency: persist the event cursor and replied message IDs so a restart doesn't duplicate replies or actions.

---

## 2. Sub-Tasks

Each sub-task is independent and reviewable, and runs in order.

### Sub-Task 1 — Project scaffold, configuration, secrets
- **Intent:** Establish the layout, tooling, and config handling that every other task depends on.
- **Expected Outcomes:** `python -m hotel_agent` starts, loads config, and fails fast with a clear message if a required secret or setting is missing. No secret appears in the repo.
- **Todo List:**
  1. Create the `src/hotel_agent/` package skeleton from the layout above.
  2. Create `.env.example` with: `HOTEL_API_BASE_URL`, `HOTEL_API_KEY`, `OLLAMA_BASE_URL`, `OLLAMA_API_KEY`. Leave real values out.
  3. Create `configurations.json` for non-secrets: poll interval, rate limit (≤5/s), LLM model name, LLM timeout and max tokens, DB path, log level, SLA values (clean 4h, message 2h, safety 30min, repair 2h, cleaner count 2, clean 30min, repair 45min, arrival wait 30min), hotel-day start and end.
  4. Implement a typed config loader that merges `.env` and `configurations.json` and validates them.
  5. Create `requirements.txt` with pinned dependencies (`fastapi`, `uvicorn`, `httpx`, `SQLAlchemy`, `python-dotenv`, `pydantic`).
  6. Extend `.gitignore` for the SQLite DB file and logs. `.env` is already ignored.
- **Relevant Context:** `.gitignore` already ignores `.env`. The repo currently has only `README.md` and `.gitignore`.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Run: `PYTHONPATH=src python -m hotel_agent` from the repo root. Dependencies were installed into the user's test venv `~/test` (Python 3.15) and nowhere else, so use `PYTHONPATH=src ~/test/bin/python -m hotel_agent`.
  - Pinned versions: `fastapi==0.166.0`, `uvicorn==0.56.0`, `httpx==0.29.0`, `SQLAlchemy==2.1.10`, `python-dotenv==1.2.4`, `pydantic==2.14.4`.
  - Config API: `from hotel_agent.config import load_settings, Settings, ConfigError`. `load_settings()` returns a frozen `Settings` object. Secrets are in `settings.secrets` (`hotel_api_base_url`, `hotel_api_key`, `ollama_base_url`, `ollama_api_key`; the keys are `SecretStr`, so call `.get_secret_value()`). Other fields: `poll_interval_seconds`, `rate_limit_per_second` (validated 1–5), `llm.{model,timeout_seconds,max_tokens}`, `db_path` (resolved against the project root), `log_level`, `sla.*` (minutes, plus `cleaner_count`), `hotel_day.{start,end}` (`datetime.time`).
  - Real environment variables override `.env`. Blank values count as missing. Unknown keys in `configurations.json` are rejected. On error, `main()` prints the problem to stderr and exits with code 2.
  - `configurations.json` has `llm.model` set to the placeholder `CHANGE_ME_OLLAMA_MODEL` (open item 1). It must be set before Sub-Task 5.
  - Framework: FastAPI served by uvicorn is the confirmed runtime for the whole project. `main.py` has `create_app(settings)` with a `lifespan` hook (settings stored on `app.state.settings`) and a `GET /health` endpoint. `main()` validates config first (exit 2 on error), then runs uvicorn on `server.host`/`server.port` from `configurations.json` (default `127.0.0.1:8000`). Sub-Task 2+ must start and stop components (API client, DB, event-loop task) inside `lifespan` and keep them on `app.state`. Sub-Task 9 owns the loop.
  - Sub-packages `api`, `db`, `domain`, `services`, `llm`, `core` hold only docstring-only `__init__.py` files.
  - `.gitignore` now ignores `*.sqlite3*`, `*.db*`, and `logs/`. `*.log` was already ignored. The default DB path is `hotel_agent.sqlite3` in the repo root.
  - Sub-Task 2 can read the base URL and key from `settings.secrets`, and the rate limit and poll interval from `settings`.

### Sub-Task 2 — Hotel API client and rate limiting
- **Intent:** One safe, reusable gateway to the hotel API.
- **Expected Outcomes:** Typed methods for all 8 endpoints. Requests never exceed the configured rate. Errors are handled consistently, and the last `hotel_time` is exposed.
- **Todo List:**
  1. Build the `httpx.AsyncClient` with the Bearer header taken from `.env`, created and closed in the FastAPI `lifespan` and stored on `app.state`.
  2. Add the token-bucket limiter, shared across calls.
  3. Define response schemas for rooms, bookings, events, and status.
  4. Implement `get_status`, `get_rooms`, `get_bookings`, `get_events(after)`, `assign`, `clean`, `repair`, `reply`.
  5. Add timeout and bounded retry with backoff for transient failures only. Never blindly retry non-idempotent POSTs.
  6. Track the hotel-time to real-time ratio and log it.
- **Relevant Context:** API section of the PDF. Booking report is stale by design, so events are the primary source.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/api/`: `client.py` (`HotelApiClient`), `rate_limiter.py` (`TokenBucketRateLimiter`), `schemas.py`, `errors.py`. The package `__init__` exports `HotelApiClient`, `HotelApiError`, `HotelApiTransportError`, `HotelApiResponseError`, `TokenBucketRateLimiter`. Schemas and constants are imported from `hotel_agent.api.schemas`.
  - Lifecycle: `lifespan` in `main.py` creates `app.state.hotel_client = HotelApiClient(settings)` and closes it with `aclose()` on shutdown. Get it with `request.app.state.hotel_client`, or pass the instance to services.
  - Methods (all `async`): `get_status()`, `get_rooms()`, `get_bookings()`, `get_events(after=None)`, `assign(booking_id, room)`, `clean(room)`, `repair(room)`, `reply(message_id, text, topics, escalate)`. GETs return `StatusResponse` / `RoomsResponse` / `BookingsResponse` / `EventsResponse`; POSTs return `ActionResponse`. `reply` raises pydantic `ValidationError` (a `ValueError`) before any request if a topic is outside `ALLOWED_REPLY_TOPICS`.
  - Schemas are tolerant: `extra="allow"`, almost all fields optional, raw values kept (`hotel_time`, `arrival_time`, `checkout_due`, `occupied_by`, `occurred_at` are typed `Any`). `EventType` and `ReplyTopic` are `StrEnum`s; `Event.type` is a plain `str`, so compare with `EventType.X` (equal to the string).
  - **Assumed, unconfirmed response shapes** (verify on the first practice run, then tighten): the list keys are `rooms`, `bookings`, `events`. If the real API returns a bare list or other keys, fix `RoomsResponse` / `BookingsResponse` / `EventsResponse` in `schemas.py` only. A bare JSON list would currently fail validation with `HotelApiResponseError`.
  - **Open Item 4 handling:** the `/events` cursor name lives only in `EVENTS_CURSOR_FIELD = "next"` in `schemas.py` (with a TODO). `EventsResponse.next_cursor` returns it or `None`. Callers should use `next_cursor`, never the field name. Open Item 3 (formats) is untouched.
  - Rate limiting: one `TokenBucketRateLimiter(settings.rate_limit_per_second)` per client, capacity 1 (evenly spaced, no bursts), asyncio-lock based, FIFO. Every HTTP attempt, including retries, takes a token. Verified: 20 concurrent acquires at 5/s took 3.8s with at most 5 in any 1s window.
  - Errors: `HotelApiError(status, body)` for non-2xx; `HotelApiTransportError` (subclass, `status=None`) for connect/timeout/network failures; `HotelApiResponseError` (subclass) for invalid JSON or schema mismatch. Retries (GET only): up to 3 retries (4 attempts) on transport errors, 5xx and 429, with exponential backoff (0.5s base, 8s cap, jitter, numeric `Retry-After` honoured and capped). Other 4xx are not retried. POSTs are sent exactly once and errors are raised; callers (Sub-Tasks 6-8) must decide how to handle a failed or ambiguous POST (for example reconcile via `/rooms` before repeating). Default timeout 10s. These are constructor keyword arguments (`timeout_seconds`, `max_retries`, `backoff_base_seconds`, `backoff_max_seconds`), not yet in `configurations.json`.
  - Hotel time: `client.last_hotel_time` is the raw value from the latest successful response. `client.hotel_time_ratio` (hotel seconds per real second) is `None` until measured. It is computed only if `hotel_time` is an ISO-8601 string (`datetime.fromisoformat`), relative to the first parsed sample, and only after at least 1s of real time. It is logged at INFO the first time and at DEBUG afterwards. Otherwise one INFO line says it was skipped. If the real format differs (Open Item 3), update `_parse_hotel_time` in `client.py`.
  - Logging: logger `hotel_agent.api`. The key is never logged. `httpx` itself logs request URLs (no headers) at INFO, which is chatty with 1s polling; consider raising `logging.getLogger("httpx")` to WARNING in the Sub-Task 9 logging setup.
  - Validated with a throwaway `httpx.MockTransport` script (deleted): routing, Bearer header, `after` query param, schema tolerance, topic validation, GET retry and exhaustion, POST never retried, 4xx not retried, ratio computation. App start and stop with a dummy `.env` confirmed (dummy `.env` removed). The real hotel API was not called. No tests were added (out of scope).

### Sub-Task 3 — Local database (SQLAlchemy + SQLite)
- **Intent:** Persist working state so decisions are fast and a restart is safe.
- **Expected Outcomes:** Tables created on first run. State survives restart, and no message gets a second reply.
- **Todo List:**
  1. Define models: `event_cursor`, `rooms`, `bookings` (with assigned room, status, preferences, arrival and checkout times), `messages` (with replied flag and deadline), `cleaning_tasks`, `repair_tasks`, `action_log` (audit of every API call and result).
  2. Create the engine and session factory, with SQLite pragmas for a single-writer workload (for example WAL).
  3. Add small repository functions so services never write raw queries.
- **Relevant Context:** Event cursor uses the `next` value from `/events`.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/db/`:
    - `models.py`: SQLAlchemy 2.0 typed `Mapped`/`mapped_column` models: `EventCursor`, `Room`, `Booking`, `Message`, `CleaningTask`, `RepairTask`, `ActionLog`.
    - `engine.py`: `create_db_engine(db_path)` (sets SQLite pragmas: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON` on connect), `create_session_factory(engine)` (returns `async_sessionmaker[AsyncSession]` with `expire_on_commit=False`), `init_db(engine)` (`Base.metadata.create_all`).
    - `repositories.py`: Async repository functions:
      - Cursor: `get_event_cursor(session)`, `set_event_cursor(session, cursor)`.
      - Rooms: `get_room(session, room_id)`, `list_rooms(session)`, `upsert_rooms(session, rooms, hotel_time=None)`, `update_room_status(session, room_id, *, clean=None, cleaner_inside=None, occupied_by=None, updated=None)`.
      - Bookings: `get_booking(session, booking_id)`, `list_bookings(session)`, `list_bookings_needing_room(session)`, `upsert_bookings(session, bookings, hotel_time=None)`, `set_assigned_room(session, booking_id, room)`, `set_booking_preferences(session, booking_id, preferences)`, `mark_booking_arrived(session, booking_id)`, `mark_booking_cancelled(session, booking_id)`.
      - Messages: `record_message(session, message_id, text, *, booking_id=None, received_at=None, deadline=None, topics=None, escalate=None)`, `get_message(session, message_id)`, `mark_message_replied(session, message_id, *, reply_text=None, topics=None, escalate=None)` (returns `False` if message was already replied to, guarding against duplicate replies; `True` otherwise).
      - Cleaning & Repair: `enqueue_cleaning_task(session, room, *, queued_at=None, deadline=None, priority=0)`, `list_cleaning_tasks(session, status=None)`, `update_cleaning_task_status(session, task_id, status)`, `enqueue_repair_task(session, room, *, queued_at=None, deadline=None, source_message_id=None)`, `list_repair_tasks(session, status=None)`, `update_repair_task_status(session, task_id, status)`.
      - Audit: `append_action_log(session, action, *, payload=None, result=None, error_code=None, ts=None)`, `list_action_logs(session, limit=100)`.
    - `__init__.py`: Re-exports all models, engine factory functions, and repository functions.
  - Lifecycle: `lifespan` in `main.py` initializes DB tables on startup via `init_db(engine)`, stores session factory at `app.state.db` (and `app.state.db_session_factory`) and engine at `app.state.db_engine`, and disposes `app.state.db_engine` on shutdown.
  - Pinned requirements added: `aiosqlite==0.22.1` and `greenlet==3.5.6`.
  - Validation: Tested via throwaway script verifying table creation, pragmas (WAL, synchronous=NORMAL, foreign_keys=ON), repository operations, idempotent reply guard, persistence across engine restart, and FastAPI app lifespan startup.

### Sub-Task 4 — Domain rules and assignment validator
- **Intent:** Encode hotel rules in one place that every assignment must pass.
- **Expected Outcomes:** A pure function returns OK, or an error code with a reason.
- **Todo List:**
  1. Room helpers: floor from the number, type from the last digit, and a type-rank order (single < double < family).
  2. Define the error-code enum (`ROOM_OCCUPIED`, `ROOM_DIRTY`, `ROOM_TOO_SMALL`, `STEP_FREE_VIOLATION`, `ROOM_RESERVED`, etc.).
  3. Implement the validator (free, clean, no cleaner inside, big enough, floor 1 if `step_free`, not reserved for an overlapping booking, preference constraints).
- **Relevant Context:** "The hotel" section of the PDF.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/domain/`:
    - `rooms.py`:
      - `RoomType(StrEnum)`: `SINGLE = "single"`, `DOUBLE = "double"`, `FAMILY = "family"`. Rank property: `SINGLE.rank == 1 < DOUBLE.rank == 2 < FAMILY.rank == 3`. Comparison operators (`<, <=, >, >=`) compare ranks.
      - `ALL_ROOMS: tuple[str, ...]`: Canonical tuple of all 20 rooms (`"101"` through `"405"`).
      - `list_all_rooms() -> list[str]`: Returns a copy of all 20 room numbers.
      - `is_valid_room(room: int | str | None) -> bool`: Checks whether room is in the 20-room set.
      - `floor_of(room: int | str) -> int`: Extracts floor from first digit (e.g. `304` -> `3`).
      - `type_of(room: int | str) -> RoomType`: Determines room type from last digit (1,2 -> SINGLE; 3,4 -> DOUBLE; 5 -> FAMILY).
      - `normalise_room_type(value: str | RoomType | Any) -> RoomType`: Case-insensitive, stripped normalisation to `RoomType`; raises `ValueError` on unknown value.
      - `needed_room_type(booked_type: str | RoomType, children: int | None = 0) -> RoomType`: Returns required type (user-confirmed rule: raised to `RoomType.FAMILY` if `children > 0`).
    - `errors.py`:
      - `AssignmentError(StrEnum)`: `ROOM_UNKNOWN`, `ROOM_OCCUPIED`, `ROOM_DIRTY`, `ROOM_TOO_SMALL`, `STEP_FREE_VIOLATION`, `ROOM_RESERVED`, `CLEANER_INSIDE`, `PREFERENCE_VIOLATION`. Each code has a `.message` property returning a human-readable explanation.
    - `validator.py`:
      - Dataclasses:
        - `RoomPreferences`: `floors_allowed`, `floors_avoided`, `min_floor`, `max_floor`, `preferred_rooms`, `avoid_rooms`, `quiet`.
        - `BookingNeeds`: `room_type`, `children: int = 0`, `step_free: bool = False`, `guest: str | None = None`, `booking_id: str | None = None`.
        - `RoomState`: `room: str`, `clean: bool | None = True`, `cleaner_inside: bool | None = False`, `occupied_by: str | None = None`, `floor: int | None = None`, `type: str | RoomType | None = None`.
        - `ValidationResult`: `ok: bool`, `error: AssignmentError | None`, `reason: str | None`. Factory methods: `ValidationResult.success()`, `ValidationResult.failure(error, reason)`.
      - Functions:
        - `validate_assignment(booking_needs, room_state, reserved_for_others=False, preferences=None, *, strict_preferences=True) -> ValidationResult`: Pure domain validator checking validity, occupancy (occupied by same guest is OK), cleanliness, cleaner presence, suitability/rank (`children > 0` requires family), step-free on floor 1, reservation overlaps, and optional preference constraints.
        - `calculate_preference_score(room, preferences) -> int`: Scores room against preference constraints (+10 preferred room, -10 avoided room, +3 top floor quiet, etc.).
        - `room_ranking_key(room, booking_needs, preferences=None) -> tuple[int, int, int]`: Returns `(waste_rank, -pref_score, room_num)` for sorting best-first.
        - `rank_candidates(candidate_rooms, booking_needs, preferences=None) -> list[str]`: Returns candidate room numbers sorted best-first (smallest suitable room first, then preference match, then room number).
        - `is_better_room(current_room, candidate_room, booking_needs, candidate_state, reserved_for_others=False, preferences=None) -> bool`: Checks if candidate is valid and strictly better than current room for arrival re-check.
    - `__init__.py`: Re-exports all public domain types and functions.
  - Validation: Validated with a throwaway test script exercising all room rules, every error code, preference scoring, ranking, and arrival re-check. All checks passed and the script was removed. No external I/O or DB dependencies.

### Sub-Task 5 — LLM layer (Ollama Cloud) with guardrails and fallback
- **Intent:** Cheap, accurate understanding of comments and messages, with deterministic safety nets.
- **Expected Outcomes:** Booking comments become structured room preferences. Messages become `topics`, `escalate`, `is_broken_item`, and a short reply. Failures degrade to rules without crashing.
- **Todo List:**
  1. Ollama client over `httpx` (base URL and key from `.env`, model from config), JSON-only responses, short timeout, small token cap, and a text-keyed cache.
  2. Prompts for comment interpretation and message classification, restricted to the allowed topics list.
  3. Guardrails: force `escalate=true` for `refund` and `safety`, never `escalate=true` otherwise unless money-back or injury risk is present, strip any text that promises money and substitute a safe template, and drop topics outside the allowed list.
  4. Keyword-based classifier and fixed reply templates as the fallback.
- **Relevant Context:** Reply topics and escalate rules from the PDF. Model name is a config value, to be confirmed with the user.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/llm/`: `errors.py` (`LLMError`), `client.py` (`OllamaClient`), `prompts.py`, `guardrails.py`, `fallback.py`, `service.py` (`LLMService`, `MessageAnalysis`, `PLACEHOLDER_MODEL`). The package `__init__` exports `LLMService`, `MessageAnalysis`, `LLMError`, `OllamaClient`, `PLACEHOLDER_MODEL`.
  - **Use only the facade:** `from hotel_agent.llm import LLMService, MessageAnalysis`. Lifecycle: `lifespan` creates `app.state.llm = LLMService(settings)` and closes it with `await aclose()` on shutdown. It is a separate service and is not rate-limited by the hotel limiter.
  - `async LLMService.interpret_comment(text: str) -> RoomPreferences` (the dataclass from `hotel_agent.domain.validator`; empty text gives an empty `RoomPreferences()`). `async LLMService.analyse_message(text: str) -> MessageAnalysis`. Neither raises `LLMError`: any LLM failure degrades to rules. `LLMService.llm_enabled` is `False` in fallback-only mode.
  - `MessageAnalysis` (frozen dataclass): `topics: list[str]` (only the 8 allowed topics, never empty from the fallback), `escalate: bool`, `broken_item: bool`, `reply: str` (guardrailed, at most 400 chars), `source: "llm" | "fallback"`. `topics`, `escalate` and `reply` can be passed straight to `HotelApiClient.reply(...)`. `broken_item` is what Sub-Task 8 uses to queue a repair (together with `room_problem`).
  - **Placeholder model (open item 1 still open):** if `llm.model == "CHANGE_ME_OLLAMA_MODEL"`, `LLMService` never creates the Ollama client or makes an HTTP call. It logs one WARNING at construction and uses the fallback only. Set a real model in `configurations.json` to enable the LLM. No model was guessed.
  - Ollama client: `OllamaClient.chat_json(system, user, *, cache_key) -> dict`, `POST {OLLAMA_BASE_URL}/api/chat` with `Authorization: Bearer <key>` (never logged), body `{model, stream: false, format: "json", messages: [system, user], options: {temperature: 0, num_predict: llm.max_tokens}}`, reading `response["message"]["content"]` and parsing it as a JSON object. Timeout is `llm.timeout_seconds`. No retries. Timeout, network error, HTTP >= 400, invalid JSON or a non-object answer raise `LLMError`. Only successes are cached, in a bounded LRU (256 entries, in memory) keyed on `(kind, guest text)`. The request shape is the well-known `/api/chat` contract and was not checked against live docs or the real service.
  - Prompts (`prompts.py`): `COMMENT_SYSTEM` and `MESSAGE_SYSTEM` are short. The guest text is sent as the user message wrapped in `<guest>...</guest>` (look-alike delimiters stripped), and the system prompt says it is data only. `TOPICS` is asserted equal to `ALLOWED_REPLY_TOPICS`. The comment JSON keys match `RoomPreferences` exactly (`floors_allowed`, `floors_avoided`, `min_floor`, `max_floor`, `preferred_rooms`, `avoid_rooms`, `quiet`).
  - Guardrails (`guardrails.py`, pure): `sanitize_topics`, `enforce_topics_and_escalation(raw_topics, text) -> (topics, escalate)` (adds `refund` if the text asks for money back and `safety` on injury-risk words; `escalate` is True iff topics include `refund` or `safety`, so the LLM's own `escalate` value is ignored), `promises_money`, `sanitize_reply` (empty, over 400 chars, not a string or a money promise is replaced), `preferences_from_dict` (drops floors outside 1-4, unknown rooms, non-bool `quiet`, and `min_floor > max_floor`), `MANAGER_REVIEW_REPLY`. The injury and money keyword lists are heuristics and may over-escalate (for example "fell asleep" matches `fell`).
  - Fallback (`fallback.py`): `classify_message_fallback(text) -> (topics, escalate, broken_item)`, `fallback_reply(topics) -> str` built from `REPLY_TEMPLATES` (at most two, most urgent first; none promise money), `interpret_comment_fallback(text) -> RoomPreferences`. The comment fallback fills only `quiet`, `min_floor` and `max_floor` (ground floor -> 1..1, high/top -> min 3, low -> max 2). "Near the lift" and similar are ignored because `RoomPreferences` has no field for them.
  - Not done on purpose: the reply deadline (30 min vs 2 h) is Sub-Task 8's job, not this layer's.
  - Validated with a throwaway `httpx.MockTransport` script (deleted): request shape and Bearer header, good JSON, invalid JSON, timeout, HTTP 500, malformed answers, topic filtering, forced escalation for refund and safety, refund-promise replies replaced, cache hit and LRU bound, comment sanitising, placeholder model (one warning, no HTTP). App start and stop with a dummy `.env` confirmed (`app.state.llm` present; dummy `.env` and SQLite file removed). The real Ollama and hotel APIs were not called. No tests were added (out of scope).

### Sub-Task 6 — Room allocation service
- **Intent:** Deliver 30 points for arrivals and 15 for following comments.
- **Expected Outcomes:** Every booking gets a valid room early. Arrivals get a clean, free, suitable room. No guest is moved without cause.
- **Todo List:**
  1. Handle `booking.created` / `booking.changed`: interpret the comment (LLM), then choose the best room and assign it (design points 1–2 above).
  2. Reserve rooms in the DB so two bookings never share a room in overlapping time.
  3. Handle `guest.arrived` (re-check, re-assign if needed, design point 3) and `booking.cancelled` (design point 5).
  4. Ask the cleaning service to prioritize the room when relying on the checkout-then-clean fallback.
  5. Run every assignment through the validator and log the result.
- **Relevant Context:** Validator (Sub-Task 4), LLM preferences (Sub-Task 5).
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/services/`:
    - `allocator.py`: Implements `RoomAllocator` and time helpers `is_checkout_before_arrival` and `bookings_time_overlap`.
    - `__init__.py`: Re-exports `RoomAllocator`.
  - Class `RoomAllocator`:
    - Constructor: `RoomAllocator(hotel_client, session_factory, llm_service, settings, cleaning_hook=None)`. Attached to `app.state.allocator` during FastAPI `lifespan` in `main.py`.
    - `async on_booking_created_or_changed(booking_id)`:
      - Reads booking from DB.
      - Interprets comment via `LLMService.interpret_comment` if not already cached in `booking.preferences`; caches resulting `RoomPreferences` dict on the booking row. Skips LLM when no comment is present.
      - Evaluates candidate rooms using `rank_candidates` (smallest suitable room first, preference score alignment, room number tie-break).
      - Checks reservation overlap against all other active bookings holding rooms.
      - Runs `validate_assignment` before calling `POST /assign`. If invalid, logs code in `ActionLog` and tries next candidate. Never sends invalid assignment.
      - If no clean free room is available now: evaluates occupied rooms where occupying guest checks out before booking arrival (`is_checkout_before_arrival`), assigns room, enqueues high-priority cleaning task in DB (`priority=100`, `deadline=arrival_time`), and invokes optional `cleaning_hook`.
    - `async on_guest_arrived(booking_id)`:
      - Refreshes room state from API (`client.get_rooms()`) or DB.
      - Validates current assigned room. If valid, retains room without moving guest. If invalid or unassigned, immediately selects and assigns best available clean, free, suitable room. Marks booking as arrived.
    - `async on_booking_cancelled(booking_id)`:
      - Marks booking cancelled and clears `assigned_room`.
      - Calls `reconcile_unassigned()` to assign newly freed rooms to waiting bookings.
    - `async reconcile_unassigned()`:
      - Queries `list_bookings_needing_room` and runs allocation for each waiting booking.
  - Time helpers and Open Item 3:
    - Time parsing is isolated in `_parse_time` with fail-safe behavior: unparseable times fail safe (treated as overlapping to prevent double-booking).
  - Validation:
    - Validated with a throwaway test script exercising all 7 scenarios (smallest-first clean room selection, step_free floor 1, children family room, comment preferences & caching, checkout fallback with cleaning task enqueue, arrival re-check & reassignment, cancellation release & unassigned reconciliation). All passed and temp files removed.

### Sub-Task 7 — Cleaning scheduler
- **Intent:** Deliver the 10 cleaning points.
- **Expected Outcomes:** Every dirty room is cleaned within 4 hours, with 2 cleaners and never in an occupied room, and arrival-critical rooms come first.
- **Todo List:**
  1. On `guest.checked_out`, mark the room dirty and queue it with a deadline of 4 hours.
  2. Prioritize by upcoming arrival need first, then by earliest deadline.
  3. Dispatch with `POST /clean` only to rooms with no guest and `cleaner_inside` false, within the 2-cleaner capacity (30 minutes each).
  4. Free capacity on `cleaning.finished`.
- **Relevant Context:** `/rooms` fields `clean`, `occupied_by`, `cleaner_inside`.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/services/`:
    - `cleaning.py`: Implements `CleaningService` and `compute_cleaning_deadline`.
    - `__init__.py`: Re-exports `CleaningService`.
  - Class `CleaningService`:
    - Constructor: `CleaningService(hotel_client: HotelApiClient, session_factory: async_sessionmaker[AsyncSession], settings: Settings)`. Attached to `app.state.cleaning` during FastAPI `lifespan` in `main.py`, and wired to `RoomAllocator` via `cleaning_hook=app.state.cleaning.on_arrival_cleaning_hook`.
    - `compute_cleaning_deadline(checkout_time: Any, clean_deadline_minutes: int) -> str`:
      - Isolated time arithmetic helper with a TODO referencing Open Item 3. Supports ISO-8601 strings and `HH:MM[:SS]` clock strings. Fails safe: unparseable/missing times return empty string `""` which sorts first among priority 0 tasks in SQLite, treating them as most urgent after arrival-critical tasks without crashing.
    - `async on_guest_checked_out(room: str | int, checkout_time: Any = None) -> None`:
      - Marks room dirty (`clean=False`, `occupied_by=None`) in DB.
      - Enqueues cleaning task with `priority=0` and calculated deadline (`checkout_time + settings.sla.clean_deadline_minutes`).
      - Records action in `ActionLog` and triggers `dispatch()`.
    - `async enqueue_arrival_cleaning(room: str | int, arrival_time: Any = None) -> None`:
      - Enqueues arrival-critical cleaning task with `priority=100` and `deadline=str(arrival_time)`.
      - Records action in `ActionLog` and triggers `dispatch()`.
    - `async on_arrival_cleaning_hook(room: str | int, arrival_time: str | None = None) -> None`:
      - Hook matching `RoomAllocator.CleaningHook` signature to trigger a dispatch pass when the allocator prioritizes a room.
    - `async dispatch() -> list[CleaningTask]`:
      - Checks active cleaner capacity (`status == "in_progress"` count vs `settings.sla.cleaner_count`). Skips dispatch if capacity is full.
      - Checks queued cleaning tasks (`priority DESC`, `deadline ASC`, `id ASC`).
      - Refreshes room state from API via `client.get_rooms()` at most once per pass and only if candidate tasks exist. Tolerates `HotelApiError` by falling back to DB room state.
      - Evaluates candidate tasks in priority order:
        - Skips occupied rooms (`occupied_by` truthy), keeping them queued without dispatching cleaner into occupied room.
        - Skips rooms where `cleaner_inside` is True.
        - Dispatches via `client.clean(room)`.
        - On success: marks task `in_progress`, marks room `cleaner_inside=True`, logs in `ActionLog`, decrements available slots.
        - On `HotelApiError`: logs error, records `clean_api_failed` in `ActionLog`, leaves task queued without crashing.
      - Returns list of dispatched tasks.
    - `async on_cleaning_finished(room: str | int) -> None`:
      - Marks cleaning tasks for room as `done` via `repositories.complete_cleaning_tasks_for_room`.
      - Marks room `clean=True` and `cleaner_inside=False` in DB.
      - Records `cleaning_finished` in `ActionLog`.
      - Triggers `dispatch()` to allocate freed cleaner capacity to next queued task.
  - DB repository addition:
    - `complete_cleaning_tasks_for_room(session, room) -> list[CleaningTask]`: updates all `in_progress` and `queued` cleaning tasks for room to `done`. Re-exported from `hotel_agent.db`.
  - Validation:
    - Validated with a throwaway test script exercising all 9 scenarios: time parsing / fail-safe deadline arithmetic, checkout enqueueing and dispatch, cleaner capacity limit of 2, occupied room skipped, priority ordering (priority=100 arrival tasks over priority=0 checkout tasks), cleaning finished freeing capacity and dispatching next priority task, `HotelApiError` tolerance and task retention, `ActionLog` audit entries, and FastAPI lifespan wiring on `app.state.cleaning` and `app.state.allocator._cleaning_hook`. All checks passed and temp files were deleted.

### Sub-Task 8 — Messaging and repair services
- **Intent:** Deliver the 20 points for messages and repairs.
- **Expected Outcomes:** Every message is answered once and in time. Broken items trigger a repair within 2 hours, one job at a time.
- **Todo List:**
  1. On `message.received`, classify and draft a reply (Sub-Task 5), then `POST /reply` once and record it.
  2. Deadlines: 2 hours normally, 30 minutes when `safety` or escalated, so urgent messages are sent first.
  3. When the message is a `room_problem` about a broken item, queue a repair for the guest's room.
  4. Repair queue: one repair person, 45 min per job, free the slot on `repair.finished`.
- **Relevant Context:** Guest to room mapping comes from the booking in the DB.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files: `services/repair.py` (`RepairService`, `compute_deadline`, `REPAIRER_COUNT`), `services/messaging.py` (`MessagingService`), both exported from `services/__init__.py`. `lifespan` in `main.py` sets `app.state.repair` and `app.state.messaging` (messaging gets the repair service).
  - `RepairService(hotel_client, session_factory, settings)`:
    - `async enqueue_repair(room, source_message_id=None, queued_at=None) -> RepairTask`: skips queueing if a `queued`/`in_progress` task already exists for the room (returns the existing one). Deadline = `queued_at + sla.repair_deadline_minutes`; `queued_at` defaults to `client.last_hotel_time`. Triggers `dispatch()`.
    - `async dispatch() -> list[RepairTask]`: at most `REPAIRER_COUNT = 1` task `in_progress` (constant, documented; no config field was added). Takes the earliest-deadline queued task, calls `client.repair(room)`, marks it `in_progress`, logs to `ActionLog`. Makes no API call when nothing is queued or the repair person is busy. On `HotelApiError` the task stays queued, `repair_api_failed` is logged, and further attempts are suppressed for `RETRY_MIN_INTERVAL_SECONDS` (5 s). Sub-Task 9 should call `dispatch()` periodically (cheap) to retry.
    - `async on_repair_finished(room)`: marks the room's repair tasks `done` and dispatches the next one.
  - `MessagingService(hotel_client, session_factory, llm_service, settings, repair_service=None)`:
    - `async on_message_received(message_id, booking_id, text, received_at=None) -> bool` (True if this call sent the reply). `received_at` defaults to `client.last_hotel_time`. Sub-Task 9 should pass the event's raw time if it has one.
    - `async retry_pending() -> int`: retries unreplied messages, safety/escalated first, then earliest deadline; stops at the first API failure and backs off 5 s; no call when nothing is pending. Returns the number sent. Reuses the stored analysis (no second LLM call). Sub-Task 9 should call it periodically.
    - **Order (at-most-once):** record message, analyse once and store reply/topics/escalate/deadline, claim with `mark_message_replied` (commit), then `POST /reply`. A `HotelApiError` releases the claim (`release_message_reply`), so the message is pending again. A crash between claim and send loses that one reply rather than sending it twice. Exceptions: `HotelApiResponseError` (2xx with an unreadable body) keeps the claim (the reply was likely accepted), and a 4xx other than 408/429 keeps the claim and is logged as `reply_api_failed` (permanent, no retry loop).
    - Deadlines: `sla.safety_reply_minutes` when topics include `safety` or `escalate` is true, else `sla.message_reply_minutes`, stored on `Message.deadline`. Arithmetic goes through `repair.compute_deadline`, which delegates to `cleaning.compute_cleaning_deadline` (Open Item 3 stays isolated there; unparseable time gives `""`, which sorts first).
    - Repairs: only when `analysis.broken_item` is true and the topics include `room_problem` or `safety`. Room = booking's `assigned_room`, else the room whose `occupied_by` equals the booking id or guest name. No room: skipped and logged. Enqueue happens before the reply claim; the per-room dedupe makes a repeat harmless. Noise and plain complaints (for example "dirty") never trigger a repair.
  - DB repository additions (all re-exported from `hotel_agent.db`): `set_message_analysis(session, message_id, *, reply_text, topics, escalate, deadline=None)`, `release_message_reply(session, message_id) -> bool`, `list_pending_messages(session)`, `get_active_repair_task(session, room)`, `complete_repair_tasks_for_room(session, room)`. No model or config changes.
  - Validation: throwaway script (deleted) with temp SQLite, a fake hotel client and `LLMService` in placeholder-model fallback mode. Checked: a single reply when the event is delivered three times (including concurrently), refund gives `escalate=True` with a manager-review reply and no promise, safety deadline 30 min versus 2 h, broken item queues a repair for the guest's room, noise/dirty/no-room do not, one repair at a time with the next dispatched on finish, duplicate enqueue deduped, repair and reply API errors keep the item pending, `retry_pending` sends safety first, and a permanent 4xx is not retried. Lifespan wiring confirmed. No real APIs called. No tests added.

### Sub-Task 9 — Event loop and orchestration
- **Intent:** Tie everything into one reliable run.
- **Expected Outcomes:** One command runs a full day. It resumes after restart, stops cleanly when `/status` says the day is over, and logs `notice` events without acting.
- **Todo List:**
  1. Startup (in the FastAPI `lifespan`): init DB, reconcile once from `/rooms` and `/bookings`, then start the event loop as a background `asyncio` task.
  2. Loop: poll `/events?after=cursor`, dispatch each event to its handler, advance and persist the cursor, run the schedulers, and check `/status` periodically.
  3. Hourly reconciliation with `/bookings`.
  4. Structured logging. On shutdown the `lifespan` cancels the loop task and closes clients and the DB.
  5. Handle `notice` events by logging only.
  6. Expose run state (current cursor, last `hotel_time`, loop running or stopped) on `GET /health` only if you ask for it.
- **Relevant Context:** Event types listed above.
- **Status:** `[x] done`
- **Completion notes (for later sub-tasks):**
  - Files in `src/hotel_agent/core/`: `logging.py` (`configure_logging(level)`), `dispatcher.py` (`EventDispatcher`, `event_field`), `event_loop.py` (`EventLoop`). The package `__init__` exports `EventDispatcher`, `EventLoop`, `configure_logging`.
  - Logging: `configure_logging` is idempotent, installs one stderr handler with a one-line `key=value` format (`ts=… level=… logger=… msg=…`), sets the root level from `settings.log_level`, and sets `httpx` and `httpcore` to WARNING. `main()` now uses it instead of `basicConfig`. Note that at `DEBUG` level `aiosqlite` is very chatty.
  - Lifespan (`main.py`): after DB init and service creation it builds `app.state.event_loop` (`EventLoop`) with an `EventDispatcher`, awaits `event_loop.start()` (reconcile once from `/rooms` and `/bookings`, then load the persisted cursor; an API failure here is logged and not fatal), then stores `asyncio.create_task(event_loop.run())` at `app.state.event_loop_task`. On shutdown: cancel the task and await it, then close the LLM service, the hotel client, and finally dispose the DB engine. `GET /health` is unchanged. `EventLoop` exposes `running`, `cursor`, `stop_reason`, `last_hotel_time` if a later task wants them on `/health`.
  - Loop (`EventLoop.run`): each iteration polls `get_events(after=cursor)`, pages while a call returns 50 events (`EVENTS_PAGE_SIZE`), dispatches every event, and persists `EventsResponse.next_cursor` after each fully handled batch (a crash replays the batch; handlers are idempotent). If events arrive without a new cursor the poll stops with a warning (no tight loop). The loop then sleeps the rest of `poll_interval_seconds`. A failed iteration (API or unexpected error) is logged and backed off (2^n s, capped at 30 s), and never kills the loop. Cancellation is clean (`stop_reason == "cancelled"`).
  - Housekeeping (`cleaning.dispatch`, `repair.dispatch`, `messaging.retry_pending`, `allocator.reconcile_unassigned`, each guarded so one failure does not block the rest) runs when a poll saw events or at least every `event_loop.housekeeping_interval_seconds` (5 s) otherwise.
  - New config block `event_loop` in `configurations.json` and `EventLoopSettings` in `config/settings.py` (kept in sync; required, extra keys rejected): `status_check_every_polls` (30), `housekeeping_interval_seconds` (5.0), `reconcile_hotel_minutes` (60), `reconcile_fallback_seconds` (300.0).
  - Reconciliation (`EventLoop.reconcile`): `get_rooms` + `get_bookings`, upsert, then `allocator.reconcile_unassigned()`. Because `/bookings` is stale up to an hour it never overwrites local state: bookings that are `cancelled` or `checked_out` locally are skipped and `arrived` keeps its status. Runs at startup and then every `reconcile_hotel_minutes` of hotel time converted with `client.hotel_time_ratio` (floor 30 s), or every `reconcile_fallback_seconds` while the ratio is unknown. A failed reconcile retries after 30 s.
  - Stopping: `/status` is checked every `status_check_every_polls` polls (failures tolerated). **New Open Item 7:** the brief names no "finished" field and `StatusResponse` exposes only `hotel_time`, so `_status_says_finished()` in `event_loop.py` is a stub returning False (one helper, with a TODO). The effective stop condition is the fallback: the loop ends cleanly (`stop_reason == "hotel day finished"`) once the latest `hotel_time` has a parseable time of day (ISO-8601 or `HH:MM[:SS]`) at or past `hotel_day.end`; if unparseable it keeps running. The FastAPI server keeps running after the loop ends.
  - Dispatcher mapping: `booking.created`/`booking.changed` -> `_sync_booking_from_event` -> `allocator.on_booking_created_or_changed`; `booking.cancelled` -> `allocator.on_booking_cancelled`; `guest.arrived` -> `allocator.on_guest_arrived` (if the booking is unknown locally it is first synced from the API); `guest.checked_out` -> booking marked `checked_out` + `cleaning.on_guest_checked_out(room, event.occurred_at or last hotel_time)`; `message.received` -> `messaging.on_message_received(message_id, booking_id, text, occurred_at)`; `cleaning.finished` / `repair.finished` -> the room handlers; `notice` -> WARNING log only; unknown types -> debug log, skipped. Payload keys read from `event.data` (falling back to top-level extras) are only those named in the brief: `booking_id`, `room`, `message_id`, `text`. A handler exception or `HotelApiError` is logged (with traceback for non-API errors), the event is skipped, and the cursor still advances.
  - Booking events: all payload parsing is isolated in `EventDispatcher._sync_booking_from_event` / `_sync_booking` (TODO for Open Items 3/4). Every `api.schemas.Booking` field found in the event is upserted; only if `room_type` or `arrival_time` is still missing (event and DB) is `GET /bookings` consulted, and it only fills gaps.
  - Small cross-task changes: new repository `mark_booking_checked_out(session, booking_id)` (status `checked_out`, assigned room kept; re-exported from `hotel_agent.db`), and `RoomAllocator._calculate_reserved_rooms` now ignores `checked_out` bookings like cancelled ones, so a departed guest's room is not treated as reserved.
  - Validation: throwaway script (deleted) with a fake hotel client, temp SQLite and placeholder-model `LLMService`. Checked: routing of all event types, paging of 120 events (`after` = None, 50, 100), no duplicate reply when `message.received` is delivered twice, a raising handler (`booking.cancelled`) logged with traceback while the loop carried on, `notice` produces exactly one WARNING and no action, unknown type skipped, cursor persisted and resumed after a restart (no replay), survival of failing `get_events` calls, clean stop on `hotel_day.end`, clean cancellation, reconcile interval maths, and the real `create_app` lifespan starting and stopping with the hotel client mocked. The real APIs were not called. Dummy `.env` and temp files were removed. No tests were added.

### Sub-Task 10 — Documentation
- **Intent:** Let anyone understand, install, and run the project.
- **Expected Outcomes:** `README.md` is complete and accurate.
- **Todo List:**
  1. Architecture overview with diagram and the rationale for the modular monolith.
  2. Folder structure and responsibilities of each module.
  3. API contracts: the hotel API as consumed, the LLM request/response contract, and the FastAPI routes the app exposes (currently `GET /health`).
  4. Domain rules, assignment algorithm, error codes, and SLAs.
  5. Configuration reference (`.env.example` keys and every `configurations.json` field).
  6. Install and run steps (Python version, virtualenv, `pip install -r requirements.txt`, copy `.env.example` to `.env`, run command), plus a note on practice versus final run.
  7. Out-of-scope items (notice handling, roles, tests).
- **Relevant Context:** Existing `README.md` is a two-line stub.
- **Status:** `[x] done`
- **Completion notes:**
  - `README.md` rewritten with sections 1-9 (overview, architecture with two Mermaid diagrams, folder structure, API contracts, domain rules, configuration reference, install and run, limitations, security). Every statement was checked against `src/hotel_agent/**`, `configurations.json`, `.env.example` and `requirements.txt`. No code was changed.
  - Discrepancies (code is trusted, README follows the code): (1) design point 3 says re-assign on arrival "if a better room is available", but `RoomAllocator.on_guest_arrived` only re-assigns when the current room is invalid or missing; `is_better_room` is not called. (2) The checkout-fallback path does not call `validate_assignment`. (3) `sla.clean_duration_minutes`, `sla.repair_duration_minutes`, `sla.arrival_wait_minutes` and `hotel_day.start` are validated but unused. (4) `on_guest_checked_out` cannot clear `occupied_by` (`update_room_status` treats `None` as unchanged); the `/rooms` refresh in `dispatch` corrects it. (5) `booking.changed` re-runs allocation without checking for an existing room. (6) `action_logs.ts` is never filled. (7) The Python 3.11+ requirement is from the plan; only 3.15 was exercised.

---

## 3. Open Items (to confirm; none assumed)
1. Exact Ollama Cloud model name (a small ~3–8B instruct model, to be confirmed by the user).
2. ~~How `children` affects room choice~~ Resolved: `children` > 0 needs a family room (type 5).
3. Format of `arrival_time` / `checkout_due` and `hotel_time` in the responses. Partly resolved from the first live run: `hotel_time` is a bare `HH:MM` string (for example `06:19`), and the API client now parses it. `arrival_time` / `checkout_due` formats are still unconfirmed.
4. Whether the `/events` answer carries a field named `next`. The PDF says "the next value from the last answer". Confirm the exact name on the first call.
5. Final polling defaults, after a practice run.
6. ~~Sync or async data access~~ Resolved: async SQLAlchemy with `aiosqlite`.
7. How `GET /status` reports that the day is finished (field name and values). The brief names none, so `_status_says_finished()` in `core/event_loop.py` is a stub and the loop stops on `hotel_time >= hotel_day.end` instead. Confirm on the first practice run.

---

## 4. Post-first-run changes
First live run showed the API answers HTTP 409 `No hotel day is running. Start one on your interview page.` when no practice day is started. Changes made:
- `api/errors.py`: new `NoHotelDayError` (HTTP 409), raised by the client and exported from `hotel_agent.api`. Not retried by the client.
- `core/event_loop.py`: on 409 the loop logs once and polls every `NO_DAY_POLL_SECONDS` (3s) with no backoff growth; when a day appears it reconciles immediately.
- New day detection: `db/models.py` `RunState` table stores the last raw `hotel_time`; if a later value is earlier (hotel time went backwards), `repositories.reset_day_state` wipes rooms, bookings, messages, cleaning/repair tasks, the event cursor and run state (the action log is kept) and the loop re-syncs. `get_last_hotel_time`, `set_last_hotel_time` and `reset_day_state` are in `db/repositories.py`.
- `api/client.py`: `_parse_hotel_time` accepts `HH:MM[:SS]` as well as ISO-8601, and the time-ratio anchor resets if hotel time goes backwards.
- Second live run: `llm/client.py` now accepts a markdown-fenced JSON answer (`gemma4:cloud` returns ```json ... ``` even with `format: json`, which made every LLM call fail and fall back to rules). `services/cleaning.py` `CleaningService.sync_dirty_rooms()` queues rooms that are already dirty at startup (no `guest.checked_out` event is ever sent for them); `EventLoop.reconcile()` calls it after each reconcile. Duplicates are skipped for rooms with a queued or in-progress task.
- Practice day 4 fixes: model is `gemma4:cloud` (`gpt-oss:20b-cloud` returned empty content because hidden reasoning used the token budget). Repairs are queued for `broken_item` with `room_problem` or `safety`. `CleaningService` backs off 4 s after a 409 "No cleaner is free". Reset between practice days means deleting `hotel_agent.sqlite3`, `-wal` and `-shm`. Latest practice score: 100/100 (messages and repairs 19.8/20).


## 5. Notice handling (implemented; replaces the earlier log-only decision)
User decision: fully automatic. `services/notice.py` `NoticeService`: `LLMService.parse_notice` (LLM extracts hold, rooms, start, duration_minutes; validated in `llm/notice.py`; strict regex fallback) -> `held_rooms` table (`HeldRoom`) -> allocator never assigns held rooms (`active_held_room_ids`) -> bookings in or booked into held rooms are moved by `RoomAllocator.relocate_booking` -> empty dirty held rooms get priority-100 cleaning -> `tick()` (housekeeping) retries and ends each hold when hotel time passes its end. A notice that is not a room hold is logged as an error with no action. Raw `booking.created`, `booking.changed` and `notice` payloads are logged at INFO. `domain/clock.py` parses `HH:MM` and `2:35pm`. Allocation is deferred (never guessed) when a booking's `room_type` is unknown; it is looked up in GET /bookings and retried by housekeeping. Overlap logic now handles in-house guests that only have `checkout_due` and expected guests that only have `arrival_time`.
