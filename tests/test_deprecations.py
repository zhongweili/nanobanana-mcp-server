"""0.5.x deprecation notices (design 10.5): behaviour unchanged, notice in the result."""

import logging

import pytest

from nanobanana_mcp_server.core.deprecations import (
    DEPRECATED_FEATURES,
    deprecation_notice,
    generate_image_deprecations,
    with_deprecations,
)

pytestmark = pytest.mark.unit


def test_deprecated_feature_list() -> None:
    assert DEPRECATED_FEATURES == (
        "file_id",
        "maintenance",
        "mode",
        "system_instruction",
        "upload_file",
    )


@pytest.mark.parametrize("feature", DEPRECATED_FEATURES)
def test_notice_shape_and_stderr_warning(feature: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="nanobanana_mcp_server.core.deprecations"):
        notice = deprecation_notice(feature)
    assert notice["feature"] == feature
    assert notice["removed_in"] == "0.6.0"
    assert notice["replacement"]
    assert f"'{feature}' is deprecated" in notice["message"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_unknown_feature_is_a_programming_error() -> None:
    with pytest.raises(KeyError):
        deprecation_notice("prompt")


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"file_id": None, "mode": "auto", "system_instruction": None}, []),
        ({"file_id": "", "mode": "auto", "system_instruction": ""}, []),
        ({"file_id": "files/abc", "mode": "auto", "system_instruction": None}, ["file_id"]),
        ({"file_id": None, "mode": "edit", "system_instruction": None}, ["mode"]),
        ({"file_id": None, "mode": "generate", "system_instruction": None}, ["mode"]),
        ({"file_id": None, "mode": "auto", "system_instruction": "calm"}, ["system_instruction"]),
        (
            {"file_id": "files/abc", "mode": "edit", "system_instruction": "calm"},
            ["file_id", "mode", "system_instruction"],
        ),
    ],
)
def test_generate_image_deprecations(kwargs: dict, expected: list[str]) -> None:
    assert [n["feature"] for n in generate_image_deprecations(**kwargs)] == expected


def test_with_deprecations_leaves_clean_results_untouched() -> None:
    assert with_deprecations({"a": 1}, []) == {"a": 1}
    notice = {"feature": "mode"}
    assert with_deprecations({"a": 1}, [notice]) == {"a": 1, "deprecations": [notice]}
