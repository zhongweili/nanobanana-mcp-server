"""Custom exceptions for the Nano Banana MCP Server."""


class NanoBananaError(Exception):
    """Base exception class for all Nano Banana errors."""

    pass


class ConfigurationError(NanoBananaError):
    """Raised when there's a configuration issue."""

    pass


class ValidationError(NanoBananaError):
    """Raised when input validation fails."""

    pass


class GeminiAPIError(NanoBananaError):
    """Raised when Gemini API calls fail."""

    pass


class ImageProcessingError(NanoBananaError):
    """Raised when image processing fails."""

    pass


class FileOperationError(NanoBananaError):
    """Raised when file operations fail."""

    pass


class AuthenticationError(NanoBananaError):
    """Base exception for authentication errors."""

    pass


class ADCConfigurationError(AuthenticationError):
    """Raised when ADC/Vertex AI configuration is invalid."""

    pass


# --- Gemini call outcomes (design 3.8 error codes) ---------------------------------


class GeminiCallError(GeminiAPIError):
    """A Gemini call that failed. ``code`` follows the design 3.8 error codes."""

    code = "upstream_error"
    retryable = False

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RateLimitedError(GeminiCallError):
    """Gemini answered 429; retried with backoff before this is raised."""

    code = "rate_limited"
    retryable = True


class UpstreamServerError(GeminiCallError):
    """Gemini answered 5xx; retried with backoff before this is raised."""

    code = "upstream_error"
    retryable = True


class UpstreamTimeoutError(GeminiCallError):
    """The call (including retries) exceeded its time limit."""

    code = "upstream_timeout"
    retryable = True


class SafetyBlockedError(GeminiCallError):
    """Gemini refused the prompt or withheld the image for safety reasons."""

    code = "safety_blocked"

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class NoImageReturnedError(GeminiCallError):
    """Gemini finished without an image (abnormal ``finish_reason`` or text only)."""

    code = "upstream_error"

    def __init__(self, message: str, *, finish_reason: str | None = None) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
