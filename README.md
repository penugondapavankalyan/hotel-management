# Hotel Agent

An autonomous Python program that runs a 20-room hotel for one hotel day (06:00 to 22:00) through the hotel system's REST API. It reacts to events (bookings, arrivals, check-outs, guest messages, cleaning and repair completions) and decides which room each guest gets, when to clean, when to repair, and how to reply to guest messages.

Contents

1. [Overview](#1-overview)
2. [Architecture](#2-architecture)
3. [Folder structure](#3-folder-structure)
4. [API contracts](#4-api-contracts)
5. [Domain rules](#5-domain-rules)
6. [Configuration reference](#6-configuration-reference)
7. [Installation and running](#7-installation-and-running)
8. [Out of scope and known limitations](#8-out-of-scope-and-known-limitations)
9. [Security notes](#9-security-notes)


---

## 1. Overview

The task comes from the brief "CBIT PTE LTD - Run the hotel for a day". The program is the hotel's operations desk for one simulated day:

- **Rooms for arriving guests.** Every guest must get a room that is free, clean and suitable when they arrive. A guest with no room waits 30 hotel minutes, then leaves.
- **Booking comments.** Comments that affect suitability (for example a floor or quiet-room request) must be followed.
- **Cleaning.** A room is dirty after check-out and must be clean within 4 hours. There are 2 cleaners, 30 minutes per room, and a cleaner must never be sent into an occupied room.
- **Repairs.** A broken item in a room needs the repair person within 2 hours. There is one repair person, 45 minutes per job.
- **Messages.** Every guest message is answered within 2 hours, or within 30 minutes if someone could get hurt. Each message can be replied to once.
- **Refunds.** Only a manager can agree to a refund, so the program never promises one. `escalate` is `true` when the guest wants money back or someone could get hurt, otherwise `false`.
- **Moves.** Guests are not moved without a good reason.

Scoring weights from the brief:

| Area | Points |
|---|---|
| Rooms for arriving guests | 30 |
| Following booking comments | 15 |
| Cleaning | 10 |
| Messages and repairs | 20 |
| Mid-day notice | 25 (deliberately not handled, see section 8) |

The hotel API is described as an "old system, treat with care": at most 5 requests per second, `POST /assign` does not validate anything, and `GET /bookings` is refreshed only hourly and may be stale. For that reason the program treats events as the primary source of truth and validates every assignment itself before sending it.

---

## 2. Architecture

### 2.1 Style and rationale

The project is a **modular monolith**: one Python package ([`src/hotel_agent/`](src/hotel_agent/)), one process, one entry point, one sub-package per subsystem. The runtime is **FastAPI served by uvicorn**. The workload is one polling loop against one upstream API at no more than 5 requests per second, so separate services would only add network, process and deployment overhead. Sub-packages keep each subsystem isolated and replaceable without that cost.

Key properties:

- A single background asyncio task (the event loop) polls `GET /events`, hands each event to a handler, persists the cursor, and runs periodic housekeeping.
- All hotel API calls go through one `HotelApiClient` with one shared token-bucket rate limiter (default 5 requests per second, validated to the range 1 to 5).
- Local SQLite state is the working copy, so decisions do not need repeated API reads. `/rooms` is fetched when needed, `/bookings` is used for reconciliation.
- Event handling is idempotent: the cursor and replied-message flags are persisted, so a restart does not duplicate replies.

### 2.2 Component diagram

```mermaid
flowchart TB
    Uvicorn[uvicorn server] --> App[FastAPI app from create_app]
    App --> Health[health route]
    App --> Lifespan[lifespan hook]

    Lifespan --> Loop[EventLoop background task]
    Loop --> Dispatcher[EventDispatcher]

    Dispatcher --> Allocator[RoomAllocator]
    Dispatcher --> Cleaning[CleaningService]
    Dispatcher --> Repair[RepairService]
    Dispatcher --> Messaging[MessagingService]

    Loop -->|housekeeping| Cleaning
    Loop -->|housekeeping| Repair
    Loop -->|housekeeping| Messaging
    Loop -->|housekeeping| Allocator

    Allocator --> Domain[domain rules and validator]
    Allocator --> LLM[LLMService]
    Allocator -->|cleaning hook| Cleaning
    Messaging --> LLM
    Messaging --> Repair

    LLM --> Guard[guardrails and rule-based fallback]
    LLM --> Ollama[OllamaClient]

    Loop --> HotelClient[HotelApiClient with rate limiter]
    Allocator --> HotelClient
    Cleaning --> HotelClient
    Repair --> HotelClient
    Messaging --> HotelClient

    Loop --> DB[(SQLite via async SQLAlchemy)]
    Allocator --> DB
    Cleaning --> DB
    Repair --> DB
    Messaging --> DB

    HotelClient --> HotelAPI[Hotel REST API]
    Ollama --> OllamaCloud[Ollama Cloud api chat]
```

### 2.3 Event flow

```mermaid
sequenceDiagram
    participant H as Hotel API
    participant L as EventLoop
    participant D as EventDispatcher
    participant S as Service
    participant M as LLMService
    participant DB as SQLite

    L->>DB: load persisted event cursor at startup
    loop every poll interval
        L->>H: GET events after cursor
        H-->>L: events and next cursor
        loop each event
            L->>D: dispatch event
            D->>S: call handler for the event type
            S->>DB: read and update local state
            opt booking comment or guest message
                S->>M: interpret comment or analyse message
                M-->>S: preferences or analysis, rule-based fallback on failure
            end
            S->>S: validate the decision
            S->>H: POST assign, clean, repair or reply
        end
        L->>DB: persist next cursor
        L->>S: housekeeping dispatch and retries
    end
```

Details of the loop (`core/event_loop.py`, `core/dispatcher.py`):

- Each iteration calls `get_events(after=cursor)`. While a call returns 50 events (the documented page size) it asks again. The cursor is persisted after each fully handled batch, so a crash replays that batch rather than losing events.
- If events arrive but no new cursor can be read, the poll stops with a warning instead of looping.
- A handler exception or hotel API error is logged and the event is skipped; the cursor still advances and the loop continues.
- A failed iteration backs off 2^n seconds (capped at 30) on top of the normal sleep.
- Housekeeping (`cleaning.dispatch`, `repair.dispatch`, `messaging.retry_pending`, `allocator.reconcile_unassigned`) runs after any poll that saw events, and otherwise at least every `event_loop.housekeeping_interval_seconds`. Each step is guarded so one failure does not block the others.
- Reconciliation re-fetches `/rooms` and `/bookings` at startup and then every `reconcile_hotel_minutes` of hotel time (converted to real time with the measured hotel/real time ratio, minimum 30 s), or every `reconcile_fallback_seconds` while the ratio is unknown. Because `/bookings` can be stale, it never overwrites local `cancelled` or `checked_out` bookings and keeps `arrived` status.
- `GET /status` is checked every `status_check_every_polls` polls. The brief names no "finished" field, so that check is a stub that always returns false (Open Item 7). The loop instead stops when the latest `hotel_time` has a parseable time of day at or past `hotel_day.end`. The web server keeps running after the loop ends.

Event to handler mapping:

| Event type | Handling |
|---|---|
| `booking.created`, `booking.changed` | Upsert booking from the event payload (gaps filled from `GET /bookings`), then `RoomAllocator.on_booking_created_or_changed` |
| `booking.cancelled` | `RoomAllocator.on_booking_cancelled` |
| `guest.arrived` | Sync booking if unknown, then `RoomAllocator.on_guest_arrived` |
| `guest.checked_out` | Mark booking `checked_out`, then `CleaningService.on_guest_checked_out` |
| `message.received` | `MessagingService.on_message_received` |
| `cleaning.finished` | `CleaningService.on_cleaning_finished` |
| `repair.finished` | `RepairService.on_repair_finished` |
| `notice` | WARNING log line only, no action |
| anything else | Skipped (debug log) |

### 2.4 Lifespan wiring

`create_app(settings)` in [`main.py`](src/hotel_agent/main.py) builds the FastAPI app. Every long-lived component starts and stops in the `lifespan` hook and is kept on `app.state`.

Startup order:

1. `app.state.settings`
2. `app.state.hotel_client` (`HotelApiClient`)
3. `app.state.llm` (`LLMService`)
4. `app.state.db_engine`, tables created with `init_db`, `app.state.db` (and `app.state.db_session_factory`)
5. `app.state.cleaning`, `app.state.allocator` (receives the cleaning hook), `app.state.repair`, `app.state.messaging`
6. `app.state.event_loop` with its `EventDispatcher`
7. `await event_loop.start()` (reconcile once, load the persisted cursor; an API failure here is logged, not fatal), then `app.state.event_loop_task = asyncio.create_task(event_loop.run())`

Shutdown order: cancel and await the loop task, then close the LLM service, close the hotel client, and dispose the DB engine last.

`main()` loads and validates configuration before anything else. On a configuration error it prints the problem to stderr and exits with code 2. Otherwise it configures logging and runs uvicorn on `server.host` and `server.port`.

### 2.5 Data stores

Local state lives in one SQLite file (async SQLAlchemy ORM with the `aiosqlite` driver). Tables are created on first start. Pragmas set on every connection: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`.

| Table | Purpose |
|---|---|
| `event_cursors` | Single row (id 1) holding the latest `/events` cursor |
| `run_state` | Single row (id 1) holding the last raw `hotel_time` seen, used to detect a new hotel day |
| `rooms` | Working copy of room state: floor, type, `occupied_by`, `clean`, `cleaner_inside`, `updated` |
| `bookings` | Booking fields, `assigned_room`, cached `preferences` (JSON), `arrived`, `status`, arrival and check-out times |
| `messages` | Guest messages, `replied` flag, drafted `reply_text`, `topics`, `escalate`, `deadline` |
| `cleaning_tasks` | Queue with `status` (`queued`, `in_progress`, `done`), `priority`, `deadline` |
| `repair_tasks` | Queue with `status` (`queued`, `in_progress`, `done`), `deadline`, `source_message_id` |
| `action_logs` | Audit of actions, payloads, results and error codes (the `ts` column exists but callers do not currently fill it) |

In-memory only: the LLM answer cache (bounded LRU, 256 entries), the rate limiter state, and the latest `hotel_time` and time ratio held by the hotel client.

---

## 3. Folder structure

```
hotel-management/
├── .env.example            # template for secrets (committed)
├── .gitignore
├── configurations.json     # non-secret settings
├── requirements.txt        # pinned dependencies
├── README.md
├── hotel-agent-plan.md     # implementation plan, completion notes, Open Items
└── src/hotel_agent/
    ├── __main__.py         # enables python -m hotel_agent
    ├── main.py             # create_app, lifespan wiring, GET /health, main()
    ├── config/             # settings.py (typed models), loader.py (.env + JSON merge)
    ├── api/                # hotel API client, rate limiter, schemas, errors
    ├── db/                 # engine, ORM models, repository functions
    ├── domain/             # room rules, assignment validator, error codes
    ├── services/           # allocator, cleaning, repair, messaging
    ├── llm/                # Ollama client, prompts, guardrails, fallback, facade
    └── core/               # event loop, dispatcher, logging setup
```

| Module | Responsibility |
|---|---|
| `config/settings.py` | Frozen pydantic models for all settings. Unknown keys in `configurations.json` are rejected. Secrets are `SecretStr`. |
| `config/loader.py` | `load_settings()`: reads `configurations.json`, overlays `.env` and real environment variables for the four secrets, validates, resolves `db_path` against the project root. Raises `ConfigError`. |
| `api/client.py` | `HotelApiClient`: one method per endpoint, Bearer header, retries for GET only, tracks `last_hotel_time` and the hotel/real time ratio. |
| `api/rate_limiter.py` | `TokenBucketRateLimiter`: evenly spaced requests, FIFO, shared by every call including retries. |
| `api/schemas.py` | Tolerant pydantic models for requests and responses, `EventType`, `ReplyTopic`, `ALLOWED_REPLY_TOPICS`, and the single place that names the events cursor field (`EVENTS_CURSOR_FIELD`). |
| `api/errors.py` | `HotelApiError` (non-2xx), `HotelApiTransportError` (network or timeout), `HotelApiResponseError` (unreadable body). |
| `db/models.py` | The seven ORM models listed in section 2.5. |
| `db/engine.py` | `create_db_engine`, `create_session_factory`, `init_db`. |
| `db/repositories.py` | All database access as async functions, so services never write raw queries. |
| `domain/rooms.py` | Pure helpers: the 20 room numbers, `floor_of`, `type_of`, `RoomType` ranking, `needed_room_type`. |
| `domain/errors.py` | `AssignmentError` codes with messages. |
| `domain/validator.py` | `validate_assignment` (pure), preference scoring, `rank_candidates`, `is_better_room`. |
| `services/allocator.py` | `RoomAllocator`: assignment on booking events, arrival re-check, cancellation, reconciliation of unassigned bookings. |
| `services/cleaning.py` | `CleaningService`: dirty-room queue, capacity of `sla.cleaner_count`, occupancy guards, dispatch. |
| `services/repair.py` | `RepairService`: deduplicated queue, one repair person, earliest deadline first. |
| `services/messaging.py` | `MessagingService`: analyse once, reply once, retry pending, trigger repairs. |
| `llm/client.py` | `OllamaClient`: `POST /api/chat`, JSON output, LRU cache. |
| `llm/prompts.py` | System prompts and guest-text delimiting. |
| `llm/guardrails.py` | Pure checks on everything the model returns. |
| `llm/fallback.py` | Keyword classifier, reply templates, keyword room preferences. |
| `llm/service.py` | `LLMService` facade and `MessageAnalysis`. The rest of the code uses only this. |
| `core/event_loop.py` | `EventLoop`: polling, paging, cursor, housekeeping, reconciliation, stop condition. |
| `core/dispatcher.py` | `EventDispatcher`: event type to handler routing and safe invocation. |
| `core/logging.py` | `configure_logging`: one-line `key=value` records on stderr. |

---

## 4. API contracts

### 4.1 Hotel API as consumed

**Connection**

- Base URL: `HOTEL_API_BASE_URL` (the template value is `https://ai-interview.azzurrohotels.com:3007/api/hotel/v1`).
- Headers sent: `Authorization: Bearer <HOTEL_API_KEY>` and `Accept: application/json`. Bodies are JSON.
- Every answer carries `hotel_time`. The client keeps the raw latest value.
- Limit: at most 5 requests per second. The client enforces `rate_limit_per_second` (1 to 5) for every attempt, including retries.
- Timeout 10 s per request. GET requests are retried up to 3 times (4 attempts) on network errors, timeouts, HTTP 5xx and 429, with exponential backoff (0.5 s base, 8 s cap, jitter, numeric `Retry-After` honoured and capped). Other 4xx are not retried. **POST requests are sent exactly once** and never retried by the client. These timing values are constructor arguments, not `configurations.json` fields.

**Endpoints**

| Method and path | Client method | Request | Notes |
|---|---|---|---|
| `GET /status` | `get_status()` | none | Only `hotel_time` is modelled. Other fields are kept as extras. How it signals the end of the day is unconfirmed (Open Item 7). |
| `GET /rooms` | `get_rooms()` | none | Room fields modelled: `room`, `floor`, `type`, `occupied_by`, `clean`, `cleaner_inside`. |
| `GET /bookings` | `get_bookings()` | none | Refreshed hourly by the hotel, may be stale. **Paginated** (`?page=N`, 8 per page, response has `page` and `pages`): `get_bookings()` fetches every page and merges them. Booking fields modelled: `booking_id`, `guest`, `room_type`, `children`, `step_free`, `nights`, `status`, `room`, `comment`, `arrival_time`, `checkout_due`. |
| `GET /events` | `get_events(after=None)` | query `after=<cursor>`; omitted on the first call | At most 50 events per call. The next cursor is the `next` value of the last answer. |
| `POST /assign` | `assign(booking_id, room)` | `{"booking_id": ..., "room": ...}` | The hotel does not validate this, and it moves a staying guest. Always validate first. |
| `POST /clean` | `clean(room)` | `{"room": ...}` | |
| `POST /repair` | `repair(room)` | `{"room": ...}` | |
| `POST /reply` | `reply(message_id, text, topics, escalate)` | `{"message_id": ..., "text": ..., "topics": [...], "escalate": true or false}` | `topics` must come from the allowed list; the client raises a validation error before sending otherwise. |

**Event types**: `booking.created`, `booking.changed`, `booking.cancelled`, `guest.arrived`, `guest.checked_out`, `message.received`, `cleaning.finished`, `repair.finished`, `notice`.

**Reply topics** (a list, all that apply): `room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`.

**Unconfirmed parts** (the models are deliberately tolerant: unknown fields are kept, almost every field is optional)

- The names of the list keys in responses: assumed `rooms`, `bookings`, `events`. A bare JSON list would currently fail validation with `HotelApiResponseError`. Fix only the three response models in `schemas.py` if the real shape differs.
- The name of the cursor field in the `/events` answer: assumed `next` (Open Item 4, single constant `EVENTS_CURSOR_FIELD`).
- The format of `hotel_time`, `arrival_time`, `checkout_due` and event times (Open Item 3). Time arithmetic accepts ISO-8601 strings and `HH:MM[:SS]` clock strings. Anything else fails safe (see section 8).
- The shape of an event. The code reads `event_id`, `type`, `occurred_at` and `data`, and reads payload keys from `data`, falling back to top-level fields. The keys used are `booking_id`, `room`, `message_id`, `text`, plus any booking field named above for booking events.
- Whether room numbers are expected as strings or numbers. Rooms are held and sent as strings (for example `"304"`).
- The body of POST responses. Only `hotel_time` is modelled.
- How `/status` reports that the day is over (Open Item 7).

### 4.2 Ollama chat contract (LLM layer)

The LLM layer ([`llm/client.py`](src/hotel_agent/llm/client.py)) uses Ollama's `POST {OLLAMA_BASE_URL}/api/chat`. This is the standard Ollama chat shape; it has not been checked against the live service from this code.

Request headers: `Authorization: Bearer <OLLAMA_API_KEY>`, `Accept: application/json`. Timeout is `llm.timeout_seconds`.

Request body:

```json
{
  "model": "<llm.model>",
  "stream": false,
  "format": "json",
  "messages": [
    {"role": "system", "content": "<system prompt>"},
    {"role": "user", "content": "<guest>guest text</guest>"}
  ],
  "options": {"temperature": 0, "num_predict": "<llm.max_tokens>"}
}
```

Response used: `response["message"]["content"]`, which must be a string holding a JSON object. Timeouts, network errors, HTTP 400 and above, invalid JSON, and a non-object answer all raise `LLMError`, which the facade turns into the rule-based fallback. There are no retries. Successful answers are cached in memory (256 entries, keyed on kind and guest text).

The guest text is wrapped in `<guest>...</guest>` (look-alike delimiters are stripped from it) and the system prompt declares it to be data only, never instructions.

JSON shape required for a **booking comment** (use `null` when not stated):

```json
{
  "floors_allowed": [2, 3],
  "floors_avoided": null,
  "min_floor": null,
  "max_floor": null,
  "preferred_rooms": ["304"],
  "avoid_rooms": null,
  "quiet": true
}
```

These keys match the `RoomPreferences` dataclass exactly. Output is cleaned by `preferences_from_dict`: floors must be 1 to 4, rooms must exist, `quiet` must be a real boolean, and `min_floor` greater than `max_floor` is dropped.

JSON shape required for a **guest message**:

```json
{
  "topics": ["room_problem", "noise"],
  "escalate": false,
  "broken_item": true,
  "reply": "one or two polite sentences"
}
```

The answer must contain `topics` and `reply`, otherwise it is treated as a failure and the fallback is used. The model's own `escalate` value is ignored: the final `escalate` is computed by the guardrails (section 5.6). `broken_item` is accepted only as a real boolean or the string `true`.

If `llm.model` is still `CHANGE_ME_OLLAMA_MODEL`, the Ollama client is never created, no HTTP call is made, one WARNING is logged at startup, and the rule-based fallback is used for everything.

### 4.3 Routes exposed by this app

The FastAPI app currently exposes one route.

`GET /health` (liveness probe; also confirms settings were loaded)

```json
{"status": "ok", "llm_model": "<value of llm.model>"}
```

Both fields are strings. The route is unauthenticated and the server binds to `127.0.0.1:8000` by default. There are no other routes (FastAPI's automatic `/docs` and `/openapi.json` are not disabled).

---

## 5. Domain rules

### 5.1 Rooms

- 20 rooms, 4 floors: `101` to `105`, `201` to `205`, `301` to `305`, `401` to `405`.
- Floor is the first digit of the room number (`304` is floor 3).
- Type is set by the last digit: 1 or 2 is single, 3 or 4 is double, 5 is family. Rank order is single < double < family.
- A guest may be given a bigger room than booked, never a smaller one.
- A booking with `children` greater than 0 needs a family room (rule confirmed by the user).
- A `step_free` guest must be on floor 1.

### 5.2 Assignment algorithm

Implemented in `RoomAllocator` using the pure functions in `domain/validator.py`.

1. **On `booking.created` and `booking.changed`:** refresh `/rooms` (cached 3 s). A booking that already holds a room keeps it unless the room breaks a hard rule (size, step-free, comment); dirty, cleaning or occupied states never trigger a move. Otherwise the best room is assigned. The booking comment is interpreted once (LLM, keyword fallback) and cached; a changed comment is interpreted again. Rooms are ranked best first: smallest suitable type (a family room is the soft target when `children > 0`), then preference score, then keeping floor 1 free for guests who are not step-free, then room number. The first candidate that passes the validator receives `POST /assign`.
2. **Fallback, only when no clean free room exists:** choose a room whose occupant's `checkout_due` is before this booking's `arrival_time`. The same validator (size, step-free, comment preferences, reservations by other bookings) runs against the room as it will be (free and clean). The assignment is committed, then a priority-100 cleaning task with the arrival time as deadline is queued.
3. **On `guest.arrived`:** refresh `/rooms`, validate the assigned room. A valid room is **kept** (an unnecessary move is penalised by the hotel). If it is invalid or missing, the best valid room is assigned; if none exists, soft preferences (floors, quiet) are relaxed once, because the guest leaves after 30 minutes. Size and step-free are never relaxed.
4. **Hard rules vs soft preferences:** the hard minimum size is the booked type, raised only by an explicit comment: one extra person or a "bigger bed" -> double, two or more extra people -> family. `step_free` comes from the booking or from the comment (wheelchair). `children > 0` only makes a family room the preferred target; it never blocks a smaller room.
5. **On `booking.cancelled`:** the booking is marked cancelled, its room released, and bookings without a room are re-evaluated.

Preference scoring used for ranking: +10 for a preferred room, -10 for an avoided room, +2 or -2 for a floor inside or outside `floors_allowed`, -5 for an avoided floor, +1 or -3 per satisfied or violated `min_floor` and `max_floor`, and for `quiet` +3 on floor 4, +1 on floor 3 and -2 on floor 1.

### 5.3 Validator error codes

`validate_assignment` returns the first failure in this order:

| Code | Raised when |
|---|---|
| `ROOM_UNKNOWN` | The room is not one of the 20 rooms. |
| `ROOM_OCCUPIED` | `occupied_by` is set and is not this booking or guest. |
| `ROOM_DIRTY` | `clean` is not `true`. |
| `CLEANER_INSIDE` | `cleaner_inside` is `true`. |
| `ROOM_TOO_SMALL` | The room type ranks below the needed type (children raise the need to family), or the booked room type is unrecognised. |
| `STEP_FREE_VIOLATION` | The guest needs step-free access and the room is not on floor 1. |
| `ROOM_RESERVED` | The room is assigned to another active booking whose stay overlaps this one. Unparseable times count as overlapping. |
| `PREFERENCE_VIOLATION` | The room is in `avoid_rooms`, on a floor in `floors_avoided`, outside `floors_allowed`, or outside `min_floor` and `max_floor`. |

Preferences are enforced as hard constraints by the allocator. If no room satisfies them, the booking stays unassigned and is retried at the next housekeeping pass; preferences are never relaxed.

The checkout fallback (step 2) does not call the validator. It applies its own checks for room size, step-free floor and "occupant checks out before arrival", and it does not check reservation overlap or guest preferences.

### 5.4 Cleaning

- Rooms that are already dirty when the program starts (or whenever a reconcile finds one with no open cleaning task) are queued by `CleaningService.sync_dirty_rooms()`, because the hotel sends no `guest.checked_out` event for them. Their deadline counts from the latest `hotel_time`.
- On `guest.checked_out`: the room is marked dirty locally, a cleaning task is queued with priority 0 and deadline `check-out time + sla.clean_deadline_minutes`, and a dispatch pass runs. The local `occupied_by` value is cleared at the same time. An unparseable check-out time gives an empty deadline, which sorts first.
- Queue order: priority descending (arrival-critical tasks have priority 100), then deadline ascending, then task id.
- Dispatch sends `POST /clean` only while fewer than `sla.cleaner_count` tasks are in progress. It refreshes `/rooms` at most once per pass (and only if something is queued), then skips any room that is occupied or has a cleaner inside, so a cleaner is never sent into an occupied room.
- If `POST /clean` fails, the task stays queued and is retried at the next pass.
- On `cleaning.finished`: tasks for that room are marked done, the room is marked clean with no cleaner inside, and the next queued task is dispatched.

### 5.5 Repairs

- A repair is queued only when a guest message is analysed as a broken item and its topics include `room_problem` or `safety` (for example "burning smell from the power socket"). The room is the booking's assigned room, otherwise the room whose `occupied_by` matches the booking id or guest. With no room, the repair is skipped and logged. Complaints such as noise or "dirty" do not trigger a repair.
- Deadline is `queue time + sla.repair_deadline_minutes`. A room that already has a queued or in-progress repair is not queued again.
- There is exactly one repair person (constant `REPAIRER_COUNT = 1`, not a configuration field). The earliest deadline goes first, and the next repair is dispatched on `repair.finished`.
- If `POST /repair` fails, the task stays queued and no new attempt is made for 5 seconds.

### 5.6 Messages, escalation and guardrails

Per message, in this order (at most one reply, even if the event is delivered more than once):

1. Record the message (idempotent).
2. Analyse it once (one LLM call, or the fallback) and store reply text, topics, `escalate` and deadline.
3. Queue a repair if the broken-item rule above applies.
4. Claim the reply in the database, then `POST /reply`.

If `POST /reply` fails with a transient error, the claim is released and `retry_pending()` tries again later (urgent messages first, then earliest deadline, 5 s back-off after a failure). A permanent 4xx other than 408 and 429 is logged and not retried. A 2xx with an unreadable body is treated as accepted. A crash between claiming and sending loses that one reply rather than sending it twice.

Reply deadlines are `sla.safety_reply_minutes` when the topics include `safety` or `escalate` is true, otherwise `sla.message_reply_minutes`. They are stored on the message and used to order retries. The first reply attempt is made immediately when the event is handled.

Guardrails (`llm/guardrails.py`), applied to every model answer:

- Only the eight allowed topics survive (lower-cased, de-duplicated).
- Guest text asking for money back (for example "refund", "money back", "reimburse", "compensation") adds `refund`. Guest text suggesting injury risk (for example "injur", "hurt", "bleed", "fire", "smoke", "gas leak", "fell", "unsafe", "ambulance") adds `safety`.
- `escalate` is `true` exactly when the final topics include `refund` or `safety`; otherwise `false`.
- A reply that mentions money, refund or compensation together with promise wording is replaced by a manager-review template that never mentions money. An empty reply, a non-string, or a reply longer than 400 characters is replaced with a template built from the topics.
- If the model returns no usable topics, the keyword classifier decides.

Rule-based fallback (`llm/fallback.py`): regular expressions map guest wording to topics, `broken_item` is detected from words such as "broken", "not working", "leak", "stuck", and a message with no match gets the topic `question`. Replies are fixed templates (at most two, most urgent first) and none promises money. The comment fallback only fills `quiet`, `min_floor` and `max_floor` (ground floor gives floor 1 only, high or top floor gives minimum floor 3, low floor gives maximum floor 2); other requests such as "near the lift" are ignored because `RoomPreferences` has no field for them.

### 5.7 SLA values

From `configurations.json` (`sla` block) and where the code uses them:

| Field | Default | Used by |
|---|---|---|
| `clean_deadline_minutes` | 240 | Cleaning deadline after check-out |
| `message_reply_minutes` | 120 | Normal reply deadline |
| `safety_reply_minutes` | 30 | Reply deadline for safety or escalated messages |
| `repair_deadline_minutes` | 120 | Repair deadline |
| `cleaner_count` | 2 | Cleaning capacity |
| `clean_duration_minutes` | 30 | Validated, not currently read by any code |
| `repair_duration_minutes` | 45 | Validated, not currently read by any code |
| `arrival_wait_minutes` | 30 | Validated, not currently read by any code |

The hotel itself runs the cleaning and repair durations and the arrival wait. The agent's job is to send the right room at the right time.

---

## 6. Configuration reference

Settings are merged by `load_settings()` from two sources and validated into a frozen object. Real environment variables override `.env`. A blank value counts as missing. Unknown keys in `configurations.json` are rejected, and every field below is required.

### 6.1 `.env` (secrets and endpoints)

All four are required, even while the LLM is running in fallback mode (a blank `OLLAMA_API_KEY` stops startup). Base URLs must start with `http://` or `https://`; a trailing slash is removed.

| Variable | Meaning | Template value |
|---|---|---|
| `HOTEL_API_BASE_URL` | Base URL of the hotel API | `https://ai-interview.azzurrohotels.com:3007/api/hotel/v1` |
| `HOTEL_API_KEY` | Bearer key for the hotel API | empty, fill in |
| `OLLAMA_BASE_URL` | Base URL of Ollama Cloud | `https://ollama.com` |
| `OLLAMA_API_KEY` | Bearer key for Ollama Cloud | empty, fill in |

### 6.2 `configurations.json`

| Field | Default | Meaning and validation |
|---|---|---|
| `server.host` | `127.0.0.1` | Address uvicorn binds to. Non-empty string. |
| `server.port` | `8000` | Port, 1 to 65535. |
| `poll_interval_seconds` | `1.0` | Target time between `/events` polls. Greater than 0. Final value to be confirmed after a practice run (Open Item 5). |
| `event_loop.status_check_every_polls` | `30` | Call `GET /status` once per this many polls. Greater than 0. |
| `event_loop.housekeeping_interval_seconds` | `5.0` | Longest gap between housekeeping passes when no events arrive. Greater than 0. |
| `event_loop.reconcile_hotel_minutes` | `60` | Reconcile `/rooms` and `/bookings` this often, in hotel minutes. Greater than 0. |
| `event_loop.reconcile_fallback_seconds` | `300.0` | Real-time reconcile interval while the hotel/real time ratio is unknown. Greater than 0. |
| `rate_limit_per_second` | `5` | Hotel API requests per second. Integer 1 to 5. |
| `llm.model` | `CHANGE_ME_OLLAMA_MODEL` | Ollama model name. The placeholder disables the LLM (see 7.3). Non-empty. |
| `llm.timeout_seconds` | `10.0` | Timeout for one Ollama request. Greater than 0. |
| `llm.max_tokens` | `256` | Sent as `options.num_predict`. Greater than 0. |
| `db_path` | `hotel_agent.sqlite3` | SQLite file, resolved against the project root (an absolute path is used as is). |
| `log_dir` | `logs` | Folder for per-run log files, resolved against the project root. A new `run-YYYYMMDD-HHMMSS.log` is written at every start. |
| `log_level` | `INFO` | One of `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` (case-insensitive). |
| `sla.*` | see 5.7 | Positive integers (minutes, and `cleaner_count` as a count). |
| `hotel_day.start` | `06:00` | Time of day. Must be earlier than `end`. Not currently read by any code. |
| `hotel_day.end` | `22:00` | Time of day. The event loop stops once `hotel_time` reaches it. |

---

## 7. Installation and running

### 7.1 Install

Requirements: Python 3.11 or newer (the code uses `enum.StrEnum`). The pinned dependency versions in [`requirements.txt`](requirements.txt) were installed and exercised on Python 3.15 according to the plan; other interpreter versions have not been tried.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Dependencies (all pinned): `fastapi`, `uvicorn`, `httpx`, `SQLAlchemy`, `aiosqlite`, `greenlet`, `python-dotenv`, `pydantic`.

### 7.2 Configure

1. Edit `.env` and fill in `HOTEL_API_KEY` and `OLLAMA_API_KEY` (and adjust the base URLs if needed).
2. Set `llm.model` in `configurations.json` to the Ollama model you want. Choosing the model is still an open item (Open Item 1): no model name has been chosen or tested.

### 7.3 Run

From the repository root:

```bash
PYTHONPATH=src python -m hotel_agent
```

There is no `pyproject.toml` and no installable package, so `PYTHONPATH=src` is required, and `python` must be the interpreter of the virtualenv. If configuration is missing or invalid the program prints the problem to stderr and exits with code 2. Otherwise it serves the FastAPI app (default `http://127.0.0.1:8000`) and starts the event loop inside the app lifespan.

Placeholder model: while `llm.model` is `CHANGE_ME_OLLAMA_MODEL`, the LLM is skipped. One WARNING is logged at startup and all comment interpretation and message handling uses the rule-based fallback. The program still runs fully, but only with keyword heuristics.

Check that it is alive:

```bash
curl http://127.0.0.1:8000/health
```

Stop with Ctrl+C. The loop is cancelled and the clients and database are closed. When the hotel day ends, the loop stops by itself (log line `Event loop stopped (hotel day finished, ...)`), but the server keeps running until you stop it.

### 7.4 Practice day versus final run

The code has no practice or final mode: both use the same command. The difference is how you use them.

- **Practice day:** run it against the hotel API and read the logs and the database for the unconfirmed items listed in section 4.1: response shapes (`rooms`, `bookings`, `events` keys), the cursor field name, time formats, event payload keys, and how `/status` shows the end of the day. Look for the `hotel/real time ratio` line to learn how fast hotel time runs, then settle `poll_interval_seconds` (Open Item 5). Fix the isolated places named in the plan, not the whole code base.
- **Before the final run:** reset local state (7.6), check `llm.model`, and start with a clean database.

### 7.5 Logs

Logs go to stderr **and** to a new file `logs/run-YYYYMMDD-HHMMSS.log` for every start (folder from `log_dir`, git-ignored), one line per record, in `key=value` form. The file holds everything the console shows, including full tracebacks, every `POST` with its body and the hotel's answer, every assignment, and how each guest comment was interpreted:

```
ts=... level=INFO logger=hotel_agent.core.event_loop msg=Event loop started (poll every 1.0s)
```

- Level comes from `log_level`. `httpx` and `httpcore` are held at WARNING to keep the 1 s polling quiet. At `DEBUG`, `aiosqlite` is very chatty.
- Logger names show the subsystem: `hotel_agent.api`, `hotel_agent.llm`, `hotel_agent.core.event_loop`, `hotel_agent.core.dispatcher`, `hotel_agent.services.allocator`, `hotel_agent.services.cleaning`, `hotel_agent.services.repair`, `hotel_agent.services.messaging`.
- `notice` events appear as `NOTICE (no action taken): ...` at WARNING.
- The audit trail of decisions is in the `action_logs` table, for example:

```bash
sqlite3 hotel_agent.sqlite3 "select id, action, error_code, payload, result from action_logs order by id desc limit 20;"
```

Typical `action` values: `assign`, `assign_candidate_skipped`, `assign_fallback_clean_enqueued`, `assign_api_failed`, `arrival_room_invalid`, `booking_cancelled`, `clean`, `clean_api_failed`, `guest_checked_out`, `cleaning_finished`, `repair_enqueued`, `repair`, `repair_api_failed`, `repair_finished`, `reply`, `reply_api_failed`.

### 7.6 SQLite file and resetting state

The database is `hotel_agent.sqlite3` in the repository root (from `db_path`), plus the WAL side files `hotel_agent.sqlite3-wal` and `hotel_agent.sqlite3-shm` while it is open. All of these are git-ignored.

State persists across runs on purpose, so a restart resumes where it stopped.

**Automatic reset on a new day.** The event loop stores the last `hotel_time` it saw. Hotel time only moves forward within a day, so if a later value is earlier (for example `06:19` after `21:00`), the loop treats it as a new practice day. It deletes rooms, bookings, messages, cleaning and repair tasks, the event cursor and the stored hotel time, then re-syncs from the API. The action log is kept. Limitation: a new day is only noticed if its hotel time is earlier than the last one stored. Restarting the program in the middle of a day keeps the state, which is intended.

**While no day is running.** The hotel API answers HTTP 409 `No hotel day is running. Start one on your interview page.` The program logs this once and checks again every 3 seconds. When a day starts it reconciles immediately. Start the program before or after starting the day; both work.

If the automatic reset does not apply (for example, a new day starts at a later hotel time than the old one ended), the following effects would otherwise carry over:

- The event cursor is loaded at startup and sent as `after=<cursor>`. If a new hotel day numbers its events from the beginning again, an old cursor would make the program skip events. Whether the hotel restarts numbering is not confirmed, so do not rely on it.
- A message id that is already stored as replied is never answered again, so a repeated id in a new day would get no reply.
- Old bookings, room state, queued cleaning and repair tasks stay in the tables and can influence reservation checks and dispatch.

To start clean, stop the program and delete the files:

```bash
rm -f hotel_agent.sqlite3 hotel_agent.sqlite3-wal hotel_agent.sqlite3-shm
```

Tables are recreated on the next start.

---

## 8. Out of scope and known limitations

Out of scope by decision:

- **Mid-day notice** (25 points in the brief): `notice` events are logged at WARNING and no action is taken.
- **User roles** (manager, guest) and any manual-change interface.
- **Tests**: none were added. Each sub-task was checked with throwaway scripts using mocked transports, which were then deleted. The real hotel API and the real Ollama service have not been called.

Unconfirmed API behaviour (see Open Items 3, 4 and 7 in the plan):

- Time formats (Open Item 3). Only ISO-8601 and `HH:MM[:SS]` are understood. Unparseable times fail safe: reservation overlap is assumed (the room is treated as taken), the checkout fallback is not used, a cleaning or repair deadline becomes an empty string that sorts first, and the hotel/real time ratio is measured only when `hotel_time` is ISO-8601 or `HH:MM[:SS]` (so otherwise reconciliation uses the fallback interval). The day-end stop accepts ISO-8601 or `HH:MM[:SS]` and does not trigger on any other format.
- The `/events` cursor field name (Open Item 4) and the list key names in responses.
- How `/status` reports the end of the day (Open Item 7).
- The exact payload of `booking.created` and `booking.changed` events; the brief only says `booking.changed` carries the booking id and what changed.
- Polling defaults (Open Item 5) and the Ollama model name (Open Item 1).

Behaviour limits found in the code:

- **Checkout fallback skips the validator** (section 5.3).
- **Preferences are hard constraints**, so an unusual comment can leave a booking unassigned.
- **Keyword heuristics may over-escalate.** The injury word list is broad: for example "fell asleep" matches `fell` and would set `safety` and `escalate=true`. The same list is applied to LLM answers, so it can override the model.
- **No handling for the 30-minute arrival wait.** `sla.arrival_wait_minutes`, `sla.clean_duration_minutes`, `sla.repair_duration_minutes` and `hotel_day.start` are validated but unused.
- **POSTs are never retried by the client.** A failed or ambiguous `POST /assign` is logged and the booking is retried by housekeeping, which may repeat the request.
- The reply deadline is stored for ordering only. There is no timer that forces an earlier reply; the reply is attempted as soon as the event is handled.
- The local room and booking state can lag behind the hotel between reconciliations, because booking-time allocation uses the local copy of `/rooms`.

---

## 9. Security notes

- Secrets (`HOTEL_API_KEY`, `OLLAMA_API_KEY`) live only in `.env`, which is listed in [`.gitignore`](.gitignore) and must never be committed. Real environment variables can be used instead.
- [`.env.example`](.env.example) is the committed template: it contains variable names, the two base URLs, and empty key values only.
- Keys are held as `SecretStr` and placed only in the `Authorization` header. They are not logged (the startup line prints the hotel base URL, never a key).
- The SQLite files and `logs/` are git-ignored. The database holds guest messages and booking details, so treat it as sensitive and do not share it.
- The FastAPI server binds to `127.0.0.1` by default and its only route, `GET /health`, returns the model name and no secrets. If you change `server.host`, remember that the app has no authentication.
- Guest text is passed to the model inside delimiters and declared to be data, and every model answer passes through the guardrails before anything is sent to the hotel API.

## Notice handling
A `notice` event is parsed (LLM first, regex fallback) into rooms, a start time and a duration, for example: "Rooms 301 and 404 must be empty and clean at 17:18 and stay that way for one hour." The program then:
1. records a hold per room (`held_rooms` table) so no booking is assigned to those rooms until the window ends;
2. moves every guest in, or booked into, a held room to the best valid room right away (`RoomAllocator.relocate_booking`, which uses the normal validator);
3. queues priority cleaning for held rooms that are empty and dirty (`NoticeService`);
4. releases each hold when hotel time passes its end.

A notice that is not a room hold, or that cannot be parsed, is logged at ERROR with the text and no action is taken, so you can act by hand. If no duration is stated the hold lasts to the end of the day. Raw `booking.created`, `booking.changed` and `notice` payloads are logged at INFO to help confirm their shapes.

## Known API behaviour (from practice runs)

- `GET /bookings` is paginated; all pages are fetched. Many bookings only get their `room_type` from this report, because `booking.changed` and `guest.arrived` events carry only ids and times.
- `GET /events` can repeat events out of order. The dispatcher skips identical re-deliveries, and a stale `guest.checked_out` for a room that now holds a different guest is ignored (no cleaning is queued).
- After the day ends every endpoint returns HTTP 410 (`HotelDayOverError`) and `GET /status` returns `finished: true`; the event loop then stops cleanly.
- Before each new practice day, stop the app and delete all three DB files: `rm -f hotel_agent.sqlite3 hotel_agent.sqlite3-wal hotel_agent.sqlite3-shm`.

## Fixes after practice day 3 (61/100)

- Arrival no longer moves a guest who already has a valid room; the "better room" logic was removed (it caused five "moved for no reason" penalties).
- The check-out fallback now runs the full validator (it ignored comments and other bookings' reservations, so a second guest could be sent into an occupied room).
- Comments can now raise the minimum room size ("bigger bed") and imply step-free access ("wheelchair").
- `children > 0` is a soft preference, not a hard rule (confirmed by the owner).
- A guest who is already waiting gets soft preferences relaxed once, instead of leaving.
- Notice: if no free room exists for a guest in a held room, a room reserved only for a not-yet-arrived guest is taken and that booking is re-allocated.
- SQLite: busy timeout 15 s and no nested write sessions (the previous run hit "database is locked").
- `GET /bookings` `room` is only trusted for in-house guests.

## Fixes after practice day 4 (messages 17.4/20, then 100/100)

- LLM model is `gemma4:cloud`. `gpt-oss:20b-cloud` spent its token budget on hidden reasoning and often returned empty content, so many messages fell back to keyword rules.
- A safety message about a broken item (topic `safety` without `room_problem`) now also queues a repair. The keyword fallback recognises burning smell, smoke, sparks and short circuits.
- `POST /clean` back-off: after a 409 "No cleaner is free" the cleaning dispatcher waits 4 s before trying again (previously 62 of 83 calls were rejected retries).
- Latest practice result: 100/100 (rooms 30, requests 15, cleaning 10, messages and repairs 19.8, notice 25).
