"""Spend confirmation for both protocol eras (design 5.3, 5.4, 8.3) and the spend gate.

``confirm_spend`` asks the user once, the way the connection allows:

============================================  =========================================
Connection                                    Behaviour
============================================  =========================================
2026-07-28, client declares elicitation       MRTR: return ``InputRequiredResult``; the
(or a background task)                        retry carries the answer and the sealed
                                              ``requestState`` with the quoted amount
<=2025-11-25 over STDIO, in memory or         ``ctx.elicit()`` (server-initiated request)
session HTTP, client declares elicitation
no elicitation; or <=2025-11-25 over          tool error ``confirmation_required`` with
stateless HTTP (no back channel)              the estimate; retry with
                                              ``approved_cost_usd`` >= the estimate
============================================  =========================================

``open_spend_gate`` is what the tools that make images run before
Gemini: estimate, hard caps (no confirmation is offered above a cap), the
confirmation when needed, then the reservation. ``approved_cost_usd`` is the
caller's statement of what the user agreed to; the model can fill it in by
itself, so it only replaces the confirmation dialog, never a cap.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import math
from typing import TYPE_CHECKING, Any, Final

from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field

from .budget import (
    EPSILON,
    SEARCH_QUERY_USD,
    Reservation,
    SpendLedger,
    budget_exceeded,
    caller_owner,
    request_price,
    search_allowance,
)
from .charge import Charge
from .core.exceptions import GeminiCallError, ToolCallError

if TYPE_CHECKING:
    from .budget import LimitStatus, SpendCheck
    from .engine import EngineResult
    from .models import TierSpec
    from .services import AppServices

logger = logging.getLogger(__name__)

CONFIRM_KEY: Final = "confirm_spend"
STATE_VERSION: Final = 1


class ConfirmSpend(BaseModel):
    """The one-field form shown to the user."""

    confirm: bool = Field(default=False, title="Proceed",
                          description="Check to spend the estimated amount.")


CONFIRM_SCHEMA: Final = ConfirmSpend.model_json_schema()


# --- what the connection can do ----------------------------------------------------------------


def is_modern(ctx: Any) -> bool:
    """A 2026-07-28 request, or a background task (both answer through MRTR)."""
    if getattr(ctx, "is_background_task", False):
        return True
    try:
        rc = ctx.request_context
    except (AttributeError, RuntimeError):
        return False
    return rc is not None and getattr(rc, "protocol_version", None) in MODERN_PROTOCOL_VERSIONS


def _session(ctx: Any) -> Any:
    try:
        return ctx.session
    except (AttributeError, RuntimeError):
        return None


def client_can_elicit(ctx: Any) -> bool:
    """The client declared form elicitation on this request (or in its handshake)."""
    caps = getattr(_session(ctx), "client_capabilities", None)
    elicitation = getattr(caps, "elicitation", None)
    if elicitation is None:
        return False
    # Before 2025-11-25 the capability was an empty object, meaning form mode.
    return elicitation.form is not None or elicitation.url is None


def can_push_request(ctx: Any) -> bool:
    """A server-initiated request can reach the client (false on stateless HTTP)."""
    return bool(getattr(_session(ctx), "can_send_request", False))


# --- the confirmation -------------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    tool: str
    estimated_usd: float
    message: str
    reason: str
    spent_today_usd: float | None = None
    daily_limit_usd: float | None = None

    def details(self) -> dict[str, Any]:
        details: dict[str, Any] = {"estimated_cost_usd": self.estimated_usd,
                                   "reason": self.reason}
        if self.daily_limit_usd is not None:
            details["spent_today_usd"] = self.spent_today_usd
            details["daily_limit_usd"] = self.daily_limit_usd
        return details


def confirmation_required(quote: Quote) -> ToolCallError:
    return ToolCallError(
        "confirmation_required",
        f"{quote.message} This client cannot show a confirmation: ask the user, then retry "
        f"the same call with approved_cost_usd >= {quote.estimated_usd:g}.",
        retryable=True,
        details=quote.details(),
    )


def spend_declined(quote: Quote) -> ToolCallError:
    return ToolCallError(
        "spend_declined",
        "The user declined the estimated spend; nothing was sent to Gemini.",
        details={"estimated_cost_usd": quote.estimated_usd},
    )


def _accepted(answer: Any) -> bool:
    if getattr(answer, "action", None) != "accept":
        return False
    content = getattr(answer, "content", None) or {}
    return bool(content.get("confirm")) if isinstance(content, dict) else False


def _state(raw: str | None) -> dict[str, Any] | None:
    try:
        state = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("v") == STATE_VERSION else None


async def confirm_spend(ctx: Any, quote: Quote) -> InputRequiredResult | None:
    """None once the user accepted; an ``InputRequiredResult`` to return to ask (MRTR).

    Raises ``confirmation_required`` when the client cannot be asked,
    ``spend_declined`` when the user said no, and ``invalid_argument`` when a
    MRTR retry no longer matches the amount the user confirmed.
    """
    if is_modern(ctx):
        answers = getattr(ctx, "input_responses", None) or {}
        answer = answers.get(CONFIRM_KEY)
        state = _state(getattr(ctx, "request_state", None))
        if answer is None or state is None:
            if not getattr(ctx, "is_background_task", False) and not client_can_elicit(ctx):
                raise confirmation_required(quote)
            # requestState is sealed by the framework (AES-GCM), so the quote it
            # carries is the one the user saw (design 2 #5).
            return InputRequiredResult(
                input_requests={CONFIRM_KEY: ElicitRequest(params=ElicitRequestFormParams(
                    message=quote.message, requested_schema=CONFIRM_SCHEMA))},
                request_state=json.dumps({"v": STATE_VERSION, "tool": quote.tool,
                                          "quoted_usd": quote.estimated_usd}),
            )
        if not _accepted(answer):
            raise spend_declined(quote)
        quoted = state.get("quoted_usd")
        if state.get("tool") != quote.tool or not isinstance(quoted, int | float) or \
                abs(float(quoted) - quote.estimated_usd) > EPSILON:
            raise ToolCallError(
                "invalid_argument",
                "The confirmed amount no longer matches this call (its parameters changed); "
                "nothing was sent to Gemini. Call again without the previous answer to get a "
                "new confirmation.",
                details={"quoted_usd": quoted, "estimated_cost_usd": quote.estimated_usd},
            )
        return None

    if not client_can_elicit(ctx) or not can_push_request(ctx):
        raise confirmation_required(quote)
    try:
        result = await ctx.elicit(quote.message, response_type=ConfirmSpend)
    except Exception as e:  # the client failed to answer: ask the caller instead
        logger.info(f"Spend confirmation by elicitation failed: {type(e).__name__}")
        raise confirmation_required(quote) from None
    data = getattr(result, "data", None)
    if getattr(result, "action", None) != "accept" or not getattr(data, "confirm", False):
        raise spend_declined(quote)
    return None


# --- the spend gate ---------------------------------------------------------------------------


@dataclass
class SpendGate:
    """The spend guard's state for one call: what was reserved, and whether it was confirmed."""

    unit_usd: float | None
    n: int
    confirmed: bool = False
    owner: str | None = None
    ledger: SpendLedger | None = None
    reservation: Reservation | None = None
    charged_usd: float | None = None
    # The part of ``unit_usd`` that is the allowance for search queries.
    search_usd: float = 0.0
    # One per request, filled in while the call runs: what Google may charge for.
    charges: list[Charge] = field(init=False)

    def __post_init__(self) -> None:
        self.charges = [Charge() for _ in range(self.n)]

    async def settle(self, result: EngineResult, *, actual_usd: float | None = None) -> None:
        """Keep the estimate for the images that came back, and for the failed requests that
        Google may charge for (``Charge``); refund the rest.

        ``actual_usd`` is what the call cost by Gemini's token counts, when known. The
        allowance for searches is replaced by the queries the responses report."""
        images = min(self.n, len(result.images))
        uncertain = min(self.n - images, result.uncertain)
        if actual_usd is None and self.unit_usd is not None and self.search_usd:
            actual_usd = round((self.unit_usd - self.search_usd) * images
                               + result.search_queries * SEARCH_QUERY_USD
                               + self.unit_usd * uncertain, 6)
        if actual_usd is not None:
            self.charged_usd = round(actual_usd, 4)
        elif self.unit_usd is not None:
            self.charged_usd = round(self.unit_usd * (images + uncertain), 4)
        if self.ledger is not None and self.reservation is not None:
            await asyncio.to_thread(self.ledger.settle, self.reservation,
                                    images=images + uncertain, model_id=result.model_id,
                                    actual_usd=actual_usd)

    def refund(self, error: BaseException | None = None) -> None:
        """The call failed (or was cancelled): give the reservation back, except the estimate
        of every request Google may charge for (``Charge``). ``error`` is told what stays.

        Synchronous on purpose: it also runs while a cancellation unwinds, where
        awaiting a worker thread could be interrupted. It is one SQLite statement.
        """
        kept = sum(charge.possible for charge in self.charges)
        if self.ledger is not None and self.reservation is not None \
                and not self.reservation.settled:
            try:
                booked = self.ledger.settle(self.reservation, images=kept, model_id=None)
                if booked and isinstance(error, GeminiCallError):
                    error.booked_usd = booked
            except Exception as e:
                logger.error(f"Could not settle the spend reservation of a failed call: {e}")

    async def cost(self) -> dict[str, Any]:
        """The ``cost`` block of the result (design 3.7)."""
        remaining = None
        if self.ledger is not None and self.owner is not None:
            remaining = await asyncio.to_thread(self.ledger.remaining_today, self.owner)
        return {"estimated_usd": self.charged_usd, "confirmed": self.confirmed,
                "budget_remaining_usd": remaining}


def _quote(tool: str, spec: TierSpec, resolution: str | None, n: int, estimated: float,
           reason: str, check: SpendCheck | None,
           shown: LimitStatus | None = None, *, size: str | None = None,
           note: str | None = None) -> Quote:
    noun = "image" if n == 1 else "images"
    res = size or (resolution or "1k").upper()
    what = {"generate_image": f"Generate {n} {res} {noun}",
            "layer_image": f"Make a layered picture at {res}",
            "upscale_image": f"Upscale {n} {noun} to {res}"}.get(tool, f"Edit into {n} {res} {noun}")
    message = f"{what} with {spec.display_name}: estimated cost about ${estimated:.2f}."
    if note:
        message += f" {note}"
    # ``shown``: the daily cap whose 80 % mark this call crosses, when that is the
    # reason to ask; otherwise the tightest daily cap.
    today = shown if shown is not None else (check.today() if check is not None else None)
    if today is not None:
        message += (f" Spent today: ${today.spent_usd:.2f} of the ${today.limit.usd:.2f} "
                    "daily limit.")
    message += " Proceed?"
    return Quote(tool=tool, estimated_usd=estimated, message=message, reason=reason,
                 spent_today_usd=None if today is None else round(today.spent_usd, 6),
                 daily_limit_usd=None if today is None else today.limit.usd)


async def open_spend_gate(
    ctx: Any,
    services: AppServices,
    *,
    tool: str,
    spec: TierSpec,
    resolution: str | None,
    n: int,
    approved_cost_usd: float | None,
    size: str | None = None,
    note: str | None = None,
    unit_usd: float | None = None,
    input_images: int = 0,
    search_kinds: int = 0,
) -> SpendGate | InputRequiredResult:
    """Check caps, confirm if needed, reserve. Nothing here calls Gemini.

    ``resolution`` picks the price. ``size`` is what the user sees instead of it when
    the call sets its own pixel size; ``note`` is added to the confirmation (how sure
    the estimate is). Each of the ``n`` requests carries ``input_images`` and may use
    ``search_kinds`` kinds of search. ``unit_usd`` replaces the estimate per request.

    Returns the gate (pass its ``charges`` to the engine, then settle or refund it) or the MRTR
    ``InputRequiredResult`` to hand back. Raises ``budget_exceeded``,
    ``confirmation_required``, ``spend_declined`` or ``invalid_argument``.
    """
    if approved_cost_usd is not None and (
            isinstance(approved_cost_usd, bool) or not isinstance(approved_cost_usd, int | float)
            or not math.isfinite(approved_cost_usd) or approved_cost_usd < 0):
        raise ToolCallError(
            "invalid_argument",
            "approved_cost_usd must be a finite number >= 0 (the amount in USD the user "
            "agreed to); nothing was sent to Gemini.",
            details={"approved_cost_usd": repr(approved_cost_usd)})
    unit = unit_usd if unit_usd is not None else request_price(
        spec, resolution, input_images=input_images, search_kinds=search_kinds)
    gate = SpendGate(unit_usd=unit, n=n, search_usd=search_allowance(search_kinds))
    policy = services.budget
    if policy is None:  # no spend guard (tests building services by hand)
        return gate
    if unit is None:
        raise ToolCallError(
            "invalid_argument",
            f"Tier '{spec.name}' has no price for {resolution or '1k'}, so its spend cannot be "
            "estimated or limited. Add price_usd for it in the model registry.",
            details={"tier": spec.name, "resolution": resolution or "1k"})
    estimated = round(unit * n, 6)
    gate.owner = owner = caller_owner(ctx)

    check: SpendCheck | None = None
    if policy.limits:
        store = services.store
        if store is None:
            raise ToolCallError(
                "budget_exceeded",
                "The spend ledger is unavailable, so the spending limits cannot be checked; "
                "nothing was sent to Gemini.",
                details={"estimated_cost_usd": estimated})
        gate.ledger = SpendLedger(store.state, policy, clock=store.clock)
        check = await asyncio.to_thread(gate.ledger.check, owner, estimated)
        over = check.exceeded
        if over is not None:  # design 5.3: no confirmation above a hard cap
            raise budget_exceeded(over, estimated)

    reason = None
    crossing = check.first_crossing() if check is not None else None
    if approved_cost_usd is not None and approved_cost_usd + EPSILON < estimated:
        reason = "above_approved_cost"
    elif policy.confirm_above_usd is not None and estimated > policy.confirm_above_usd + EPSILON:
        reason = "above_confirm_threshold"
    elif crossing is not None:
        reason = "daily_limit_80_percent"

    # A MRTR retry carrying the user's answer is always settled by that answer,
    # even if the spend no longer needs a confirmation (a concurrent call moved
    # the 80 % mark, midnight reset the day, or the parameters changed): a
    # decline or cancel must never turn into a call to Gemini.
    answered = is_modern(ctx) and CONFIRM_KEY in (getattr(ctx, "input_responses", None) or {})
    if reason is not None or answered:
        approved = approved_cost_usd is not None and approved_cost_usd + EPSILON >= estimated
        if answered or not approved:
            quote = _quote(tool, spec, resolution, n, estimated,
                           reason or "confirmation_response", check,
                           shown=crossing if reason == "daily_limit_80_percent" else None,
                           size=size, note=note)
            asked = await confirm_spend(ctx, quote)
            if asked is not None:
                return asked
        gate.confirmed = True

    if gate.ledger is not None:
        gate.reservation = await asyncio.to_thread(
            gate.ledger.reserve, owner=owner, tool=tool, model_id=spec.candidates[0],
            images=n, unit_usd=unit)
    return gate


__all__ = [
    "CONFIRM_KEY",
    "ConfirmSpend",
    "Quote",
    "SpendGate",
    "client_can_elicit",
    "confirm_spend",
    "is_modern",
    "open_spend_gate",
]
