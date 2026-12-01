"""Image sources and the path rules (design 3.5, 6.5, 6.6). Nothing here leaves the machine:
HTTPS is exercised with an injected resolver and connection, never a socket."""

from __future__ import annotations

import io
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.core.exceptions import ToolCallError
from nanobanana_mcp_server.sources import (
    HttpsFetcher,
    SourcePolicy,
    SourceResolver,
    check_image_bytes,
    classify,
    default_allowed_dirs,
    is_public_address,
    parse_allowed_dirs,
)
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import png_bytes

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def allowed(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    d.mkdir()
    return d


def resolver(store: ImageStore | None, allowed: Path, **policy: Any) -> SourceResolver:
    return SourceResolver(store, SourcePolicy(allowed_dirs=(str(allowed),), **policy))


def code_of(exc_info: pytest.ExceptionInfo[ToolCallError]) -> str:
    return exc_info.value.code


def write_png(path: Path, color: tuple[int, int, int] = (1, 2, 3)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes(color=color))
    return path


# --- handles ----------------------------------------------------------------------------------


def test_handle_resolves_to_its_bytes(store: ImageStore, allowed: Path) -> None:
    rec = store.store_bytes(png_bytes(), kind="generated")
    got = resolver(store, allowed).resolve(rec.image_id)
    assert got.image_id == rec.image_id and got.imported is False
    assert got.data == png_bytes() and got.mime_type == "image/png"


@pytest.mark.parametrize("handle", ["img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", "img_bad"])
def test_unknown_or_malformed_handle_is_image_not_found(
    store: ImageStore, allowed: Path, handle: str
) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(handle)
    assert code_of(e) == "image_not_found"


def test_expired_handle_is_image_expired(tmp_path: Path, allowed: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    s = ImageStore(tmp_path / "s", retention_days=1, clock=lambda: now[0])
    try:
        rec = s.store_bytes(png_bytes(), kind="generated")
        now[0] += timedelta(days=2)
        with pytest.raises(ToolCallError) as e:
            resolver(s, allowed).resolve(rec.image_id)
        assert code_of(e) == "image_expired"
        assert e.value.details["image_id"] == rec.image_id
    finally:
        s.close()


def test_handle_without_a_store_is_image_not_found(allowed: Path) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(None, allowed).resolve("img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A")
    assert code_of(e) == "image_not_found"


def test_handle_whose_file_vanished_is_image_not_found(store: ImageStore, allowed: Path) -> None:
    rec = store.store_bytes(png_bytes(), kind="generated")
    (store.root / rec.storage_key).unlink()
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(rec.image_id)
    assert code_of(e) == "image_not_found"


# --- local paths --------------------------------------------------------------------------------


def test_absolute_path_is_imported_once_then_reused(store: ImageStore, allowed: Path) -> None:
    src = write_png(allowed / "hero.png")
    r = resolver(store, allowed)
    first = r.resolve(str(src))
    assert first.imported is True and first.image_id
    rec = store.get(first.image_id)
    assert rec is not None and rec.kind == "imported"
    assert rec.params == {"imported_from": "file", "source_path": str(src.resolve())}
    again = r.resolve(str(src))
    assert again.imported is False and again.image_id == first.image_id
    assert first.as_dict() == {"image_id": first.image_id, "imported": True, "source": str(src)}


def test_tilde_path_is_expanded(tmp_path: Path, store: ImageStore, monkeypatch) -> None:
    home = tmp_path / "home"
    write_png(home / "pics" / "a.jpg".replace(".jpg", ".png"))
    monkeypatch.setenv("HOME", str(home))
    r = SourceResolver(store, SourcePolicy(allowed_dirs=(str(home),)))
    assert r.resolve("~/pics/a.png").imported is True


def test_dot_directory_under_home_is_not_allowed(tmp_path: Path, store, monkeypatch) -> None:
    home = tmp_path / "home"
    write_png(home / ".ssh" / "key.png")
    monkeypatch.setenv("HOME", str(home))
    r = SourceResolver(store, SourcePolicy(allowed_dirs=(str(home),)))
    with pytest.raises(ToolCallError) as e:
        r.resolve("~/.ssh/key.png")
    assert code_of(e) == "source_not_allowed"
    # Another allowed root that covers it explicitly wins.
    r2 = SourceResolver(store, SourcePolicy(allowed_dirs=(str(home), str(home / ".ssh"))))
    assert r2.resolve("~/.ssh/key.png").image_id


@pytest.mark.parametrize("source", ["hero.png", "./hero.png", "pics/hero.png"])
def test_relative_path_is_rejected(store, allowed: Path, source: str, monkeypatch) -> None:
    write_png(allowed / "pics" / "hero.png")
    write_png(allowed / "hero.png")
    monkeypatch.chdir(allowed)
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(source)
    assert code_of(e) == "source_not_allowed"


def test_symlink_escaping_the_allowed_dirs_is_rejected(tmp_path: Path, store, allowed) -> None:
    outside = write_png(tmp_path / "outside" / "secret.png")
    link = allowed / "innocent.png"
    link.symlink_to(outside)
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(link))
    assert code_of(e) == "source_not_allowed"


def test_symlink_inside_the_allowed_dirs_is_followed(store, allowed: Path) -> None:
    target = write_png(allowed / "real.png")
    (allowed / "alias.png").symlink_to(target)
    assert resolver(store, allowed).resolve(str(allowed / "alias.png")).image_id


def test_symlink_to_a_non_image_is_rejected(store, allowed: Path) -> None:
    secret = allowed / "notes.txt"
    secret.write_text("secret")
    (allowed / "notes.png").symlink_to(secret)
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(allowed / "notes.png"))
    assert code_of(e) == "invalid_argument"


@pytest.mark.parametrize("rel", ["sub/../hero.png", "../work/hero.png"])
def test_dotdot_is_rejected_even_inside_the_allowed_dirs(store, allowed: Path, rel: str) -> None:
    write_png(allowed / "hero.png")
    (allowed / "sub").mkdir()
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(f"{allowed}/{rel}")
    assert code_of(e) == "source_not_allowed"


def test_path_outside_the_allowed_dirs_is_rejected_without_revealing_existence(
    tmp_path: Path, store, allowed: Path
) -> None:
    exists = write_png(tmp_path / "elsewhere" / "a.png")
    r = resolver(store, allowed)
    with pytest.raises(ToolCallError) as e1:
        r.resolve(str(exists))
    with pytest.raises(ToolCallError) as e2:
        r.resolve(str(tmp_path / "elsewhere" / "missing.png"))
    assert code_of(e1) == code_of(e2) == "source_not_allowed"
    assert e1.value.message == e2.value.message


@pytest.mark.parametrize("path", ["/etc/hosts.png", "/private/etc/x.png", "/ETC/x.png"])
def test_system_directories_are_never_allowed(store, path: str) -> None:
    r = SourceResolver(store, SourcePolicy(allowed_dirs=("/",)))
    with pytest.raises(ToolCallError) as e:
        r.resolve(path)
    assert code_of(e) == "source_not_allowed"


def test_missing_file_is_image_not_found(store, allowed: Path) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(allowed / "nope.png"))
    assert code_of(e) == "image_not_found"


def test_non_image_file_is_rejected(store, allowed: Path) -> None:
    fake = allowed / "fake.png"
    fake.write_bytes(b"#!/bin/sh\necho not an image\n")
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(fake))
    assert code_of(e) == "invalid_argument"
    txt = allowed / "a.txt"
    txt.write_bytes(png_bytes())
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(txt))
    assert code_of(e) == "invalid_argument"


def test_directory_named_like_an_image_is_rejected(store, allowed: Path) -> None:
    (allowed / "dir.png").mkdir()
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(allowed / "dir.png"))
    assert code_of(e) == "invalid_argument"


def test_file_over_the_size_limit_is_input_too_large(store, allowed: Path) -> None:
    big = write_png(allowed / "big.png")
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed, max_bytes=len(big.read_bytes()) - 1).resolve(str(big))
    assert code_of(e) == "input_too_large"


def test_too_many_pixels_is_input_too_large(store, allowed: Path) -> None:
    src = allowed / "wide.png"
    src.write_bytes(png_bytes(size=(100, 100)))
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed, max_pixels=9_999).resolve(str(src))
    assert code_of(e) == "input_too_large"


def test_unsupported_image_format_is_rejected(store, allowed: Path) -> None:
    buf = io.BytesIO()
    PILImage.new("RGB", (4, 4)).save(buf, format="BMP")
    src = allowed / "x.png"
    src.write_bytes(buf.getvalue())
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(str(src))
    assert code_of(e) == "invalid_argument" and "BMP" in e.value.message


def test_paths_work_without_a_store_but_get_no_handle(allowed: Path) -> None:
    got = resolver(None, allowed).resolve(str(write_png(allowed / "a.png")))
    assert got.image_id is None and got.input_image().data == png_bytes(color=(1, 2, 3))


# --- remote profile -----------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["/tmp/a.png", "~/a.png", "a.png", "./a.png"])
def test_remote_profile_rejects_every_path(store, allowed: Path, source: str) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed, profile="remote").resolve(source)
    assert code_of(e) == "source_not_allowed"
    assert "path" not in e.value.message.lower()


def test_remote_profile_still_accepts_handles(store, allowed: Path) -> None:
    rec = store.store_bytes(png_bytes(), kind="generated")
    assert resolver(store, allowed, profile="remote").resolve(rec.image_id).image_id


# --- other strings ------------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["http://example.com/a.png", "file:///etc/passwd",
                                    "data:image/png;base64,AAAA", "ftp://x/a.png"])
def test_non_https_urls_are_rejected(store, allowed: Path, source: str) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed, allow_https=True).resolve(source)
    assert code_of(e) == "source_not_allowed"


@pytest.mark.parametrize("source", ["", "   ", "banana"])
def test_empty_or_unrecognised_source_is_invalid_argument(store, allowed, source: str) -> None:
    with pytest.raises(ToolCallError) as e:
        resolver(store, allowed).resolve(source)
    assert code_of(e) == "invalid_argument"


@pytest.mark.parametrize(("source", "kind"), [
    ("img_X", "handle"), ("HTTPS://a/b.png", "https"), ("/a.png", "path"), ("~/a", "path"),
    ("a/b", "relative"), ("x.webp", "relative"), ("s3://b/k", "url"), ("cat", "unknown"),
])
def test_classify(source: str, kind: str) -> None:
    assert classify(source) == kind


# --- HTTPS (design 6.6) -------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"", headers: dict | None = None):
        self.status = status
        self._body = io.BytesIO(body)
        self._headers = headers or {}

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read(self, n: int) -> bytes:
        return self._body.read(n)


class FakeConnection:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[tuple[str, str, dict]] = []
        self.closed = False

    def request(self, method: str, url: str, *, headers: dict) -> None:
        self.requests.append((method, url, headers))

    def getresponse(self) -> FakeResponse:
        return self.response

    def close(self) -> None:
        self.closed = True


def https_resolver(store, allowed, *, addresses=("93.184.216.34",), response=None, **kw):
    conns: list[FakeConnection] = []
    seen: list[tuple] = []

    def connect(ip: str, host: str, port: int, timeout: float) -> FakeConnection:
        seen.append((ip, host, port, timeout))
        conn = FakeConnection(response or FakeResponse(200, png_bytes()))
        conns.append(conn)
        return conn

    fetcher = HttpsFetcher(resolve=lambda host, port: list(addresses), connect=connect)
    r = SourceResolver(store, SourcePolicy(allowed_dirs=(str(allowed),), allow_https=True, **kw),
                       fetcher)
    return r, conns, seen


def test_https_is_off_by_default(store, allowed: Path) -> None:
    r, conns, _ = https_resolver(store, allowed)
    r.policy = SourcePolicy(allowed_dirs=(str(allowed),))
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://images.example/a.png")
    assert code_of(e) == "source_not_allowed" and conns == []


def test_https_enabled_downloads_from_the_checked_ip_and_imports(store, allowed: Path) -> None:
    r, conns, seen = https_resolver(store, allowed)
    got = r.resolve("https://images.example/a.png?size=1")
    assert got.imported is True and got.data == png_bytes()
    assert seen[0][:3] == ("93.184.216.34", "images.example", 443)
    assert conns[0].requests[0][:2] == ("GET", "/a.png?size=1")
    assert conns[0].requests[0][2]["Host"] == "images.example"
    assert conns[0].closed
    rec = store.get(got.image_id)
    assert rec is not None and rec.params["source_url"] == "https://images.example/a.png?size=1"


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254",
                                "::1", "fd00:ec2::254", "::ffff:127.0.0.1", "100.100.100.200",
                                "0.0.0.0", "224.0.0.1"])
def test_https_to_internal_addresses_is_rejected(store, allowed: Path, ip: str) -> None:
    r, conns, _ = https_resolver(store, allowed, addresses=(ip,))
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://sneaky.example/a.png")
    assert code_of(e) == "source_not_allowed" and conns == []


def test_https_rejected_if_any_resolved_address_is_internal(store, allowed: Path) -> None:
    r, conns, _ = https_resolver(store, allowed, addresses=("93.184.216.34", "10.0.0.1"))
    with pytest.raises(ToolCallError):
        r.resolve("https://mixed.example/a.png")
    assert conns == []


@pytest.mark.parametrize(("response", "code"), [
    (FakeResponse(302, headers={"Location": "https://127.0.0.1/"}), "source_not_allowed"),
    (FakeResponse(404), "image_not_found"),
    (FakeResponse(500), "invalid_argument"),
    (FakeResponse(200, b"x" * 50, {"Content-Length": "50"}), "input_too_large"),
    (FakeResponse(200, b"x" * 50), "input_too_large"),
    (FakeResponse(200, b"<html>not an image</html>"), "invalid_argument"),
])
def test_https_response_problems(store, allowed: Path, response: FakeResponse, code: str) -> None:
    r, conns, _ = https_resolver(store, allowed, response=response,
                                 max_bytes=40 if response.status == 200 and
                                 response._body.getbuffer().nbytes == 50 else 20 * 1024 * 1024)
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://images.example/a.png")
    assert code_of(e) == code and conns[0].closed


def test_https_download_time_limit(store, allowed: Path) -> None:
    ticks = iter([0.0, 0.0, 99.0, 99.0])
    r, _, _ = https_resolver(store, allowed,
                             response=FakeResponse(200, png_bytes() * 3))
    r.fetcher.clock = lambda: next(ticks)
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://images.example/a.png")
    assert "time limit" in e.value.message


def test_https_unresolvable_host_and_transport_errors(store, allowed: Path) -> None:
    def boom(host: str, port: int) -> list[str]:
        raise OSError("no such host")

    r = SourceResolver(store, SourcePolicy(allowed_dirs=(str(allowed),), allow_https=True),
                       HttpsFetcher(resolve=boom))
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://nowhere.example/a.png")
    assert code_of(e) == "invalid_argument"

    class Broken(FakeConnection):
        def getresponse(self):
            raise ConnectionResetError("reset")

    r2 = SourceResolver(store, SourcePolicy(allowed_dirs=(str(allowed),), allow_https=True),
                        HttpsFetcher(resolve=lambda h, p: ["93.184.216.34"],
                                     connect=lambda *a: Broken(FakeResponse())))
    with pytest.raises(ToolCallError) as e:
        r2.resolve("https://images.example:8443/a.png")
    assert code_of(e) == "invalid_argument"


def test_https_with_credentials_is_rejected(store, allowed: Path) -> None:
    r, conns, _ = https_resolver(store, allowed)
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://user:pw@images.example/a.png")
    assert code_of(e) == "source_not_allowed" and conns == []


def test_is_public_address() -> None:
    assert is_public_address("93.184.216.34") and is_public_address("2606:4700::1111")
    assert not is_public_address("not-an-ip")


def test_pinned_connection_connects_to_the_checked_ip(monkeypatch) -> None:
    from nanobanana_mcp_server import sources

    made: list[tuple] = []

    def fake_create_connection(addr, timeout):
        made.append((addr, timeout))
        return SimpleNamespace()

    monkeypatch.setattr(sources.socket, "create_connection", fake_create_connection)
    conn = sources._connect("93.184.216.34", "images.example", 443, 5.0)
    wrapped: list[str] = []
    conn._context = SimpleNamespace(  # type: ignore[attr-defined]
        wrap_socket=lambda sock, server_hostname: wrapped.append(server_hostname) or sock)
    conn.connect()  # type: ignore[attr-defined]
    assert made == [(("93.184.216.34", 443), 5.0)] and wrapped == ["images.example"]


def test_default_resolver_uses_getaddrinfo(monkeypatch) -> None:
    from nanobanana_mcp_server import sources

    monkeypatch.setattr(sources.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("93.184.216.34", 443))])
    assert sources._resolve("images.example", 443) == ["93.184.216.34"]


# --- policy and output_path ---------------------------------------------------------------------


def test_policy_defaults_from_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.chdir(tmp_path)
    policy = SourcePolicy.from_config(ServerConfig(image_output_dir=str(tmp_path / "out")))
    assert policy.local and not policy.allow_https
    assert str(tmp_path / "h") in policy.allowed_dirs
    assert str(tmp_path) in policy.allowed_dirs and str(tmp_path / "out") in policy.allowed_dirs
    explicit = SourcePolicy.from_config(ServerConfig(allowed_dirs=("/a",), image_output_dir="/o",
                                                     profile="remote", allow_https_sources=True))
    assert explicit.allowed_dirs == ("/a", "/o") and not explicit.local and explicit.allow_https


def test_working_directory_root_is_not_a_default(monkeypatch) -> None:
    monkeypatch.chdir("/")
    assert "/" not in default_allowed_dirs()


def test_parse_allowed_dirs() -> None:
    assert parse_allowed_dirs(f"/a{os.pathsep} {os.pathsep}/b ") == ["/a", "/b"]
    assert parse_allowed_dirs(None) == []


def test_output_path_must_be_inside_the_allowed_dirs(tmp_path: Path, allowed: Path) -> None:
    policy = SourcePolicy(allowed_dirs=(str(allowed),))
    policy.check_output_path(str(allowed / "new" / "x.png"))
    for bad in (str(tmp_path / "x.png"), "/etc/x.png", "relative.png"):
        with pytest.raises(ToolCallError) as e:
            policy.check_output_path(bad)
        assert code_of(e) == "source_not_allowed"
    link = allowed / "out"
    link.symlink_to(tmp_path)
    with pytest.raises(ToolCallError):
        policy.check_output_path(str(link / "x.png"))


def test_check_image_bytes_reports_the_mime_type() -> None:
    policy = SourcePolicy()
    assert check_image_bytes(png_bytes(), policy, "x") == "image/png"
