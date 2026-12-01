"""Deprecation notices (design 10.5): 0.5 announced them; 0.6 serves them only in compat."""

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
    # 0.6: maintenance is gone entirely (not even in the compat surface, design 10.5);
    # show_output_stats now reports its replacement (list_images) too.
    assert DEPRECATED_FEATURES == (
        "file_id",
        "mode",
        "show_output_stats",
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
    assert "NANOBANANA_COMPAT=0.4" in notice["message"] and "1.0.0" in notice["message"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


@pytest.mark.parametrize("feature", ["prompt", "maintenance"])
def test_unknown_feature_is_a_programming_error(feature: str) -> None:
    with pytest.raises(KeyError):
        deprecation_notice(feature)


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
