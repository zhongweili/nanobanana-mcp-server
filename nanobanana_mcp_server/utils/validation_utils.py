"""Additional validation utilities beyond core validation."""

import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from ..core.exceptions import ValidationError

# Supported image extensions for output path detection
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def validate_display_name(display_name: str) -> None:
    """Validate file display name."""
    if not display_name or not display_name.strip():
        raise ValidationError("Display name cannot be empty")

    if len(display_name) > 256:
        raise ValidationError("Display name too long (max 256 characters)")

    # Check for invalid characters
    invalid_chars = ["<", ">", ":", '"', "|", "?", "*", "\\", "/"]
    for char in invalid_chars:
        if char in display_name:
            raise ValidationError(f"Display name contains invalid character: {char}")


def validate_positive_integer(
    value: Any, name: str, min_value: int = 1, max_value: int | None = None
) -> None:
    """Validate that a value is a positive integer within bounds."""
    if not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer")

    if value < min_value:
        raise ValidationError(f"{name} must be at least {min_value}")

    if max_value and value > max_value:
        raise ValidationError(f"{name} must be at most {max_value}")


def validate_string_length(
    value: str, name: str, min_length: int = 0, max_length: int | None = None
) -> None:
    """Validate string length."""
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")

    if len(value) < min_length:
        raise ValidationError(f"{name} must be at least {min_length} characters")

    if max_length and len(value) > max_length:
        raise ValidationError(f"{name} must be at most {max_length} characters")


def validate_email(email: str) -> None:
    """Validate email address format."""
    email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    if not re.match(email_pattern, email):
        raise ValidationError("Invalid email address format")


def validate_url(url: str, allowed_schemes: list[str] | None = None) -> None:
    """Validate URL format and scheme."""
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            raise ValidationError("Invalid URL format")

        if allowed_schemes and parsed.scheme not in allowed_schemes:
            raise ValidationError(f"URL scheme must be one of: {', '.join(allowed_schemes)}")

    except Exception as e:
        raise ValidationError(f"Invalid URL: {e}")


def validate_input_image_path(path: str, index: int | None = None) -> Path:
    """Return the resolved path of a supported input image.

    Accepts absolute paths, home-relative paths, and symlinks to image files.
    Both the requested name and the resolved file must use an extension in
    ``IMAGE_EXTENSIONS``, so a non-image cannot be read by renaming or linking it.
    """
    label = f"Input image {index}" if index is not None else "Input image"
    if not path or not str(path).strip():
        raise ValidationError(f"{label} path cannot be empty")

    requested = Path(os.path.expanduser(path))
    resolved = requested.resolve()
    allowed = ", ".join(sorted(IMAGE_EXTENSIONS))
    if not resolved.exists():
        raise ValidationError(f"{label} not found: {path}")
    if not resolved.is_file():
        raise ValidationError(f"{label} is not a file: {path}")
    if (
        requested.suffix.lower() not in IMAGE_EXTENSIONS
        or resolved.suffix.lower() not in IMAGE_EXTENSIONS
    ):
        raise ValidationError(f"{label} must be an image file ({allowed}): {path}")
    return resolved


def validate_file_extension(filename: str, allowed_extensions: list[str]) -> None:
    """Validate file extension."""
    if not filename:
        raise ValidationError("Filename cannot be empty")

    file_ext = os.path.splitext(filename)[1].lower()
    if file_ext not in [ext.lower() for ext in allowed_extensions]:
        raise ValidationError(f"File extension must be one of: {', '.join(allowed_extensions)}")


def validate_json_structure(
    data: Any, required_fields: list[str], optional_fields: list[str] | None = None
) -> None:
    """Validate JSON structure has required fields."""
    if not isinstance(data, dict):
        raise ValidationError("Data must be a JSON object")

    # Check required fields
    missing_fields = []
    for field in required_fields:
        if field not in data:
            missing_fields.append(field)

    if missing_fields:
        raise ValidationError(f"Missing required fields: {', '.join(missing_fields)}")

    # Check for unexpected fields
    if optional_fields is not None:
        allowed_fields = set(required_fields + optional_fields)
        unexpected_fields = set(data.keys()) - allowed_fields
        if unexpected_fields:
            raise ValidationError(f"Unexpected fields: {', '.join(unexpected_fields)}")


def validate_color_hex(color: str) -> None:
    """Validate hex color format."""
    hex_pattern = r"^#([A-Fa-f0-9]{6}|[A-Fa-f0-9]{3})$"
    if not re.match(hex_pattern, color):
        raise ValidationError("Invalid hex color format (expected #RRGGBB or #RGB)")


def validate_aspect_ratio(
    width: int, height: int, min_ratio: float = 0.1, max_ratio: float = 10.0
) -> None:
    """Validate aspect ratio is within reasonable bounds."""
    if width <= 0 or height <= 0:
        raise ValidationError("Width and height must be positive")

    ratio = width / height
    if ratio < min_ratio or ratio > max_ratio:
        raise ValidationError(
            f"Aspect ratio {ratio:.2f} is outside valid range ({min_ratio}-{max_ratio})"
        )


def sanitize_filename(filename: str) -> str:
    """Sanitize filename by removing/replacing invalid characters."""
    # Remove path separators
    filename = os.path.basename(filename)

    # Replace invalid characters with underscores
    invalid_chars = '<>:"|?*\\'
    for char in invalid_chars:
        filename = filename.replace(char, "_")

    # Remove leading/trailing dots and spaces
    filename = filename.strip(". ")

    # Ensure it's not empty
    if not filename:
        filename = "untitled"

    return filename


def validate_content_type(content_type: str, allowed_types: list[str]) -> None:
    """Validate content type against allowed types."""
    if not content_type:
        raise ValidationError("Content type cannot be empty")

    # Normalize content type (remove charset, etc.)
    main_type = content_type.split(";")[0].strip().lower()

    if main_type not in [t.lower() for t in allowed_types]:
        raise ValidationError(
            f"Content type '{main_type}' not allowed. Allowed types: {', '.join(allowed_types)}"
        )


def validate_rate_limit_params(requests: int, period_seconds: int) -> None:
    """Validate rate limiting parameters."""
    validate_positive_integer(requests, "requests", min_value=1, max_value=10000)
    validate_positive_integer(period_seconds, "period_seconds", min_value=1, max_value=86400)


def validate_pagination_params(page: int, limit: int, max_limit: int = 100) -> None:
    """Validate pagination parameters."""
    validate_positive_integer(page, "page", min_value=1)
    validate_positive_integer(limit, "limit", min_value=1, max_value=max_limit)


def validate_search_query(query: str, min_length: int = 1, max_length: int = 1000) -> None:
    """Validate search query."""
    validate_string_length(query.strip(), "search query", min_length, max_length)

    # Check for SQL injection patterns
    dangerous_patterns = [
        r"\b(union|select|insert|update|delete|drop|create|alter)\b",
        r'[\'";]',
        r"--",
        r"/\*",
    ]

    query_lower = query.lower()
    for pattern in dangerous_patterns:
        if re.search(pattern, query_lower):
            raise ValidationError("Search query contains potentially dangerous characters")


def validate_timeout_seconds(
    timeout: int | float, min_timeout: float = 0.1, max_timeout: float = 300.0
) -> None:
    """Validate timeout value in seconds."""
    if not isinstance(timeout, (int, float)):
        raise ValidationError("Timeout must be a number")

    if timeout < min_timeout:
        raise ValidationError(f"Timeout must be at least {min_timeout} seconds")

    if timeout > max_timeout:
        raise ValidationError(f"Timeout must be at most {max_timeout} seconds")


def validate_aspect_ratio_string(aspect_ratio: str, *, allow_extreme: bool = False) -> None:
    """
    Validate aspect ratio string format and supported values.

    Validates that the aspect ratio string matches one of the values
    supported by the Gemini API.

    Args:
        aspect_ratio: Aspect ratio string (e.g., "16:9", "4:3")
        allow_extreme: Whether to allow NB2-only extreme aspect ratios

    Raises:
        ValidationError: If aspect ratio is invalid or unsupported

    Supported aspect ratios:
        Standard: 1:1, 2:3, 3:2, 3:4, 4:3, 4:5, 5:4, 9:16, 16:9, 21:9
        Extreme (NB2 only): 4:1, 1:4, 8:1, 1:8
    """
    if not isinstance(aspect_ratio, str):
        raise ValidationError("Aspect ratio must be a string")

    # Supported aspect ratios according to Gemini API documentation
    # https://ai.google.dev/gemini-api/docs/image-generation#optional_configurations
    SUPPORTED_ASPECT_RATIOS = [
        "1:1",
        "2:3",
        "3:2",
        "3:4",
        "4:3",
        "4:5",
        "5:4",
        "9:16",
        "16:9",
        "21:9",
    ]
    if allow_extreme:
        SUPPORTED_ASPECT_RATIOS.extend(["4:1", "1:4", "8:1", "1:8"])

    if aspect_ratio not in SUPPORTED_ASPECT_RATIOS:
        raise ValidationError(
            f"Unsupported aspect_ratio: '{aspect_ratio}'. "
            f"Supported values: {', '.join(SUPPORTED_ASPECT_RATIOS)}"
        )


# System directories that output_path must never write into. The check runs on
# the real path (symlinks resolved), so the macOS real locations are listed
# alongside the logical ones: /etc is /private/etc and /var is /private/var.
_SYSTEM_DIR_PREFIXES = (
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/usr/lib",
    "/usr/libexec",
    "/etc",
    "/var/log",
    "/boot",
    "/dev",
    "/proc",
    "/sys",
    "/System",
    "/private/etc",
    "/private/var/log",
)


def _system_dir_roots() -> set[str]:
    """Return casefolded system directory roots, both as written and resolved."""
    roots: set[str] = set()
    for prefix in _SYSTEM_DIR_PREFIXES:
        roots.add(prefix.casefold())
        roots.add(os.path.realpath(prefix).casefold())
    return roots


def _reject_system_dir(resolved: Path) -> None:
    """Raise if a resolved path is inside a system directory.

    Compares whole path components (``/etcetera`` is not ``/etc``) and ignores
    case, because the default macOS filesystem is case-insensitive.
    """
    path_str = str(resolved).casefold()
    for root in _system_dir_roots():
        if path_str == root or path_str.startswith(root.rstrip("/") + "/"):
            raise ValidationError(f"Cannot write to system directory: {root}")


def _check_output_path(output_path: str) -> tuple[Path, bool]:
    """Resolve and validate a non-empty output_path.

    The real path (``~`` expanded, symlinks and ``..`` resolved) is checked, not
    the string the caller passed.

    Returns:
        ``(resolved_path, is_directory)``.

    Raises:
        ValidationError: The real path is inside a system directory, or it is
            neither a directory (existing, or written with a trailing path
            separator) nor a path with an image extension.
    """
    try:
        expanded = os.path.expanduser(output_path)
        resolved = Path(expanded).resolve()
    except (RuntimeError, ValueError, OSError) as exc:
        # Symlink loops raise RuntimeError (OSError on newer Pythons); an
        # embedded NUL byte raises ValueError.
        raise ValidationError(f"output_path cannot be resolved: {output_path!r} ({exc})") from exc
    _reject_system_dir(resolved)

    ends_with_separator = expanded.endswith("/") or expanded.endswith(os.sep)
    if ends_with_separator or resolved.is_dir():
        if resolved.exists() and not resolved.is_dir():
            raise ValidationError(
                f"output_path names a directory but is an existing file: {output_path}"
            )
        return resolved, True

    if resolved.suffix.lower() in IMAGE_EXTENSIONS:
        return resolved, False

    allowed = ", ".join(sorted(IMAGE_EXTENSIONS))
    raise ValidationError(
        f"output_path must end with an image extension ({allowed}) or with a path "
        f"separator to mean a directory: {output_path}"
    )


def resolve_output_path(
    output_path: str | None,
    default_dir: str,
    default_filename: str,
    image_index: int = 1,
) -> str:
    """
    Resolve the final output path for a generated image.

    Handles three modes:
    1. None: Use default directory with generated filename
    2. File path (with image extension): Use exact path, appending index for n > 1
    3. Directory path (existing, or ending with a path separator): Use directory
       with generated filename

    Any other path is rejected, as is a path whose real location is inside a
    system directory. See ``validate_output_path``.

    Args:
        output_path: User-provided path (file, directory, or None)
        default_dir: Default output directory from config
        default_filename: Auto-generated filename (e.g., gen_20240102_1_1_abc123.png)
        image_index: 1-based index for multiple images (used for file path mode)

    Returns:
        Absolute path where the image should be saved

    Raises:
        ValidationError: If output_path is not an acceptable output location.

    Examples:
        >>> resolve_output_path(None, "/default/dir", "gen.png")
        '/default/dir/gen.png'

        >>> resolve_output_path("/custom/image.png", "/default", "gen.png", 1)
        '/custom/image.png'

        >>> resolve_output_path("/custom/image.png", "/default", "gen.png", 2)
        '/custom/image_2.png'

        >>> resolve_output_path("/output/dir/", "/default", "gen.png")
        '/output/dir/gen.png'
    """
    # Mode 1: None - use default directory with generated filename
    if output_path is None:
        default_path = Path(default_dir).resolve()
        default_path.mkdir(parents=True, exist_ok=True)
        return str(default_path / default_filename)

    if not output_path.strip():
        raise ValidationError("output_path cannot be an empty string")

    resolved, is_directory = _check_output_path(output_path)

    if is_directory:
        # Mode 3: Directory path - use generated filename
        resolved.mkdir(parents=True, exist_ok=True)
        return str(resolved / default_filename)

    # Mode 2: Exact file path
    resolved.parent.mkdir(parents=True, exist_ok=True)

    # For multiple images, append index to filename
    if image_index > 1:
        return _check_indexed_path(
            resolved.parent / f"{resolved.stem}_{image_index}{resolved.suffix}"
        )

    return str(resolved)


def _check_indexed_path(indexed: Path) -> str:
    """Validate a filename derived from output_path for the 2nd..nth image.

    The caller named only the base file, so the derived name gets the same real
    path checks and must also not be a symbolic link (a planted ``out_2.png``
    link would otherwise redirect the write) or an existing directory.
    """
    if indexed.is_symlink():
        raise ValidationError(f"Derived output path is a symbolic link: {indexed}")
    checked, is_directory = _check_output_path(str(indexed))
    if is_directory:
        raise ValidationError(f"Derived output path is an existing directory: {indexed}")
    return str(checked)


def validate_output_path(output_path: str | None) -> None:
    """
    Validate a user-provided output path.

    The path must end with an image extension (``.png .jpg .jpeg .webp .gif``)
    or name a directory: either an existing one or a path ending with a path
    separator. The check runs on the real path, after expanding ``~`` and
    resolving symlinks and ``..``, and rejects locations inside system
    directories (including their macOS real paths such as ``/private/etc``).

    Args:
        output_path: User-provided output path

    Raises:
        ValidationError: If the path is invalid
    """
    if output_path is None:
        return

    if not output_path.strip():
        raise ValidationError("output_path cannot be an empty string")

    _check_output_path(output_path)
