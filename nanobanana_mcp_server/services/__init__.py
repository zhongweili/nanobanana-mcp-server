"""Service registry for dependency injection."""

import logging
import os
from typing import Optional

from ..config.settings import (
    FlashImageConfig,
    GeminiConfig,
    ModelSelectionConfig,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from ..store import ImageStore, retention_days_from_env
from .enhanced_image_service import EnhancedImageService
from .file_image_service import FileImageService
from .file_service import FileService
from .files_api_service import FilesAPIService
from .gemini_client import GeminiClient
from .image_database_service import ImageDatabaseService
from .image_storage_service import ImageStorageService
from .maintenance_service import MaintenanceService
from .model_selector import ModelSelector
from .pro_image_service import ProImageService

# Global service instances (initialized by the server)
_gemini_client: GeminiClient | None = None
_file_image_service: FileImageService | None = None
_file_service: FileService | None = None
_enhanced_image_service: EnhancedImageService | None = None
_files_api_service: FilesAPIService | None = None
_image_database_service: ImageDatabaseService | None = None
_image_storage_service: ImageStorageService | None = None
_maintenance_service: MaintenanceService | None = None

_server_config: ServerConfig | None = None

# Multi-model support services
_flash_gemini_client: GeminiClient | None = None
_pro_gemini_client: GeminiClient | None = None
_pro_image_service: ProImageService | None = None
_nb2_gemini_client: GeminiClient | None = None
_nb2_image_service: ProImageService | None = None
_model_selector: ModelSelector | None = None

# Image handles and their metadata (state.db under IMAGE_OUTPUT_DIR/.nanobanana)
_image_store_service: ImageStore | None = None


def initialize_services(server_config: ServerConfig, gemini_config: GeminiConfig):
    """Initialize all services with configurations (legacy + multi-model)."""
    global \
        _gemini_client, \
        _file_image_service, \
        _file_service, \
        _enhanced_image_service, \
        _files_api_service, \
        _image_database_service, \
        _image_storage_service, \
        _maintenance_service, \
        _flash_gemini_client, \
        _pro_gemini_client, \
        _pro_image_service, \
        _nb2_gemini_client, \
        _nb2_image_service, \
        _model_selector, \
        _image_store_service, \
        _server_config

    _server_config = server_config

    # Initialize core services (legacy compatibility)
    _gemini_client = GeminiClient(server_config, gemini_config)
    _file_image_service = FileImageService(_gemini_client, gemini_config, server_config)
    _file_service = FileService(_gemini_client)

    # Initialize enhanced services for workflows.md implementation
    out_dir = server_config.image_output_dir
    _image_database_service = ImageDatabaseService(db_path=os.path.join(out_dir, "images.db"))
    # Legacy store for images from 0.4.7 and earlier. New Pro/NB2 images are
    # written to out_dir instead; nothing in temp_images is deleted.
    temp_images_dir = os.path.join(out_dir, "temp_images")
    _image_storage_service = ImageStorageService(gemini_config, temp_images_dir)
    _files_api_service = FilesAPIService(_gemini_client, _image_database_service)
    _enhanced_image_service = EnhancedImageService(
        _gemini_client, _files_api_service, _image_database_service, gemini_config, out_dir
    )
    _maintenance_service = MaintenanceService(_files_api_service, _image_database_service, out_dir)

    # Handle store. A failure here must not stop image generation: results then
    # carry image_id/uri = None and the image resources answer "not found".
    if _image_store_service is not None:
        try:
            _image_store_service.close()
        except Exception as e:
            logging.getLogger(__name__).warning(f"Closing the previous image store failed: {e}")
    _image_store_service = None
    try:
        _image_store_service = ImageStore.open(out_dir, retention_days=retention_days_from_env())
    except Exception as e:
        logging.getLogger(__name__).error(f"Image store unavailable at {out_dir}: {e}")

    # Initialize multi-model support services
    flash_config = FlashImageConfig.from_env()
    pro_config = ProImageConfig.from_env()
    selection_config = ModelSelectionConfig.from_env()

    # Create separate Gemini clients for each model
    _flash_gemini_client = GeminiClient(server_config, flash_config)
    _pro_gemini_client = GeminiClient(server_config, pro_config)

    # Create Pro image service (Flash uses existing _file_image_service)
    _pro_image_service = ProImageService(
        _pro_gemini_client, pro_config, _image_storage_service, output_dir=out_dir
    )

    # Create NB2 image service (Gemini 3.1 Flash Image — Flash speed + Pro quality)
    nb2_config = NanoBanana2Config.from_env()
    _nb2_gemini_client = GeminiClient(server_config, nb2_config)
    _nb2_image_service = ProImageService(
        _nb2_gemini_client, nb2_config, _image_storage_service, output_dir=out_dir
    )

    # Create model selector
    _model_selector = ModelSelector(
        _file_image_service,  # Flash service
        _pro_image_service,  # Pro service
        _nb2_image_service,  # NB2 service
        selection_config,
    )


def get_image_service() -> FileImageService:
    """Get the image service instance."""
    if _file_image_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _file_image_service


def get_file_service() -> FileService:
    """Get the file service instance."""
    if _file_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _file_service


def get_gemini_client() -> GeminiClient:
    """Get the Gemini client instance."""
    if _gemini_client is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _gemini_client


def get_file_image_service() -> FileImageService:
    """Get the file image service instance."""
    if _file_image_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _file_image_service


def get_enhanced_image_service() -> EnhancedImageService:
    """Get the enhanced image service instance (workflows.md implementation)."""
    if _enhanced_image_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _enhanced_image_service


def get_files_api_service() -> FilesAPIService:
    """Get the Files API service instance."""
    if _files_api_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _files_api_service


def get_image_database_service() -> ImageDatabaseService:
    """Get the image database service instance."""
    if _image_database_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _image_database_service


def get_maintenance_service() -> MaintenanceService:
    """Get the maintenance service instance."""
    if _maintenance_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _maintenance_service


def get_image_storage_service() -> ImageStorageService:
    """Get the image storage service instance."""
    if _image_storage_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _image_storage_service


def get_pro_image_service() -> ProImageService:
    """Get the Pro image service instance."""
    if _pro_image_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _pro_image_service


def get_nb2_image_service() -> ProImageService:
    """Get the Nano Banana 2 image service instance."""
    if _nb2_image_service is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _nb2_image_service


def get_model_selector() -> ModelSelector:
    """Get the model selector instance."""
    if _model_selector is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _model_selector


def get_image_store() -> ImageStore:
    """Get the image handle store."""
    if _image_store_service is None:
        raise RuntimeError("Image store not initialized. Call initialize_services() first.")
    return _image_store_service


def get_server_config() -> ServerConfig:
    """Get the server config instance."""
    if _server_config is None:
        raise RuntimeError("Services not initialized. Call initialize_services() first.")
    return _server_config
