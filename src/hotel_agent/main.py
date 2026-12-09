"""Entry point: load configuration, build the FastAPI app, and serve it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request

from hotel_agent.api import HotelApiClient
from hotel_agent.config import ConfigError, Settings, load_settings
from hotel_agent.core import EventDispatcher, EventLoop, configure_logging
from hotel_agent.db import create_db_engine, create_session_factory, init_db
from hotel_agent.llm import LLMService
from hotel_agent.services import (
    CleaningService,
    MessagingService,
    NoticeService,
    RepairService,
    RoomAllocator,
)

logger = logging.getLogger("hotel_agent")


def create_app(settings: Settings) -> FastAPI:
    """Build the FastAPI application around already-validated settings."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        # Later sub-tasks (services, event loop) start and stop here too.
        logger.info(
            "Configuration loaded (hotel API: %s, LLM model: %s, db: %s)",
            settings.secrets.hotel_api_base_url,
            settings.llm.model,
            settings.db_path,
        )
        app.state.hotel_client = HotelApiClient(settings)
        # Separate from the hotel client: not subject to the hotel rate limiter.
        app.state.llm = LLMService(settings)

        engine = create_db_engine(settings.db_path)
        await init_db(engine)
        app.state.db_engine = engine
        app.state.db = create_session_factory(engine)
        app.state.db_session_factory = app.state.db
        app.state.cleaning = CleaningService(
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            settings=settings,
        )
        app.state.allocator = RoomAllocator(
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            llm_service=app.state.llm,
            settings=settings,
            cleaning_hook=app.state.cleaning.on_arrival_cleaning_hook,
        )
        app.state.repair = RepairService(
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            settings=settings,
        )
        app.state.messaging = MessagingService(
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            llm_service=app.state.llm,
            settings=settings,
            repair_service=app.state.repair,
        )
        app.state.notice = NoticeService(
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            llm_service=app.state.llm,
            allocator=app.state.allocator,
            cleaning=app.state.cleaning,
        )
        app.state.event_loop = EventLoop(
            settings=settings,
            hotel_client=app.state.hotel_client,
            session_factory=app.state.db,
            dispatcher=EventDispatcher(
                hotel_client=app.state.hotel_client,
                session_factory=app.state.db,
                allocator=app.state.allocator,
                cleaning=app.state.cleaning,
                repair=app.state.repair,
                messaging=app.state.messaging,
                notice=app.state.notice,
            ),
            allocator=app.state.allocator,
            cleaning=app.state.cleaning,
            repair=app.state.repair,
            messaging=app.state.messaging,
            notice=app.state.notice,
        )
        app.state.event_loop_task = None
        try:
            # Reconcile once and load the cursor, then poll in the background.
            await app.state.event_loop.start()
            app.state.event_loop_task = asyncio.create_task(
                app.state.event_loop.run(), name="hotel-event-loop"
            )
            yield
        finally:
            task = app.state.event_loop_task
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # The loop is gone; now close what it used, the DB last.
            await app.state.llm.aclose()
            await app.state.hotel_client.aclose()
            await app.state.db_engine.dispose()

    app = FastAPI(title="Hotel Agent", lifespan=lifespan)

    @app.get("/health")
    async def health(request: Request) -> dict[str, str]:
        """Liveness probe; also confirms settings were loaded."""
        loaded: Settings = request.app.state.settings
        return {"status": "ok", "llm_model": loaded.llm.model}

    return app


def main() -> int:
    """Validate configuration (fail fast), then serve. Returns the process exit code."""
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"hotel_agent: {exc}", file=sys.stderr)
        return 2

    log_file = configure_logging(settings.log_level, settings.log_dir)
    logging.getLogger("hotel_agent").info("Logging this run to %s", log_file)
    uvicorn.run(
        create_app(settings),
        host=settings.server.host,
        port=settings.server.port,
        log_level=settings.log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
