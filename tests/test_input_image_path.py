"""Input image paths must resolve to a supported image file."""

import pytest

from nanobanana_mcp_server.core.exceptions import ValidationError
from nanobanana_mcp_server.utils.validation_utils import validate_input_image_path
from tests._helpers import registered_tools


@pytest.mark.unit
@pytest.mark.parametrize("suffix", [".png", ".jpg", ".jpeg", ".webp", ".gif", ".JPG"])
def test_supported_image_file_is_accepted(tmp_path, suffix):
    image = tmp_path / f"photo{suffix}"
    image.write_bytes(b"img")

    assert validate_input_image_path(str(image), index=1) == image.resolve()


@pytest.mark.unit
def test_non_image_extension_is_rejected(tmp_path):
    secret = tmp_path / "notes.txt"
    secret.write_text("secret")

    with pytest.raises(ValidationError, match="must be an image file"):
        validate_input_image_path(str(secret), index=2)


@pytest.mark.unit
def test_symlink_to_non_image_is_rejected(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    link = tmp_path / "photo.png"
    link.symlink_to(secret)

    with pytest.raises(ValidationError, match="must be an image file"):
        validate_input_image_path(str(link))


@pytest.mark.unit
def test_symlink_to_image_is_accepted(tmp_path):
    real = tmp_path / "real.jpg"
    real.write_bytes(b"img")
    link = tmp_path / "alias.png"
    link.symlink_to(real)

    assert validate_input_image_path(str(link)) == real.resolve()


@pytest.mark.unit
def test_missing_file_and_directory_are_rejected(tmp_path):
    with pytest.raises(ValidationError, match="not found"):
        validate_input_image_path(str(tmp_path / "missing.png"), index=1)

    with pytest.raises(ValidationError, match="not a file"):
        validate_input_image_path(str(tmp_path), index=1)


@pytest.mark.unit
def test_generate_image_rejects_non_image_before_reading(tmp_path):
    import asyncio

    from fastmcp import FastMCP

    from nanobanana_mcp_server.config.settings import ModelTier
    from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool
    from tests._fakes import ctx_for, fake_services, models_of

    secret = tmp_path / "id_rsa.txt"
    secret.write_text("secret")

    services = fake_services(tmp_path)
    select_tier = services.selector.select_tier
    called = []

    def spy(*args, **kwargs):
        called.append(True)
        return select_tier(*args, **kwargs)

    services.selector.select_tier = spy
    server = FastMCP("test")
    register_generate_image_tool(server)
    generate_image = registered_tools(server)[0].fn

    with pytest.raises(ValidationError, match="must be an image file"):
        asyncio.run(
            generate_image(
                prompt="edit this",
                mode="edit",
                input_image_path_1=str(secret),
                _ctx=ctx_for(services),
            )
        )

    assert called == [True]
    assert all(models_of(services, tier).calls == [] for tier in ModelTier if tier != ModelTier.AUTO)
