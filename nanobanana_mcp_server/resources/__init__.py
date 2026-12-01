"""MCP resources: image handles (``nanobanana://images/…``) and ``nanobanana://models``."""

from .image_handles import register_image_resources
from .models import register_models_resource

__all__ = ["register_image_resources", "register_models_resource"]
