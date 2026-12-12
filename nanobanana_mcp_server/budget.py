"""Spend guard (design 6.4): estimates, hard caps, the ``spend_ledger`` and rate limits.

* **Estimate**: price per image from the model registry (design 7.2) plus the input images
  and an allowance for search queries, times the number of images. Every amount here is an
  *estimate*, never Google's bill.
* **Hard caps**: daily and monthly limits, per caller (``owner``) and global.
  The check and the booking run in one SQLite ``BEGIN IMMEDIATE`` transaction:
  the estimate is reserved before Gemini is called and settled afterwards. No tool
  argument, ``approved_cost_usd`` included, can lift a cap.
* **Failed requests** (decision D036, every tool alike; ``charge.Charge``): one that never
  went out, that Gemini refused (4xx) or that it answered without a usable image is
  refunded. One that went out and then timed out, was cancelled, lost its connection or got
  a 5xx keeps its estimate: whether Google bills it is unknown here.
* **Windows**: a day runs from 00:00 to 24:00 and a month from the 1st at 00:00,
  in ``NANOBANANA_BUDGET_TZ`` (an IANA name such as ``Asia/Shanghai`` or
  ``UTC``); unset, the server machine's local time zone. Ledger rows store UTC.
* **Rate limit**: at most ``NANOBANANA_RATE_LIMIT_PER_MINUTE`` generation calls
  (``GENERATION_TOOLS``) per caller in any 60 seconds, enforced by
  ``GenerationRateLimit``, a FastMCP middleware keeping its own sliding window
  per caller (a ``deque`` of call times on an injectable clock, in process
  memory). It answers with the design 3.8 tool error ``rate_limited``.

Defaults (design 12, question 5)::

                       local          remote
    confirm above      $0.50          $0.50
    daily              $10            $5 per caller, $10 global
    monthly            off            $50 global

Environment: ``NANOBANANA_CONFIRM_ABOVE_USD``, ``NANOBANANA_DAILY_BUDGET_USD``
(per caller), ``NANOBANANA_MONTHLY_BUDGET_USD`` (local: the only caller;
remote: global), ``NANOBANANA_GLOBAL_DAILY_BUDGET_USD`` (remote only),
``NANOBANANA_RATE_LIMIT_PER_MINUTE``, ``NANOBANANA_BUDGET_TZ``. ``0`` turns a
limit off; anything that is not a number >= 0 stops the server at startup.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastmcp.server.middleware.middleware import Middleware

from .core.exceptions import ConfigurationError, ToolCallError
from .store import LOCAL_OWNER, format_ts

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastmcp.server.middleware.middleware import CallNext, MiddlewareContext
    from mcp.types import CallToolRequestParams

    from .models import TierSpec
    from .services.gemini_client import TokenUsage
    from .store import StateStore

logger = logging.getLogger(__name__)

EPSILON: Final = 1e-9
FIRST_WARNING_FRACTION: Final = 0.8  # design 5.3: the first crossing of 80 % of a daily cap
GENERATION_TOOLS: Final = frozenset(
    {"generate_image", "edit_image", "layer_image", "upscale_image"})
# Input tokens per image on Nano Banana 3, whatever its size (a 256x256 one too: T-P11-020).
INPUT_IMAGE_TOKENS: Final = 1120
# Google Search and Image Search, per query the model makes ($14 per 1,000; pricing page read
# 2026-12-12). The free monthly queries are ignored: the server cannot see how many are left.
SEARCH_QUERY_USD: Final = 0.014
# The estimate assumes this many queries per request and per kind of search; the probe saw 2.
# What is booked follows the queries the response reports.
SEARCH_ESTIMATE_QUERIES: Final = 3
# A layering call is estimated at this much; what it costs is known from its token counts.
# The probe saw 3 or 4 raster layers and up to 6,000 text and thinking tokens; Google says
# "typically" 1 + 3 to 6 layers, and promises no number.
LAYER_ESTIMATE_IMAGES: Final = 8
LAYER_ESTIMATE_TEXT_TOKENS: Final = 16_000
RATE_WINDOW_SECONDS: Final = 60
PERIODS: Final = ("day", "month")
SCOPES: Final = ("owner", "global")


# --- estimates -------------------------------------------------------------------------------


def unit_price(spec: TierSpec, resolution: str | None) -> float | None:
    """USD per output image at ``resolution`` (None means the model's default, 1K)."""
    return spec.price_usd.get(resolution or "1k")


def estimate_cost(spec: TierSpec, resolution: str | None, images: int) -> float | None:
    price = unit_price(spec, resolution)
    return None if price is None else round(price * images, 4)


def input_price(spec: TierSpec, input_images: int) -> float:
    """USD for the images one request carries; 0 on a tier without token prices."""
    if spec.token_price_usd is None:
        return 0.0
    return input_images * INPUT_IMAGE_TOKENS * spec.token_price_usd["input"] / 1e6


def search_allowance(kinds: int) -> float:
    """USD one request is estimated to spend on ``kinds`` (0-2) kinds of search."""
    return kinds * SEARCH_ESTIMATE_QUERIES * SEARCH_QUERY_USD


def request_price(spec: TierSpec, resolution: str | None, *, input_images: int = 0,
                  search_kinds: int = 0) -> float | None:
    """Estimate for one request (one output image) with what it carries and may look up."""
    price = unit_price(spec, resolution)
    if price is None:
        return None
    return round(price + input_price(spec, input_images) + search_allowance(search_kinds), 6)


def layer_price(spec: TierSpec, resolution: str, *, input_images: int,
                prompt: str) -> float | None:
    """Estimate for one layering call: 8 images, 16k text and thinking tokens, the input.

    A character of ``prompt`` counts as one token, the dear end for any language."""
    price = unit_price(spec, resolution)
    if price is None:
        return None
    total = price * LAYER_ESTIMATE_IMAGES
    if spec.token_price_usd is not None:
        total += (LAYER_ESTIMATE_TEXT_TOKENS * spec.token_price_usd["text"]
                  + len(prompt) * spec.token_price_usd["input"]) / 1e6
        total += input_price(spec, input_images)
    return round(total, 6)


def usage_cost(spec: TierSpec, usage: TokenUsage | None) -> float | None:
    """USD for the tokens Gemini reported; None without counts or without token prices."""
    prices = spec.token_price_usd
    if usage is None or prices is None:
        return None
    return round((usage.input * prices["input"] + usage.text * prices["text"]
                  + usage.image * prices["image"]) / 1e6, 6)


def _usd(value: float) -> str:
    return f"${value:.2f}"


# --- policy ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SpendLimit:
    """A hard cap: ``usd`` per ``period`` (day | month) for each caller or for all callers."""

    scope: str
    period: str
    usd: float

    def __post_init__(self) -> None:
        if self.scope not in SCOPES or self.period not in PERIODS or not self.usd > 0:
            raise ValueError(f"invalid spend limit {self!r}")

    @property
    def label(self) -> str:
        who = "per caller" if self.scope == "owner" else "for all callers"
        return f"{'daily' if self.period == 'day' else 'monthly'} limit {_usd(self.usd)} {who}"


@dataclass(frozen=True)
class BudgetPolicy:
    """The deployment's spend guard. ``tz`` None means the machine's local time zone."""

    confirm_above_usd: float | None = 0.5
    limits: tuple[SpendLimit, ...] = ()
    tz: tzinfo | None = None
    rate_per_minute: int = 10

    @classmethod
    def defaults(cls, profile: str) -> BudgetPolicy:
        limits: tuple[SpendLimit, ...]
        if profile == "remote":
            limits = (SpendLimit("owner", "day", 5.0), SpendLimit("global", "day", 10.0),
                      SpendLimit("global", "month", 50.0))
        else:
            limits = (SpendLimit("owner", "day", 10.0),)
        return cls(confirm_above_usd=0.5, limits=limits)

    @classmethod
    def from_env(cls, profile: str, environ: Mapping[str, str] | None = None) -> BudgetPolicy:
        env = os.environ if environ is None else environ
        remote = profile == "remote"
        confirm = _amount(env, "NANOBANANA_CONFIRM_ABOVE_USD", 0.5)
        daily = _amount(env, "NANOBANANA_DAILY_BUDGET_USD", 5.0 if remote else 10.0)
        monthly = _amount(env, "NANOBANANA_MONTHLY_BUDGET_USD", 50.0 if remote else 0.0)
        limits: list[SpendLimit] = []
        if daily:
            limits.append(SpendLimit("owner", "day", daily))
        if remote:
            global_daily = _amount(env, "NANOBANANA_GLOBAL_DAILY_BUDGET_USD", 10.0)
            if global_daily:
                limits.append(SpendLimit("global", "day", global_daily))
        elif (env.get("NANOBANANA_GLOBAL_DAILY_BUDGET_USD") or "").strip():
            logger.warning("NANOBANANA_GLOBAL_DAILY_BUDGET_USD applies to the remote profile only")
        if monthly:
            # Local has one caller, so its monthly cap is that caller's; remote's is global.
            limits.append(SpendLimit("global" if remote else "owner", "month", monthly))
        rate = _amount(env, "NANOBANANA_RATE_LIMIT_PER_MINUTE", 10.0)
        if rate != int(rate):
            raise ConfigurationError("NANOBANANA_RATE_LIMIT_PER_MINUTE must be a whole number")
        return cls(confirm_above_usd=confirm or None, limits=tuple(limits),
                   tz=_timezone(env.get("NANOBANANA_BUDGET_TZ")), rate_per_minute=int(rate))

    def describe(self) -> str:
        parts = [lim.label for lim in self.limits] or ["no spending limits"]
        if self.confirm_above_usd:
            parts.append(f"confirm above {_usd(self.confirm_above_usd)}")
        parts.append(f"{self.rate_per_minute} calls/min" if self.rate_per_minute
                     else "no rate limit")
        tz = getattr(self.tz, "key", None) or (str(self.tz) if self.tz else "local time")
        return f"{', '.join(parts)} (days and months in {tz})"


def _amount(env: Mapping[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be a number >= 0 (0 = off), got {raw!r}") from None
    if not value >= 0 or value == float("inf"):
        raise ConfigurationError(f"{name} must be a number >= 0 (0 = off), got {raw!r}")
    return value


def _timezone(raw: str | None) -> tzinfo | None:
    name = (raw or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigurationError(
            f"NANOBANANA_BUDGET_TZ must be an IANA time zone name, got {raw!r}") from None


def period_start(period: str, now: datetime, tz: tzinfo | None) -> datetime:
    """Start (UTC) of the day or month containing ``now``, counted in ``tz`` (None: local)."""
    if tz is None:
        local = now.astimezone()
        # A naive datetime is local wall time; astimezone() resolves its DST offset.
        naive = datetime(local.year, local.month, 1 if period == "month" else local.day)  # noqa: DTZ001
        return naive.astimezone().astimezone(UTC)
    local = now.astimezone(tz)
    start = datetime(local.year, local.month, 1 if period == "month" else local.day, tzinfo=tz)
    return start.astimezone(UTC)


# --- ledger ------------------------------------------------------------------------------------


@dataclass
class LimitStatus:
    limit: SpendLimit
    spent_usd: float

    @property
    def remaining_usd(self) -> float:
        return max(0.0, round(self.limit.usd - self.spent_usd, 6))


@dataclass
class SpendCheck:
    """A read-only look at the caps before asking for a confirmation."""

    estimated_usd: float
    statuses: list[LimitStatus] = field(default_factory=list)

    @property
    def exceeded(self) -> LimitStatus | None:
        for status in self.statuses:
            if status.spent_usd + self.estimated_usd > status.limit.usd + EPSILON:
                return status
        return None

    def first_crossing(self) -> LimitStatus | None:
        """A daily cap whose 80 % this call would cross for the first time today (design 5.3)."""
        for status in self.statuses:
            if status.limit.period != "day":
                continue
            mark = status.limit.usd * FIRST_WARNING_FRACTION
            if status.spent_usd < mark - EPSILON and \
                    status.spent_usd + self.estimated_usd >= mark - EPSILON:
                return status
        return None

    def today(self) -> LimitStatus | None:
        """The tightest daily cap, for messages and ``budget_remaining_usd``."""
        days = [s for s in self.statuses if s.limit.period == "day"]
        return min(days, key=lambda s: s.remaining_usd) if days else None


def budget_exceeded(status: LimitStatus, estimated_usd: float) -> ToolCallError:
    limit = status.limit
    return ToolCallError(
        "budget_exceeded",
        f"This call is estimated at {_usd(estimated_usd)}; with {_usd(status.spent_usd)} "
        f"already spent it would pass the {limit.label}. Nothing was sent to Gemini. "
        "The limit resets at the start of the next "
        f"{'day' if limit.period == 'day' else 'month'}; it cannot be lifted by a tool argument.",
        details={"estimated_cost_usd": estimated_usd, "spent_usd": round(status.spent_usd, 6),
                 "limit_usd": limit.usd, "period": limit.period, "scope": limit.scope},
    )


@dataclass
class Reservation:
    """A booked estimate; ``settle`` or ``refund`` it once the call is over."""

    entry_id: int
    owner: str
    images: int
    unit_usd: float
    estimated_usd: float
    settled: bool = False


class SpendLedger:
    """Caps and bookings over ``spend_ledger`` (design 4.3), owned by one ``StateStore``."""

    def __init__(self, state: StateStore, policy: BudgetPolicy,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.state = state
        self.policy = policy
        self.clock = clock or (lambda: datetime.now(UTC))

    def _windows(self, owner: str, now: datetime) -> list[tuple[SpendLimit, str | None, str]]:
        return [
            (lim, owner if lim.scope == "owner" else None,
             format_ts(period_start(lim.period, now, self.policy.tz)))
            for lim in self.policy.limits
        ]

    def check(self, owner: str, estimated_usd: float) -> SpendCheck:
        now = self.clock()
        statuses = [LimitStatus(lim, self.state.spend_total(since, who))
                    for lim, who, since in self._windows(owner, now)]
        return SpendCheck(estimated_usd, statuses)

    def reserve(self, *, owner: str, tool: str, model_id: str, images: int,
                unit_usd: float) -> Reservation:
        """Check every cap and book the estimate atomically; ``budget_exceeded`` otherwise."""
        now = self.clock()
        estimated = round(unit_usd * images, 6)
        windows = self._windows(owner, now)
        entry_id, failed = self.state.reserve_spend(
            ts=format_ts(now), owner=owner, model_id=model_id, images=images,
            est_usd=estimated, tool=tool,
            checks=[(who, since, lim.usd) for lim, who, since in windows],
        )
        if entry_id is None:
            assert failed is not None
            index, spent = failed
            raise budget_exceeded(LimitStatus(windows[index][0], spent), estimated)
        return Reservation(entry_id, owner, images, unit_usd, estimated)

    def settle(self, reservation: Reservation, *, images: int, model_id: str | None,
               actual_usd: float | None = None) -> float:
        """Keep the estimate for ``images`` (at most the reserved count); refund the rest.

        ``actual_usd``, when known, replaces the estimate."""
        charged = max(0, min(images, reservation.images))
        if charged == 0:
            self.refund(reservation)
            return 0.0
        amount = round(reservation.unit_usd * charged if actual_usd is None else actual_usd, 6)
        self.state.update_spend(reservation.entry_id, images=charged, est_usd=amount,
                                model_id=model_id)
        reservation.settled = True
        return amount

    def refund(self, reservation: Reservation) -> None:
        self.state.delete_spend(reservation.entry_id)
        reservation.settled = True

    def remaining_today(self, owner: str) -> float | None:
        """What the tightest daily cap still allows today; None without a daily cap."""
        today = self.check(owner, 0.0).today()
        return None if today is None else today.remaining_usd


# --- callers -------------------------------------------------------------------------------------


def caller_owner(ctx: Any = None) -> str:  # noqa: ARG001 (middleware passes the context)
    """The caller's ``owner`` (design 6.2): the access token's owner claim or client ID.

    Without an authenticated token (STDIO, or HTTP before the remote token
    verifier exists) every call belongs to the single local owner.
    """
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
    except Exception:
        token = None
    if token is not None:
        claims = getattr(token, "claims", None) or {}
        owner = claims.get("owner") or getattr(token, "client_id", None)
        if owner:
            return str(owner)
    return LOCAL_OWNER


# --- rate limit ----------------------------------------------------------------------------------


class GenerationRateLimit(Middleware):
    """Per-caller sliding window on generation calls (design 6.4), FastMCP middleware.

    Every ``tools/call`` of a tool in ``GENERATION_TOOLS`` counts, including
    the retry round of a spend confirmation. Over the limit, the call returns
    the tool error ``rate_limited`` (retryable) without running the tool.
    ``per_minute`` is read from the running services, so a server without a
    spend guard (``AppServices.budget`` None) is not limited.
    """

    def __init__(self, per_minute: Callable[[Any], int],
                 owner_of: Callable[[Any], str] = caller_owner,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._per_minute = per_minute
        self._owner_of = owner_of
        self._clock = clock
        self._windows: dict[tuple[str, int], deque[float]] = {}

    def _allowed(self, key: tuple[str, int], limit: int) -> bool:
        """Count this call in the caller's last-60-seconds window, if there is room.

        Synchronous (no await between the read and the append), so concurrent
        calls on the event loop cannot both take the last slot.
        """
        now = self._clock()
        window = self._windows.setdefault(key, deque())
        cutoff = now - RATE_WINDOW_SECONDS
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        return True

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, Any],
    ) -> Any:
        if context.message.name not in GENERATION_TOOLS:
            return await call_next(context)
        ctx = context.fastmcp_context
        limit = self._per_minute(ctx)
        if limit <= 0:
            return await call_next(context)
        owner = self._owner_of(ctx)
        if not self._allowed((owner, limit), limit):
            from .tools.image_common import error_result

            logger.info("Rate limit: %s over %d generation calls/min", owner, limit)
            return error_result(
                "rate_limited",
                f"More than {limit} image generation calls in the last minute. Wait a "
                "moment and retry.",
                retryable=True,
                details={"limit_per_minute": limit},
            )
        return await call_next(context)


__all__ = [
    "BudgetPolicy",
    "GenerationRateLimit",
    "Reservation",
    "SpendCheck",
    "SpendLedger",
    "SpendLimit",
    "caller_owner",
    "estimate_cost",
    "input_price",
    "layer_price",
    "period_start",
    "request_price",
    "search_allowance",
    "unit_price",
    "usage_cost",
]
