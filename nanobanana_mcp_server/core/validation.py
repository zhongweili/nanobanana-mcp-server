"""Input validation utilities."""

from .exceptions import ValidationError


def validate_file_path(path: str) -> None:
    """Validate file path for uploads."""
    if not path or not path.strip():
        raise ValidationError("File path cannot be empty")

    # Basic path traversal protection
    if ".." in path or path.startswith("/"):
        raise ValidationError("Invalid file path: potential security risk")

    import os

    if not os.path.exists(path):
        raise ValidationError(f"File not found: {path}")

    if not os.path.isfile(path):
        raise ValidationError(f"Path is not a file: {path}")


