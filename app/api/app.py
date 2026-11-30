from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.deps import STATIC_DIR
from app.api.routes import assets, media, metrics_dash, qc_export, runs
from app.core.config import Settings, load_settings
from app.orchestrator.executor import QueueExecutor, SyncExecutor
from app.orchestrator.worker import SQLiteWorker
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database


def create_app(settings: Settings | None = None, *, enable_worker: bool = True) -> FastAPI:
    """Create the FastAPI Web UI application with lifespan-managed DB and worker."""
    resolved_settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        for sub in ("", "artifacts", "blobs", "logs", "exports", "media"):
            resolved_settings.data_path(sub).mkdir(parents=True, exist_ok=True)

        db = Database(resolved_settings.data_path("pipeline.db"))
        db.migrate()
        blobs = BlobStore(resolved_settings.data_path("blobs"))
        store = ArtifactStore(db, resolved_settings.data_path("artifacts"), blobs)
        lineage = LineageService(db, store)
        review = ReviewService(
            db=db,
            artifact_store=store,
            lineage=lineage,
            actor=resolved_settings.actor,
        )
        orchestrator = PipelineOrchestrator(
            settings=resolved_settings,
            db=db,
            artifact_store=store,
            blobs=blobs,
            review=review,
            lineage=lineage,
            actor=resolved_settings.actor,
        )

        worker: SQLiteWorker | None = None
        if enable_worker:
            worker = SQLiteWorker(
                settings=resolved_settings,
                db=db,
                artifact_store=store,
                blobs=blobs,
            )
            worker.start_background()
            executor = QueueExecutor(db, actor=resolved_settings.actor)
        else:
            executor = SyncExecutor(orchestrator, actor=resolved_settings.actor)

        app.state.settings = resolved_settings
        app.state.db = db
        app.state.blobs = blobs
        app.state.store = store
        app.state.lineage = lineage
        app.state.review = review
        app.state.orchestrator = orchestrator
        app.state.executor = executor
        app.state.worker = worker

        try:
            yield
        finally:
            if worker is not None:
                worker.stop()
            db.close()

    fastapi_app = FastAPI(
        title="Video Pipelines Studio",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    fastapi_app.include_router(media.router)
    fastapi_app.include_router(runs.router)
    fastapi_app.include_router(qc_export.router)
    fastapi_app.include_router(metrics_dash.router)
    fastapi_app.include_router(assets.router)
    return fastapi_app
