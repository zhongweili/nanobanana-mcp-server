"""Application services, built once by the app factory and injected through the lifespan.

There are no module-level service instances (design 4.1). ``build_services()``
constructs an ``AppServices``; ``NanoBananaMCP`` runs ``AppServices.running()``
as its FastMCP lifespan, which opens the handle store, runs the expiry purge as a
background task (at start, then hourly), and on exit cancels the task and closes
the SQLite connection. Tools and resources fetch the container with
``services_from(ctx)``.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import logging
import os
from typing import TYPE_CHECKING, Any

from ..config.settings import (
    FlashImageConfig,
    GeminiConfig,
    ModelSelectionConfig,
    ModelTier,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from ..core.progress_tracker import ProgressTracker
from ..engine import ImageEngine
from ..store import PURGE_INTERVAL_SECONDS, ImageStore, retention_days_from_env
from .file_service import FileService
from .files_api_service import FilesAPIService
from .gemini_client import GeminiClient
from .image_database_service import ImageDatabaseService
from .image_storage_service import ImageStorageService
from .maintenance_service import MaintenanceService
from .model_selector import ModelSelector

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

logger = logging.getLogger(__name__)

LIFESPAN_KEY = "services"


@dataclass
class AppServices:
    """Everything the tools and resources need, owned by one server instance."""

    server_config: ServerConfig
    engine: ImageEngine
    selector: ModelSelector
    progress: ProgressTracker = field(default_factory=ProgressTracker)
    # Legacy surfaces kept until T7 (upload_file, maintenance, file_id, file:// and progress://).
    file_service: FileService | None = None
    files_api: FilesAPIService | None = None
    maintenance: MaintenanceService | None = None
    legacy_storage: ImageStorageService | None = None
    # Handle store: either opened by the lifespan (``store_opener``) or supplied
    # by the caller (``store``), in which case the caller also closes it.
    store_opener: Callable[[], ImageStore] | None = None
    store: ImageStore | None = None
    purge_interval: float = PURGE_INTERVAL_SECONDS
    _owns_store: bool = field(default=False, init=False, repr=False)
    _purge_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.engine.store = self.store
        if self.engine.progress is None:
            self.engine.progress = self.progress

    # --- store lifecycle ---------------------------------------------------------

    def open_store(self) -> ImageStore | None:
        """Open the store if it is not open. A failure leaves generation working without handles."""
        if self.store is None and self.store_opener is not None:
            try:
                self.store = self.store_opener()
                self._owns_store = True
            except Exception as e:
                logger.error(f"Image store unavailable: {e}")
        self.engine.store = self.store
        return self.store

    def close_store(self) -> None:
        """Close the store if this object opened it."""
        store, owned = self.store, self._owns_store
        if owned:
            self.store = None
            self._owns_store = False
            self.engine.store = None
            if store is not None:
                try:
                    store.close()
                except Exception as e:
                    logger.warning(f"Closing the image store failed: {e}")

    async def purge_loop(self) -> None:
        """Expire images at start, then every ``purge_interval`` seconds (design 4.4)."""
        while True:
            store = self.store
            if store is not None:
                purge = asyncio.ensure_future(asyncio.to_thread(store.purge_expired))
                try:
                    await asyncio.shield(purge)
                except asyncio.CancelledError:
                    # Cancelling cannot stop the worker thread: wait for it, so the
                    # lifespan never closes the store under a running purge.
                    with contextlib.suppress(Exception):
                        await purge
                    raise
                except Exception as e:
                    logger.warning(f"Image expiry purge failed: {e}")
            await asyncio.sleep(self.purge_interval)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[AppServices]:
        """Lifespan body: open the store, run the purge task; undo both on exit."""
        await asyncio.to_thread(self.open_store)
        self._purge_task = asyncio.create_task(self.purge_loop(), name="nanobanana-purge")
        try:
            yield self
        finally:
            task, self._purge_task = self._purge_task, None
            if task is not None:
                task.cancel()
                # Returns only after an in-flight purge thread has finished.
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self.close_store()


def services_from(ctx: Any = None) -> AppServices:
    """The ``AppServices`` of the running server.

    ``ctx`` is the FastMCP ``Context`` (or anything with ``lifespan_context``);
    without one, the current request's context is used.
    """
    if ctx is None:
        from fastmcp.server.dependencies import get_context

        try:
            ctx = get_context()
        except RuntimeError as e:
            raise RuntimeError("Services not initialized: no active request context") from e
    try:
        services = ctx.lifespan_context.get(LIFESPAN_KEY)
    except (AttributeError, RuntimeError) as e:
        raise RuntimeError("Services not initialized: no lifespan context") from e
    if not isinstance(services, AppServices):
        raise RuntimeError("Services not initialized: the server lifespan has not started")
    return services


def build_services(
    server_config: ServerConfig,
    gemini_config: GeminiConfig | None = None,
    *,
    selection_config: ModelSelectionConfig | None = None,
) -> AppServices:
    """Construct the services once (app factory). Opens nothing; the lifespan does."""
    gemini_config = gemini_config or GeminiConfig.from_env()
    out_dir = server_config.image_output_dir
    progress = ProgressTracker()

    model_configs: dict[ModelTier, Any] = {
        ModelTier.FLASH: FlashImageConfig.from_env(),
        ModelTier.PRO: ProImageConfig.from_env(),
        ModelTier.NB2: NanoBanana2Config.from_env(),
    }
    clients = {tier: GeminiClient(server_config, cfg) for tier, cfg in model_configs.items()}
    engine = ImageEngine(
        clients,
        output_dir=out_dir,
        progress=progress,
        max_concurrency=max(1, server_config.max_concurrent_requests),
    )

    legacy_client = GeminiClient(server_config, gemini_config)
    database = ImageDatabaseService(db_path=os.path.join(out_dir, "images.db"))
    files_api = FilesAPIService(legacy_client, database)

    return AppServices(
        server_config=server_config,
        engine=engine,
        selector=ModelSelector(selection_config or ModelSelectionConfig.from_env(), model_configs),
        progress=progress,
        file_service=FileService(legacy_client),
        files_api=files_api,
        maintenance=MaintenanceService(files_api, database, out_dir),
        # 0.4.7 and earlier wrote NB2/Pro images here; read-only since 0.4.8.
        legacy_storage=ImageStorageService(gemini_config, os.path.join(out_dir, "temp_images")),
        store_opener=lambda: ImageStore.open(out_dir, retention_days=retention_days_from_env()),
    )


__all__ = ["LIFESPAN_KEY", "AppServices", "build_services", "services_from"]
