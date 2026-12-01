"""Fixtures for the ``NANOBANANA_COMPAT=0.4`` surface (design 10.5). Nothing reaches Gemini.

Run as ``NANOBANANA_COMPAT=0.4 uv run pytest tests/compat/``. The repo conftest
blanks NANOBANANA_* for every test, so the requested value is captured at import
(``REQUESTED_COMPAT``) and each test turns the surface on through its config.
"""

from __future__ import annotations

import itertools
import os
from typing import TYPE_CHECKING, Any

import pytest

from nanobanana_mcp_server.store import ImageStore
from tests._fakes import FakeModels, image_response, png_bytes, tool_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

REQUESTED_COMPAT = os.environ.get("NANOBANANA_COMPAT")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ImageStore]:
    s = ImageStore(tmp_path / "out")
    yield s
    s.close()


@pytest.fixture
def models() -> FakeModels:
    """Every request returns a different 8x8 PNG (see tests/test_list_delete_tools.py)."""
    counter = itertools.count(1)
    return FakeModels(default=lambda: image_response(
        png_bytes((8, 8), (next(counter) % 256, 40, 50))))


@pytest.fixture
def compat_app(tmp_path: Path, store: ImageStore, models: FakeModels) -> tuple[Any, Any]:
    """The production server with ``compat="0.4"``, local profile, on fake Gemini models."""
    return tool_app(tmp_path, store=store, models=models, compat="0.4")
