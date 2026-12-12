"""Model registry and model availability (design 7.2, 7.3).

The registry is static configuration: tiers, their candidate chains,
capabilities and prices, merged from three layers (highest first):

1. ``NANOBANANA_NB2_MODEL`` / ``NANOBANANA_NB3_MODEL`` / ``NANOBANANA_PRO_MODEL`` /
   ``NANOBANANA_FLASH_MODEL``:
   the tier gets exactly that one ID, and no fallback or status applies to it.
2. The TOML file named by ``NANOBANANA_MODELS_FILE``, merged per tier; it may add tiers.
3. The packaged ``models.toml``.

Availability lives in the ``model_status`` table of the state database (never
in process memory, design 4.1), so every process sharing the storage root
shares it. A generation call that Gemini answers with "model not found" marks
that ID ``unavailable`` for an hour; a successful call marks it ``available``;
any other error leaves the status alone. Probes (``list_models(refresh=true)``)
are only informative: they never block a candidate. Loading the registry makes
no network call.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import re
import tomllib
from typing import TYPE_CHECKING, Any, Final, Protocol

from .core.exceptions import ConfigurationError
from .store import format_ts, parse_ts

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from .store import ImageStore, StateStore

logger = logging.getLogger(__name__)

PACKAGED_MODELS_FILE: Final = Path(__file__).with_name("models.toml")
MODELS_FILE_ENV: Final = "NANOBANANA_MODELS_FILE"
DEFAULT_TIER_ENV: Final = "NANOBANANA_MODEL"
AUTO_TIER: Final = "auto"
TIER_MODEL_ENV: Final = {
    "nb2": "NANOBANANA_NB2_MODEL",
    "nb3": "NANOBANANA_NB3_MODEL",
    "pro": "NANOBANANA_PRO_MODEL",
    "flash": "NANOBANANA_FLASH_MODEL",
}
FAMILIES: Final = ("nb2", "nb3", "pro", "flash")
RESOLUTIONS: Final = ("1k", "2k", "4k", "8k")
TOKEN_KINDS: Final = ("input", "text", "image")
SUPPORT_KEYS: Final = (
    "thinking", "grounding", "extreme_aspect", "background", "custom_size", "image_search",
    "mask",
)
# Input images per request for a tier that does not set ``max_reference_images``.
DEFAULT_MAX_REFERENCE_IMAGES: Final = 3
MAX_REFERENCE_IMAGES: Final = 14  # what Google recommends at most, for any image model
UNAVAILABLE_TTL: Final = timedelta(hours=1)
PROBE_TIMEOUT_SECONDS: Final = 30.0
DISCOVERED_META_KEY: Final = "models.discovered"

_TIER_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_TIER_KEYS: Final = frozenset(
    {
        "display_name", "family", "candidates", "max_resolution", "max_reference_images",
        "supports", "timeout_s", "price_usd", "token_price_usd",
    }
)
_TOP_KEYS: Final = frozenset({"default_tier", "tiers"})
# Gemini image model names: an "image" or "nano-banana" segment
# ("gemini-3-pro-image-preview", "gemini-nano-banana-3"), not "imagen-…".
_IMAGE_MODEL_RE: Final = re.compile(r"(^|-)(image|nano-banana)(-|$)")


class ModelRegistryError(ConfigurationError):
    """The registry files or overrides are invalid; raised at startup."""


# --- registry ---------------------------------------------------------------------


@dataclass(frozen=True)
class TierSpec:
    """One tier after merging. ``pinned_by`` names the env var that fixed its only ID."""

    name: str
    display_name: str
    family: str
    candidates: tuple[str, ...]
    max_resolution: str
    supports: Mapping[str, bool]
    timeout_s: float
    price_usd: Mapping[str, float]
    pinned_by: str | None = None
    # Input images one request may carry; ``edit_image`` counts the edited image too.
    max_reference_images: int = DEFAULT_MAX_REFERENCE_IMAGES
    # USD per million tokens by ``TOKEN_KINDS``; None: costs stay at the estimate.
    token_price_usd: Mapping[str, float] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.name,
            "display_name": self.display_name,
            "family": self.family,
            "max_resolution": self.max_resolution,
            "max_reference_images": self.max_reference_images,
            "supports": dict(self.supports),
            "timeout_s": self.timeout_s,
            "price_usd": dict(self.price_usd),
            "pinned_by": self.pinned_by,
        }


@dataclass(frozen=True)
class ModelRegistry:
    """Merged tiers, in file order (packaged tiers first, then new ones)."""

    default_tier: str
    tiers: Mapping[str, TierSpec]
    sources: tuple[str, ...] = ()

    def tier_names(self) -> list[str]:
        return list(self.tiers)

    def reference_limits(self) -> dict[str, int]:
        """Tier name -> input images per request, for the tool schemas."""
        return {name: spec.max_reference_images for name, spec in self.tiers.items()}

    def resolve_tier(self, requested: str | None) -> str:
        """``auto`` or nothing -> the default tier; a known tier -> itself."""
        name = str(getattr(requested, "value", requested) or AUTO_TIER).strip().lower()
        if name == AUTO_TIER:
            return self.default_tier
        if name not in self.tiers:
            known = ", ".join([*self.tiers, AUTO_TIER])
            raise ValueError(f"Unknown model tier {requested!r}; expected one of: {known}")
        return name

    def get(self, name: str) -> TierSpec:
        return self.tiers[self.resolve_tier(name)]


def _read_toml(path: Path, label: str) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except OSError as e:
        raise ModelRegistryError(f"{label} {path} cannot be read: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ModelRegistryError(f"{label} {path} is not valid TOML: {e}") from e


def _merge_layer(merged: dict[str, Any], layer: Mapping[str, Any], source: str) -> None:
    unknown = set(layer) - _TOP_KEYS
    if unknown:
        raise ModelRegistryError(f"{source}: unknown top-level key(s) {sorted(unknown)}")
    if "default_tier" in layer:
        merged["default_tier"] = layer["default_tier"]
    tiers = layer.get("tiers", {})
    if not isinstance(tiers, dict):
        raise ModelRegistryError(f"{source}: [tiers] must be a table")
    for name, table in tiers.items():
        if not isinstance(table, dict):
            raise ModelRegistryError(f"{source}: [tiers.{name}] must be a table")
        unknown = set(table) - _TIER_KEYS
        if unknown:
            raise ModelRegistryError(f"{source}: [tiers.{name}] has unknown key(s) {sorted(unknown)}")
        target = merged["tiers"].setdefault(name, {})
        for key, value in table.items():
            if key == "supports" and isinstance(value, dict) and isinstance(target.get(key), dict):
                target[key] = {**target[key], **value}
            else:
                target[key] = value


def _is_price_table(table: Any, keys: tuple[str, ...]) -> bool:
    return isinstance(table, dict) and all(
        k in keys
        and isinstance(v, int | float)
        and not isinstance(v, bool)
        and math.isfinite(v)
        and v >= 0
        for k, v in table.items()
    )


def _spec(name: str, raw: Mapping[str, Any], sources: str) -> TierSpec:
    where = f"[tiers.{name}] ({sources})"
    if not _TIER_NAME_RE.match(name) or name == AUTO_TIER:
        raise ModelRegistryError(
            f"{where}: tier names are 1-32 lower-case letters, digits, '-' or '_', and not 'auto'"
        )
    candidates = raw.get("candidates")
    if (
        not isinstance(candidates, list)
        or not candidates
        or not all(isinstance(c, str) and c.strip() for c in candidates)
    ):
        raise ModelRegistryError(f"{where}: candidates must be a non-empty list of model IDs")
    family = raw.get("family", name if name in FAMILIES else "nb2")
    if family not in FAMILIES:
        raise ModelRegistryError(f"{where}: family must be one of {list(FAMILIES)}, got {family!r}")
    max_res = raw.get("max_resolution", "1k")
    if max_res not in RESOLUTIONS:
        raise ModelRegistryError(f"{where}: max_resolution must be one of {list(RESOLUTIONS)}")
    max_refs = raw.get("max_reference_images", DEFAULT_MAX_REFERENCE_IMAGES)
    if isinstance(max_refs, bool) or not isinstance(max_refs, int) \
            or not 1 <= max_refs <= MAX_REFERENCE_IMAGES:
        raise ModelRegistryError(
            f"{where}: max_reference_images must be a whole number from 1 to "
            f"{MAX_REFERENCE_IMAGES}"
        )
    supports = raw.get("supports", {})
    if not isinstance(supports, dict) or not all(
        k in SUPPORT_KEYS and isinstance(v, bool) for k, v in supports.items()
    ):
        raise ModelRegistryError(f"{where}: supports takes booleans for {list(SUPPORT_KEYS)}")
    timeout = raw.get("timeout_s", 60)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ModelRegistryError(f"{where}: timeout_s must be a finite positive number")
    prices = raw.get("price_usd", {})
    if not _is_price_table(prices, RESOLUTIONS):
        raise ModelRegistryError(
            f"{where}: price_usd maps {list(RESOLUTIONS)} to finite prices >= 0"
        )
    token_prices = raw.get("token_price_usd")
    if token_prices is not None and not (
        _is_price_table(token_prices, TOKEN_KINDS) and len(token_prices) == len(TOKEN_KINDS)
    ):
        raise ModelRegistryError(
            f"{where}: token_price_usd needs all of {list(TOKEN_KINDS)}, as finite prices >= 0 "
            "per million tokens"
        )
    display = raw.get("display_name", name)
    if not isinstance(display, str) or not display.strip():
        raise ModelRegistryError(f"{where}: display_name must be a non-empty string")
    return TierSpec(
        name=name,
        display_name=display,
        family=family,
        candidates=tuple(dict.fromkeys(c.strip() for c in candidates)),
        max_resolution=max_res,
        supports={k: bool(supports.get(k, False)) for k in SUPPORT_KEYS},
        timeout_s=float(timeout),
        price_usd={k: float(prices[k]) for k in RESOLUTIONS if k in prices},
        max_reference_images=max_refs,
        token_price_usd=(None if token_prices is None
                         else {k: float(v) for k, v in token_prices.items()}),
    )


def load_registry(
    environ: Mapping[str, str] | None = None, *, packaged: Path | None = None
) -> ModelRegistry:
    """Merge the packaged file, ``NANOBANANA_MODELS_FILE`` and the env overrides.

    Raises ``ModelRegistryError`` with the offending file and key on any
    invalid input, so a bad configuration fails at startup with a clear message.
    """
    env = os.environ if environ is None else environ
    packaged = packaged or PACKAGED_MODELS_FILE
    merged: dict[str, Any] = {"default_tier": None, "tiers": {}}
    sources = [str(packaged)]
    _merge_layer(merged, _read_toml(packaged, "Packaged model registry"), str(packaged))

    external = env.get(MODELS_FILE_ENV, "").strip()
    if external:
        path = Path(external).expanduser()
        _merge_layer(merged, _read_toml(path, f"{MODELS_FILE_ENV}"), str(path))
        sources.append(str(path))

    origin = " + ".join(sources)
    tiers = {name: _spec(name, raw, origin) for name, raw in merged["tiers"].items()}
    if not tiers:
        raise ModelRegistryError(f"No model tiers defined ({origin})")

    for name, var in TIER_MODEL_ENV.items():
        override = env.get(var, "").strip()
        if override and name in tiers:
            spec = tiers[name]
            tiers[name] = TierSpec(
                **{**spec.__dict__, "candidates": (override,), "pinned_by": var}
            )

    default = merged["default_tier"] or next(iter(tiers))
    if not isinstance(default, str) or default not in tiers:
        raise ModelRegistryError(
            f"default_tier {default!r} is not a defined tier ({origin}); tiers: {list(tiers)}"
        )
    env_default = env.get(DEFAULT_TIER_ENV, "").strip().lower()
    if env_default and env_default != AUTO_TIER:
        if env_default in tiers:
            default = env_default
        else:
            logger.warning(
                f"{DEFAULT_TIER_ENV}={env_default!r} is not a tier ({list(tiers)}); "
                f"using {default!r}"
            )
    return ModelRegistry(default_tier=default, tiers=tiers, sources=tuple(sources))


# --- availability ---------------------------------------------------------------


@dataclass(frozen=True)
class ModelStatus:
    model_id: str
    status: str  # available | unavailable
    source: str  # generate | probe
    checked_at: datetime
    detail: str | None = None


class ModelStatusBook:
    """``model_status`` rows in the state database, read and written through ``StateStore``."""

    def __init__(self, state: StateStore, clock: Callable[[], datetime]) -> None:
        self.state = state
        self.clock = clock

    @classmethod
    def for_store(cls, store: ImageStore | None) -> ModelStatusBook | None:
        if store is None:
            return None
        return cls(store.state, store.clock)

    def get(self, model_id: str) -> ModelStatus | None:
        row = self.state.get_model_status(model_id)
        if row is None:
            return None
        return ModelStatus(
            model_id=model_id,
            status=row["status"],
            source=row["source"],
            checked_at=parse_ts(row["checked_at"]),
            detail=row["detail"],
        )

    def record_call(self, model_id: str, *, available: bool, detail: str | None = None) -> None:
        """Outcome of a real generation call: the authoritative status."""
        self.state.set_model_status(
            model_id,
            "available" if available else "unavailable",
            "generate",
            format_ts(self.clock()),
            detail,
        )

    def record_probe(self, model_id: str, *, found: bool) -> None:
        """Probe result; replaces a real call's result only once that has expired.

        A ``generate`` result is authoritative while it counts (an unavailable one
        for ``UNAVAILABLE_TTL``, an available one until the next call). An
        unavailable one past its TTL is stale: ``current_model_id`` already tries
        the candidate again, so the probe may refresh the record.
        """
        stale = self.get(model_id)
        expired = (
            stale is not None
            and stale.source == "generate"
            and stale.status == "unavailable"
            and self.unavailable_until(model_id) is None
        )
        self.state.set_model_status(
            model_id,
            "available" if found else "unavailable",
            "probe",
            format_ts(self.clock()),
            None,
            keep_source=None if expired else "generate",
        )

    def unavailable_until(self, model_id: str) -> datetime | None:
        """When a ``generate``-marked unavailable ID may be tried again; None if usable now."""
        status = self.get(model_id)
        if status is None or status.source != "generate" or status.status != "unavailable":
            return None
        until = status.checked_at + UNAVAILABLE_TTL
        return until if until > self.clock() else None

    def is_unavailable(self, model_id: str) -> bool:
        return self.unavailable_until(model_id) is not None

    def discovered(self) -> list[str]:
        raw = self.state.get_meta(DISCOVERED_META_KEY)
        if not raw:
            return []
        try:
            ids = json.loads(raw).get("ids", [])
        except (ValueError, AttributeError):
            return []
        return [i for i in ids if isinstance(i, str)]

    def set_discovered(self, ids: Iterable[str]) -> None:
        payload = {"checked_at": format_ts(self.clock()), "ids": sorted(set(ids))}
        self.state.set_meta(DISCOVERED_META_KEY, json.dumps(payload))


def current_model_id(spec: TierSpec, book: ModelStatusBook | None) -> str | None:
    """The ID the next call of this tier would use; None when every candidate is marked out."""
    if spec.pinned_by or book is None:
        return spec.candidates[0]
    for model_id in spec.candidates:
        if not book.is_unavailable(model_id):
            return model_id
    return None


# --- list_models ----------------------------------------------------------------


class ModelProber(Protocol):
    async def probe_model(self, model_id: str) -> bool: ...

    async def list_model_ids(self) -> list[str]: ...


def looks_like_image_model(model_id: str) -> bool:
    return bool(_IMAGE_MODEL_RE.search(model_id))


async def _probe(
    registry: ModelRegistry, prober: ModelProber
) -> tuple[dict[str, bool], list[str]]:
    ids = list(dict.fromkeys(c for spec in registry.tiers.values() for c in spec.candidates))
    found = {model_id: await prober.probe_model(model_id) for model_id in ids}
    listed = await prober.list_model_ids()
    for model_id in listed:
        if model_id in found:
            found[model_id] = True  # in ListModels: exists, whatever models.get said
    unmapped = sorted({m for m in listed if m not in found and looks_like_image_model(m)})
    return found, unmapped


async def list_models_payload(
    registry: ModelRegistry,
    book: ModelStatusBook | None,
    prober: ModelProber | None = None,
    *,
    refresh: bool = False,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """The ``list_models`` result (design 7.3): registry plus status.

    ``source`` is ``live`` after a successful probe, ``cached`` when statuses
    come from the state database, and ``static`` when there is no state
    database or the probe failed. A failed probe writes nothing and changes
    nothing about generation.
    """
    probed: dict[str, bool] | None = None
    unmapped: list[str] = []
    source = "cached" if book is not None else "static"
    if refresh:
        try:
            if prober is None:
                raise RuntimeError("no Gemini client to probe with")
            async with asyncio.timeout(timeout):
                probed, unmapped = await _probe(registry, prober)
            source = "live"
        except Exception as e:
            logger.warning(f"Model probe failed; showing the static registry: {e}")
            source = "static"
        if probed is not None and book is not None:
            for model_id, found in probed.items():
                book.record_probe(model_id, found=found)
            book.set_discovered(unmapped)
    elif book is not None:
        unmapped = book.discovered()

    tiers = []
    for spec in registry.tiers.values():
        candidates = []
        for model_id in spec.candidates:
            status = book.get(model_id) if book is not None else None
            if source == "static" and status is not None and status.source != "generate":
                status = None  # a failed refresh shows only real call results
            entry: dict[str, Any] = {"model_id": model_id, "status": "unknown",
                                     "checked_at": None, "source": None}
            if status is not None:
                entry.update(status=status.status, source=status.source,
                             checked_at=format_ts(status.checked_at))
            elif probed is not None and model_id in probed:
                entry.update(status="available" if probed[model_id] else "unavailable",
                             source="probe")
            candidates.append(entry)
        tiers.append(
            {
                **spec.as_dict(),
                "model_id": current_model_id(spec, book),
                "candidates": candidates,
            }
        )
    return {
        "default_tier": registry.default_tier,
        "tiers": tiers,
        "discovered_unmapped": unmapped,
        "source": source,
    }


def describe_tier(registry: ModelRegistry, tier: str) -> str:
    """``nb2 (id-1 -> id-2)``: one tier and its candidate chain, for the startup log."""
    spec = registry.get(tier)
    return f"{spec.name} ({' -> '.join(spec.candidates)})"
