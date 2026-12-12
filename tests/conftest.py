"""Test-wide warning filters for third-party Python 3.15 deprecations."""

import warnings

import pytest

# Model registry inputs (design 7.2). Pinned to "no override" for every test, so
# neither the host shell nor a repo .env (load_dotenv never overrides a variable
# that exists, even as "") changes the registry, the tools/list snapshot, or
# which model a test calls. Tests that need an override set it themselves.
_MODEL_REGISTRY_ENV = (
    "NANOBANANA_MODELS_FILE",
    "NANOBANANA_MODEL",
    "NANOBANANA_NB2_MODEL",
    "NANOBANANA_NB3_MODEL",
    "NANOBANANA_PRO_MODEL",
    "NANOBANANA_FLASH_MODEL",
    # 0.6 tool surface (design 3.5, 3.7, 6.5): profile, preview default, sources.
    "NANOBANANA_PROFILE",
    "NANOBANANA_PREVIEW",
    "NANOBANANA_ALLOWED_DIRS",
    "NANOBANANA_ALLOW_HTTPS_SOURCES",
    # 0.6 T7: the 0.4 tool surface switch (design 10.5); compat tests set it themselves.
    "NANOBANANA_COMPAT",
    "NANOBANANA_RETENTION_DAYS",
)


@pytest.fixture(autouse=True)
def _hermetic_model_registry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _MODEL_REGISTRY_ENV:
        monkeypatch.setenv(name, "")


def _ignore_third_party_py315_deprecations() -> None:
    """Ignore google-genai's use of typing._UnionGenericAlias.

    Python 3.15 deprecates that private alias (removal in 3.17). google-genai
    still builds a Union with it at import time, including the latest release.
    Pytest applies ``-W`` inside its own catch_warnings, after conftest import,
    so the ignore has to be installed from a hook that runs inside that context.
    Other DeprecationWarnings stay errors.
    """
    # warnings filters match the start of the message. The text is
    # "'_UnionGenericAlias' is deprecated ...", so the pattern must allow
    # the leading quote.
    warnings.filterwarnings(
        "ignore",
        message=r".*_UnionGenericAlias.*",
        category=DeprecationWarning,
    )


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_collection(session):
    _ignore_third_party_py315_deprecations()
    return (yield)


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_protocol(item):
    _ignore_third_party_py315_deprecations()
    return (yield)
