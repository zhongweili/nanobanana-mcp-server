"""
Image storage and serving service for handling large generated images.
Provides file-based storage with thumbnail generation.

Expired images are no longer deleted: until 0.4.7 this store removed images an
hour after they were generated, including images the user had no other copy of.
``expires_at`` is still recorded for compatibility but nothing acts on it.
"""

from pathlib import Path
from typing import Dict, List, Optional, Any
from dataclasses import dataclass
import json
import logging

from ..config.settings import GeminiConfig


@dataclass
class StoredImageInfo:
    """Information about a stored image."""

    id: str
    filename: str
    full_path: str
    thumbnail_path: str
    size_bytes: int
    thumbnail_size_bytes: int
    mime_type: str
    created_at: float
    expires_at: float
    width: int
    height: int
    thumbnail_width: int
    thumbnail_height: int
    metadata: Dict[str, Any]


class ImageStorageService:
    """Read-only view of the 0.4.7 ``temp_images`` registry (``file://images/{id}``).

    Nothing writes here since 0.4.8; handles live in ``store.ImageStore``. Removed in T7.
    """

    def __init__(self, config: GeminiConfig, base_dir: Optional[str] = None):
        self.config = config
        self.base_dir = Path(base_dir or "temp_images")
        self.thumbnails_dir = self.base_dir / "thumbnails"
        self.metadata_file = self.base_dir / "image_registry.json"
        self.logger = logging.getLogger(__name__)

        # Default settings
        self.default_ttl_seconds = 3600  # 1 hour
        self.thumbnail_max_size = (256, 256)
        self.thumbnail_quality = 85
        self.max_thumbnail_bytes = 50 * 1024  # 50KB

        # Load existing metadata. Directories are created on first store, so an
        # unused store leaves nothing behind in the output directory.
        self.image_registry: Dict[str, StoredImageInfo] = self._load_registry()

    def _load_registry(self) -> Dict[str, StoredImageInfo]:
        """Load image registry from disk."""
        if not self.metadata_file.exists():
            return {}

        try:
            with open(self.metadata_file, "r") as f:
                data = json.load(f)

            registry = {}
            for image_id, info_dict in data.items():
                registry[image_id] = StoredImageInfo(**info_dict)

            self.logger.debug(f"Loaded {len(registry)} images from registry")
            return registry

        except Exception as e:
            self.logger.error(f"Failed to load image registry: {e}")
            return {}

    def get_image_info(self, image_id: str) -> Optional[StoredImageInfo]:
        """Get information about a stored image."""
        return self.image_registry.get(image_id)

    def get_image_bytes(self, image_id: str, thumbnail: bool = False) -> Optional[bytes]:
        """Retrieve image bytes by ID."""
        info = self.get_image_info(image_id)
        if not info:
            return None

        path = info.thumbnail_path if thumbnail else info.full_path

        try:
            with open(path, "rb") as f:
                return f.read()
        except Exception as e:
            self.logger.error(f"Failed to read image {image_id}: {e}")
            return None

    def list_images(self) -> List[StoredImageInfo]:
        """List all stored images."""
        return list(self.image_registry.values())

    def get_storage_stats(self) -> Dict[str, Any]:
        """Get storage statistics."""

        total_size = sum(info.size_bytes for info in self.image_registry.values())
        total_thumbnail_size = sum(
            info.thumbnail_size_bytes for info in self.image_registry.values()
        )

        return {
            "total_images": len(self.image_registry),
            "total_size_bytes": total_size,
            "total_size_mb": round(total_size / (1024 * 1024), 2),
            "total_thumbnail_size_bytes": total_thumbnail_size,
            "total_thumbnail_size_kb": round(total_thumbnail_size / 1024, 2),
            "base_directory": str(self.base_dir),
            "default_ttl_seconds": self.default_ttl_seconds,
        }
