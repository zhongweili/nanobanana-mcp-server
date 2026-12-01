"""
Tests for output_path parameter functionality.

This module tests the output_path feature, including:
- resolve_output_path utility function
- validate_output_path validation
- Parameter integration with generate_image tool
- Edge cases and error handling
"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from nanobanana_mcp_server.core.exceptions import ValidationError
from nanobanana_mcp_server.utils.validation_utils import (
    IMAGE_EXTENSIONS,
    resolve_output_path,
    validate_output_path,
)
from tests._helpers import registered_tools


class TestResolveOutputPath:
    """Test resolve_output_path utility function."""

    def test_none_returns_default_directory(self):
        """None output_path uses default directory with generated filename."""
        with TemporaryDirectory() as tmpdir:
            # Resolve tmpdir to handle macOS /private/var symlink
            resolved_tmpdir = str(Path(tmpdir).resolve())
            result = resolve_output_path(None, tmpdir, "gen_123.png")
            assert result == os.path.join(resolved_tmpdir, "gen_123.png")

    def test_none_creates_default_directory_if_missing(self):
        """None output_path creates default directory if it doesn't exist."""
        with TemporaryDirectory() as tmpdir:
            new_dir = os.path.join(tmpdir, "new_subdir")
            resolved_new_dir = str(Path(new_dir).resolve())
            result = resolve_output_path(None, new_dir, "gen_123.png")
            assert result == os.path.join(resolved_new_dir, "gen_123.png")
            assert Path(new_dir).exists()

    def test_file_path_with_png_extension(self):
        """File path with .png extension is used directly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "custom", "image.png")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result == str(Path(output).resolve())
            assert Path(result).parent.exists()  # Parent created

    def test_file_path_with_jpg_extension(self):
        """File path with .jpg extension is used directly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "photo.jpg")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("photo.jpg")

    def test_file_path_with_jpeg_extension(self):
        """File path with .jpeg extension is used directly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "photo.jpeg")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("photo.jpeg")

    def test_file_path_with_webp_extension(self):
        """File path with .webp extension is used directly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "photo.webp")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("photo.webp")

    def test_file_path_with_gif_extension(self):
        """File path with .gif extension is used directly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "animation.gif")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("animation.gif")

    def test_existing_directory(self):
        """Existing directory uses generated filename."""
        with TemporaryDirectory() as tmpdir:
            result = resolve_output_path(tmpdir, "/default", "gen_123.png")
            expected = str(Path(tmpdir).resolve() / "gen_123.png")
            assert result == expected

    def test_directory_with_trailing_slash(self):
        """Path ending with / is treated as directory."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "newdir") + "/"
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("gen.png")
            assert "newdir" in result
            assert Path(result).parent.exists()

    def test_directory_with_os_separator(self):
        """Path ending with os.sep is treated as directory."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "newdir") + os.sep
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("gen.png")
            assert Path(result).parent.exists()

    def test_ambiguous_path_no_extension_rejected(self):
        """Path without extension that is not a directory is rejected, not written."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "myimage")
            with pytest.raises(ValidationError, match="image extension"):
                resolve_output_path(output, "/default", "gen.png")
            assert not os.path.exists(output)

    def test_creates_parent_directories(self):
        """Parent directories are created automatically."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "deep", "nested", "path", "image.png")
            result = resolve_output_path(output, "/default", "gen.png")
            assert Path(result).parent.exists()

    def test_relative_path_resolved_to_absolute(self):
        """Relative paths are resolved to absolute."""
        result = resolve_output_path("./output/image.png", "/default", "gen.png")
        assert os.path.isabs(result)

    def test_home_directory_expansion(self):
        """Paths with ~ are expanded."""
        result = resolve_output_path("~/images/photo.png", "/default", "gen.png")
        assert "~" not in result
        assert os.path.isabs(result)

    def test_multiple_images_first_index(self):
        """First image (index 1) uses exact path."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "image.png")
            result = resolve_output_path(output, "/default", "gen.png", image_index=1)
            assert result.endswith("image.png")
            assert "_2" not in result

    def test_multiple_images_second_index(self):
        """Second image (index 2) appends _2 to filename."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "image.png")
            result = resolve_output_path(output, "/default", "gen.png", image_index=2)
            assert result.endswith("image_2.png")

    def test_multiple_images_third_index(self):
        """Third image (index 3) appends _3 to filename."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "photo.jpg")
            result = resolve_output_path(output, "/default", "gen.png", image_index=3)
            assert result.endswith("photo_3.jpg")

    def test_multiple_images_with_directory(self):
        """Multiple images with directory use default filenames (no indexing needed)."""
        with TemporaryDirectory() as tmpdir:
            # When output_path is a directory, default_filename is used as-is
            # So each call should generate unique filenames from the caller
            result1 = resolve_output_path(tmpdir, "/default", "gen_1.png", image_index=1)
            result2 = resolve_output_path(tmpdir, "/default", "gen_2.png", image_index=2)
            assert result1.endswith("gen_1.png")
            assert result2.endswith("gen_2.png")

    def test_multiple_images_no_extension_rejected(self):
        """Multiple images with an extensionless path are rejected too."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "myimage")
            with pytest.raises(ValidationError):
                resolve_output_path(output, "/default", "gen.png", image_index=2)


class TestValidateOutputPath:
    """Test validate_output_path validation function."""

    def test_none_is_valid(self):
        """None output_path is always valid."""
        # Should not raise
        validate_output_path(None)

    def test_valid_file_path(self):
        """Valid file path passes validation."""
        with TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "image.png")
            validate_output_path(path)

    def test_valid_directory_path(self):
        """Valid directory path passes validation."""
        with TemporaryDirectory() as tmpdir:
            validate_output_path(tmpdir)

    def test_empty_string_raises_error(self):
        """Empty string raises ValidationError."""
        with pytest.raises(ValidationError, match="cannot be an empty string"):
            validate_output_path("")

    def test_whitespace_only_raises_error(self):
        """Whitespace-only string raises ValidationError."""
        with pytest.raises(ValidationError, match="cannot be an empty string"):
            validate_output_path("   ")

    def test_system_bin_path_raises_error(self):
        """Path to /bin raises ValidationError."""
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path("/bin/image.png")

    def test_system_etc_path_raises_error(self):
        """Path to /etc is rejected on every platform, including macOS (/private/etc)."""
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path("/etc/image.png")

    def test_system_usr_bin_path_raises_error(self):
        """Path to /usr/bin raises ValidationError."""
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path("/usr/bin/image.png")


class TestImageExtensions:
    """Test IMAGE_EXTENSIONS constant."""

    def test_contains_common_extensions(self):
        """IMAGE_EXTENSIONS contains common image formats."""
        assert ".png" in IMAGE_EXTENSIONS
        assert ".jpg" in IMAGE_EXTENSIONS
        assert ".jpeg" in IMAGE_EXTENSIONS
        assert ".webp" in IMAGE_EXTENSIONS
        assert ".gif" in IMAGE_EXTENSIONS

    def test_extensions_are_lowercase(self):
        """All extensions are lowercase."""
        for ext in IMAGE_EXTENSIONS:
            assert ext == ext.lower()

    def test_extensions_start_with_dot(self):
        """All extensions start with a dot."""
        for ext in IMAGE_EXTENSIONS:
            assert ext.startswith(".")


class TestOutputPathToolParameter:
    """Test output_path parameter in generate_image tool."""

    def test_generate_image_accepts_output_path(self):
        """Verify generate_image function accepts output_path parameter."""
        from fastmcp import FastMCP

        from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool

        server = FastMCP("test")
        register_generate_image_tool(server)

        # Access the registered tool through FastMCP's internal structure
        # FastMCP Tool stores parameters as a JSON schema, not a function reference
        tools = registered_tools(server)
        assert len(tools) > 0
        tool = tools[0]
        properties = tool.parameters.get("properties", {})
        assert "output_path" in properties

    def test_output_path_has_correct_default(self):
        """Verify output_path defaults to None (not required)."""
        from fastmcp import FastMCP

        from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool

        server = FastMCP("test")
        register_generate_image_tool(server)

        tools = registered_tools(server)
        assert len(tools) > 0
        tool = tools[0]
        # In JSON schema, optional params with default None are not in "required"
        required = tool.parameters.get("required", [])
        assert "output_path" not in required


class TestEnhancedImageServiceOutputPath:
    """Test output_path in EnhancedImageService."""

    def test_generate_images_accepts_output_path(self):
        """Verify generate_images method accepts output_path parameter."""
        import inspect

        from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService

        sig = inspect.signature(EnhancedImageService.generate_images)
        assert "output_path" in sig.parameters

    def test_edit_image_by_file_id_accepts_output_path(self):
        """Verify edit_image_by_file_id accepts output_path parameter."""
        import inspect

        from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService

        sig = inspect.signature(EnhancedImageService.edit_image_by_file_id)
        assert "output_path" in sig.parameters

    def test_edit_image_by_path_accepts_output_path(self):
        """Verify edit_image_by_path accepts output_path parameter."""
        import inspect

        from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService

        sig = inspect.signature(EnhancedImageService.edit_image_by_path)
        assert "output_path" in sig.parameters

    def test_process_generated_image_accepts_output_path(self):
        """Verify _process_generated_image accepts output_path parameter."""
        import inspect

        from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService

        sig = inspect.signature(EnhancedImageService._process_generated_image)
        assert "output_path" in sig.parameters

    def test_process_edited_image_accepts_output_path(self):
        """Verify _process_edited_image accepts output_path parameter."""
        import inspect

        from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService

        sig = inspect.signature(EnhancedImageService._process_edited_image)
        assert "output_path" in sig.parameters


class TestOutputPathEdgeCases:
    """Test edge cases for output_path."""

    def test_path_with_spaces(self):
        """Path with spaces is handled correctly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "my folder", "my image.png")
            result = resolve_output_path(output, "/default", "gen.png")
            assert "my folder" in result
            assert result.endswith("my image.png")
            assert Path(result).parent.exists()

    def test_path_with_unicode(self):
        """Path with unicode characters is handled correctly."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "图片", "照片.png")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("照片.png")
            assert Path(result).parent.exists()

    def test_very_long_path(self):
        """Very long paths are handled (up to filesystem limits)."""
        with TemporaryDirectory() as tmpdir:
            # Create a path that's long but within reasonable limits
            long_name = "a" * 100 + ".png"
            output = os.path.join(tmpdir, long_name)
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith(long_name)

    def test_uppercase_extension(self):
        """Uppercase extensions are recognized."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "IMAGE.PNG")
            result = resolve_output_path(output, "/default", "gen.png")
            # Should be recognized as a file path due to extension
            assert result.endswith("IMAGE.PNG")

    def test_mixed_case_extension(self):
        """Mixed case extensions are recognized."""
        with TemporaryDirectory() as tmpdir:
            output = os.path.join(tmpdir, "photo.JpG")
            result = resolve_output_path(output, "/default", "gen.png")
            assert result.endswith("photo.JpG")




class TestOutputPathBoundaries:
    """Boundary cases for the 0.4.8 output_path rules.

    The path must end with an image extension or a path separator (or name an
    existing directory), and the check runs on the real path.
    """

    def test_no_extension_rejected(self, tmp_path):
        target = tmp_path / "notes"
        with pytest.raises(ValidationError, match="image extension"):
            validate_output_path(str(target))

    def test_non_image_extension_rejected(self, tmp_path):
        with pytest.raises(ValidationError, match="image extension"):
            validate_output_path(str(tmp_path / "config.txt"))

    def test_existing_file_without_extension_not_overwritten(self, tmp_path):
        victim = tmp_path / ".bashrc"
        victim.write_text("keep me")
        with pytest.raises(ValidationError):
            resolve_output_path(str(victim), "/default", "gen.png")
        assert victim.read_text() == "keep me"

    def test_trailing_separator_means_directory(self, tmp_path):
        target = str(tmp_path / "new_dir") + os.sep
        validate_output_path(target)
        result = resolve_output_path(target, "/default", "gen.png")
        assert result == str((tmp_path / "new_dir").resolve() / "gen.png")
        assert (tmp_path / "new_dir").is_dir()

    def test_trailing_separator_wins_over_extension(self, tmp_path):
        target = str(tmp_path / "shots.png") + "/"
        result = resolve_output_path(target, "/default", "gen.png")
        assert result == str((tmp_path / "shots.png").resolve() / "gen.png")

    def test_trailing_separator_on_existing_file_rejected(self, tmp_path):
        existing = tmp_path / "file.png"
        existing.write_bytes(b"x")
        with pytest.raises(ValidationError, match="existing file"):
            validate_output_path(str(existing) + "/")

    def test_existing_directory_without_separator_accepted(self, tmp_path):
        validate_output_path(str(tmp_path))
        result = resolve_output_path(str(tmp_path), "/default", "gen.png")
        assert result == str(tmp_path.resolve() / "gen.png")

    def test_symlinked_dir_pointing_to_etc_rejected(self, tmp_path):
        link = tmp_path / "innocent"
        link.symlink_to("/etc")
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path(str(link / "image.png"))
        with pytest.raises(ValidationError, match="system directory"):
            resolve_output_path(str(link) + "/", "/default", "gen.png")

    def test_symlinked_png_pointing_to_non_image_rejected(self, tmp_path):
        """An image-named symlink to a non-image file is judged by its real path."""
        real = tmp_path / "secrets.txt"
        real.write_text("keep me")
        link = tmp_path / "out.png"
        link.symlink_to(real)
        with pytest.raises(ValidationError, match="image extension"):
            resolve_output_path(str(link), "/default", "gen.png")
        assert real.read_text() == "keep me"

    def test_symlinked_png_pointing_to_system_file_rejected(self, tmp_path):
        link = tmp_path / "out.png"
        link.symlink_to("/etc/hosts")
        with pytest.raises(ValidationError):
            validate_output_path(str(link))

    def test_dotdot_traversal_into_etc_rejected(self, tmp_path):
        depth = len(tmp_path.resolve().parts)
        traversal = str(tmp_path) + "/.." * (depth + 2) + "/etc/image.png"
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path(traversal)

    def test_dotdot_inside_allowed_tree_accepted(self, tmp_path):
        (tmp_path / "a").mkdir()
        target = str(tmp_path / "a" / ".." / "b" / "img.png")
        result = resolve_output_path(target, "/default", "gen.png")
        assert result == str(tmp_path.resolve() / "b" / "img.png")

    @pytest.mark.parametrize(
        "path",
        [
            "/System/Library/image.png",
            "/private/etc/image.png",
            "/private/var/log/image.png",
            "/var/log/image.png",
            "/usr/sbin/image.png",
            "/sbin/image.png",
            "/dev/image.png",
        ],
    )
    def test_system_directories_rejected(self, path):
        """Rejected on every platform, whether or not the directory exists."""
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path(path)

    @pytest.mark.parametrize("path", ["/ETC/image.png", "/system/Library/image.png"])
    def test_system_directory_check_ignores_case(self, path):
        """macOS filesystems are case-insensitive, so /SYSTEM is /System."""
        with pytest.raises(ValidationError, match="system directory"):
            validate_output_path(path)

    @pytest.mark.parametrize(
        "path", ["/etcetera/image.png", "/binaries/image.png", "/Systems/image.png"]
    )
    def test_system_directory_check_matches_whole_components(self, path):
        """/etcetera is not /etc. Paths are only validated, never created here."""
        validate_output_path(path)


# Mark all tests as unit tests
pytestmark = pytest.mark.unit


class TestDerivedIndexedPath:
    """Names derived for the 2nd..nth image get the same real path checks."""

    def test_plain_derived_name_passes(self, tmp_path):
        result = resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 2)
        assert result == str(tmp_path.resolve() / "out_2.png")

    def test_derived_symlink_to_system_dir_rejected(self, tmp_path):
        (tmp_path / "out_2.png").symlink_to("/etc/hosts")
        with pytest.raises(ValidationError):
            resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 2)

    def test_derived_symlink_to_user_file_rejected(self, tmp_path):
        target = tmp_path / "precious.png"
        target.write_bytes(b"keep me")
        (tmp_path / "out_3.png").symlink_to(target)
        with pytest.raises(ValidationError, match="symbolic link"):
            resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 3)
        assert target.read_bytes() == b"keep me"

    def test_derived_dangling_symlink_rejected(self, tmp_path):
        (tmp_path / "out_2.png").symlink_to(tmp_path / "missing.png")
        with pytest.raises(ValidationError, match="symbolic link"):
            resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 2)

    def test_derived_existing_directory_rejected(self, tmp_path):
        (tmp_path / "out_2.png").mkdir()
        with pytest.raises(ValidationError, match="existing directory"):
            resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 2)

    def test_first_index_unaffected_by_derived_symlink(self, tmp_path):
        (tmp_path / "out_2.png").symlink_to("/etc/hosts")
        result = resolve_output_path(str(tmp_path / "out.png"), "/default", "gen.png", 1)
        assert result == str(tmp_path.resolve() / "out.png")


class TestUnresolvablePaths:
    """Paths that cannot be resolved raise ValidationError, not a raw error."""

    def test_symlink_loop_raises_validation_error(self, tmp_path):
        a = tmp_path / "loop_a.png"
        b = tmp_path / "loop_b.png"
        a.symlink_to(b)
        b.symlink_to(a)
        with pytest.raises(ValidationError, match="cannot be resolved"):
            validate_output_path(str(a))
        with pytest.raises(ValidationError, match="cannot be resolved"):
            resolve_output_path(str(a), "/default", "gen.png")

    def test_embedded_nul_byte_raises_validation_error(self, tmp_path):
        bad = str(tmp_path / "bad\x00name.png")
        with pytest.raises(ValidationError, match="cannot be resolved"):
            validate_output_path(bad)
        with pytest.raises(ValidationError, match="cannot be resolved"):
            resolve_output_path(bad, "/default", "gen.png")
