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


class ToolCallError(NanoBananaError):
    """A tool execution error the caller can act on (design 3.8): ``isError: true``."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})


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
    # USD the spend ledger keeps for the failed call: Google may charge for it.
    booked_usd: float | None = None

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def details(self) -> dict[str, object]:
        """What is known about the failure, for the tool error's ``details``."""
        known = {"status": self.status, "reason": getattr(self, "reason", None),
                 "finish_reason": getattr(self, "finish_reason", None),
                 "booked_usd": self.booked_usd}
        return {key: value for key, value in known.items() if value is not None}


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


class UpstreamConnectionError(GeminiCallError):
    """The connection failed after the request may have gone out: no answer to read."""

    code = "upstream_error"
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


class ModelNotFoundError(GeminiCallError):
    """Gemini answered "model not found" (404) for one model ID: try the next candidate."""

    code = "model_unavailable"

    def __init__(self, message: str, *, model_id: str | None = None) -> None:
        super().__init__(message, status=404)
        self.model_id = model_id


class ModelUnavailableError(GeminiCallError):
    """No candidate of the tier could be used (design 3.8 ``model_unavailable``)."""

    code = "model_unavailable"

    def __init__(
        self,
        tier: str,
        tried: list[str],
        *,
        skipped: list[str] | None = None,
        pinned_by: str | None = None,
    ) -> None:
        self.tier = tier
        self.tried = list(tried)
        self.skipped = list(skipped or [])
        self.pinned_by = pinned_by
        if pinned_by:
            message = (
                f"Model {', '.join(self.tried)} for tier {tier!r} was not found. "
                f"It is set by {pinned_by}; check that environment variable."
            )
        else:
            parts = []
            if self.tried:
                parts.append(f"tried: {', '.join(self.tried)}")
            if self.skipped:
                parts.append(
                    f"marked unavailable within the last hour: {', '.join(self.skipped)}"
                )
            message = f"No model of tier {tier!r} is available ({'; '.join(parts)})."
        super().__init__(message, status=404)

    @property
    def details(self) -> dict[str, object]:
        return {"tier": self.tier, "tried": self.tried, "skipped": self.skipped,
                "pinned_by": self.pinned_by}
