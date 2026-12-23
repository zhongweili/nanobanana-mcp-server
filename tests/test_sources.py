"""Image sources and the path rules (design 3.5, 6.5, 6.6). Nothing here leaves the machine:
HTTPS is exercised with an injected resolver and connection, never a socket."""

from __future__ import annotations

import hashlib
import io
import itertools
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


def set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """``~`` is ``HOME`` on POSIX and ``USERPROFILE`` on Windows."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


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
    set_home(monkeypatch, home)
    r = SourceResolver(store, SourcePolicy(allowed_dirs=(str(home),)))
    assert r.resolve("~/pics/a.png").imported is True


def test_dot_directory_under_home_is_not_allowed(tmp_path: Path, store, monkeypatch) -> None:
    home = tmp_path / "home"
    write_png(home / ".ssh" / "key.png")
    set_home(monkeypatch, home)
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


@pytest.mark.skipif(os.name == "nt", reason="these are POSIX system directories")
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
    # Windows refuses to open a directory at all, so the refusal comes one step earlier.
    assert code_of(e) == ("source_not_allowed" if os.name == "nt" else "invalid_argument")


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


@pytest.mark.parametrize(("limit", "fits"), [
    ({"max_pixels": 10_000}, True), ({"max_pixels": 9_999}, False),
])
def test_a_handle_and_a_path_have_the_same_pixel_limit(
    store, allowed: Path, limit: dict[str, int], fits: bool
) -> None:
    data = png_bytes(size=(100, 100))
    path = allowed / "a.png"
    path.write_bytes(data)
    handle = store.store_bytes(data, kind="generated").image_id
    for source in (handle, str(path)):
        if fits:
            assert resolver(store, allowed, **limit).resolve(source).data == data
            continue
        with pytest.raises(ToolCallError) as e:
            resolver(store, allowed, **limit).resolve(source)
        assert code_of(e) == "input_too_large"
        assert e.value.details.items() >= limit.items()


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
    (r"C:\Users\me\a.png", "path"), ("c:/Users/me/a.png", "path"),
    ("C:a.png", "relative"), (r"sub\a.png", "relative"),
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
    set_home(monkeypatch, tmp_path / "h")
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


# --- R-T-P11-007 R2: IPv6 transition forms (P1-2) -----------------------------------------------


@pytest.mark.parametrize("ip", [
    "64:ff9b::169.254.169.254",       # well-known NAT64 -> cloud metadata
    "64:ff9b::127.0.0.1",             # NAT64 -> loopback
    "64:ff9b::10.0.0.1",              # NAT64 -> private
    "64:ff9b::192.168.1.1",
    "64:ff9b::100.100.100.200",       # NAT64 -> Alibaba metadata
    "::ffff:0:127.0.0.1",             # SIIT -> loopback
    "::ffff:0:169.254.169.254",       # SIIT -> metadata
    "::ffff:169.254.169.254",         # IPv4-mapped -> metadata
    "::127.0.0.1",                    # IPv4-compatible -> loopback
    "::10.0.0.1",                     # IPv4-compatible -> private
    "::",                             # unspecified
    "64:ff9b:1::8.8.8.8",             # local-use NAT64 is refused outright
    "64:ff9b:1:abcd::1",
    "2002:7f00:1::1",                 # 6to4 of 127.0.0.1
    "2002:a9fe:a9fe::1",              # 6to4 of 169.254.169.254
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo is refused
    "2001::1",
    "::5efe:127.0.0.1",               # ISATAP interface id carrying loopback
    "2606:4700::5efe:a9fe:a9fe",      # ISATAP on a global prefix carrying metadata
    "fe80::5efe:8.8.8.8",             # ISATAP on a link-local prefix
])
def test_ipv6_forms_carrying_internal_ipv4_are_not_public(ip: str) -> None:
    assert not is_public_address(ip), ip


@pytest.mark.parametrize("ip", [
    "8.8.8.8", "2606:4700::1111", "2001:4860:4860::8888", "64:ff9b::8.8.8.8",
    "::ffff:8.8.8.8", "::ffff:0:8.8.8.8", "2606:4700::5efe:8.8.8.8",
    "2002:808:808::1",  # 6to4 is judged by its IPv4 (8.8.8.8)
])
def test_public_addresses_still_pass(ip: str) -> None:
    assert is_public_address(ip), ip


@pytest.mark.parametrize("ip", ["64:ff9b::169.254.169.254", "64:ff9b::10.0.0.1",
                                "::ffff:0:127.0.0.1", "2001:0:4136:e378:8000:63bf:3fff:fdd2"])
def test_https_to_nat64_or_siit_internal_is_rejected_before_connecting(
    store, allowed: Path, ip: str
) -> None:
    r, conns, _ = https_resolver(store, allowed, addresses=(ip,))
    with pytest.raises(ToolCallError) as e:
        r.resolve("https://sneaky.example/a.png")
    assert code_of(e) == "source_not_allowed" and conns == []


# --- R-T-P11-007 R2: output_path literal rules (P2-1) ----------------------------------------


@pytest.mark.parametrize("bad", ["relative.png", "./relative.png", "sub/out.png",
                                 "{allowed}/sub/../out.png", "{allowed}/../work/out.png",
                                 "~/../x.png"])
def test_output_path_rejects_relative_and_dotdot_even_inside_cwd(
    allowed: Path, monkeypatch, bad: str
) -> None:
    (allowed / "sub").mkdir()
    monkeypatch.chdir(allowed)
    policy = SourcePolicy(allowed_dirs=(str(allowed),))
    with pytest.raises(ToolCallError) as e:
        policy.check_output_path(bad.format(allowed=allowed))
    assert code_of(e) == "source_not_allowed"


def test_output_path_accepts_absolute_and_tilde_inside_allowed(
    tmp_path: Path, allowed: Path, monkeypatch
) -> None:
    set_home(monkeypatch, allowed)
    monkeypatch.chdir(allowed)
    policy = SourcePolicy(allowed_dirs=(str(allowed),))
    policy.check_output_path(str(allowed / "out.png"))
    policy.check_output_path("~/out.png")
    policy.check_output_path(str(allowed / "a..b.png"))  # '..' inside a name is fine


# --- R-T-P11-007 R2: credentials and ports (P2-2) ---------------------------------------------


@pytest.mark.parametrize("url", ["https://:secret@images.example/a.png",
                                 "https://user@images.example/a.png",
                                 "https://user:secret@images.example/a.png",
                                 "https://@images.example/a.png"])
def test_https_credentials_in_any_form_are_rejected_and_not_echoed(
    store, allowed: Path, url: str
) -> None:
    r, conns, _ = https_resolver(store, allowed)
    with pytest.raises(ToolCallError) as e:
        r.resolve(url)
    assert code_of(e) == "source_not_allowed" and conns == []
    assert "secret" not in str(e.value) and "secret" not in repr(e.value.details)
    assert store.find_by_sha256(hashlib.sha256(png_bytes()).hexdigest()) is None


@pytest.mark.parametrize("url", ["https://images.example:99999/a.png",
                                 "https://images.example:abc/a.png",
                                 "https://images.example:0/a.png",
                                 "https://images.example:-1/a.png"])
def test_https_invalid_port_is_invalid_argument(store, allowed: Path, url: str) -> None:
    r, conns, _ = https_resolver(store, allowed)
    with pytest.raises(ToolCallError) as e:
        r.resolve(url)
    assert code_of(e) == "invalid_argument" and conns == []


def test_https_explicit_valid_port_is_used(store, allowed: Path) -> None:
    r, conns, seen = https_resolver(store, allowed)
    r.resolve("https://images.example:8443/a.png")
    assert seen[0][2] == 8443
    assert conns[0].requests[0][2]["Host"] == "images.example:8443"


# --- R-T-P11-007 R2: socket hygiene (P2-3) --------------------------------------------------------


class RecordingSock:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.closed = False

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def close(self) -> None:
        self.closed = True


def test_tls_handshake_failure_closes_the_tcp_socket(monkeypatch) -> None:
    import ssl

    from nanobanana_mcp_server import sources

    raw = RecordingSock()
    monkeypatch.setattr(sources.socket, "create_connection", lambda addr, timeout: raw)

    def fail(sock, server_hostname):
        raise ssl.SSLError("handshake failed")

    conn = sources._connect("93.184.216.34", "images.example", 443, 5.0)
    conn._context = SimpleNamespace(wrap_socket=fail)  # type: ignore[attr-defined]
    with pytest.raises(ssl.SSLError):
        conn.connect()  # type: ignore[attr-defined]
    assert raw.closed


def test_tls_handshake_success_keeps_the_socket_open(monkeypatch) -> None:
    from nanobanana_mcp_server import sources

    raw = RecordingSock()
    monkeypatch.setattr(sources.socket, "create_connection", lambda addr, timeout: raw)
    conn = sources._connect("93.184.216.34", "images.example", 443, 5.0)
    conn._context = SimpleNamespace(  # type: ignore[attr-defined]
        wrap_socket=lambda sock, server_hostname: sock)
    conn.connect()  # type: ignore[attr-defined]
    assert not raw.closed and conn.sock is raw  # type: ignore[attr-defined]


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class SlowResponse(FakeResponse):
    """Each read advances the fake clock, like a server trickling bytes."""

    def __init__(self, clock: FakeClock, step: float, body: bytes) -> None:
        super().__init__(200, body)
        self.clock, self.step = clock, step

    def read(self, n: int) -> bytes:
        self.clock.now += self.step
        return self._body.read(min(n, 16))


def _socket_fetcher(response: FakeResponse, clock: FakeClock) -> tuple[HttpsFetcher, list]:
    conns: list[FakeConnection] = []

    def connect(ip: str, host: str, port: int, timeout: float) -> FakeConnection:
        conn = FakeConnection(response)
        conn.sock = RecordingSock()  # type: ignore[attr-defined]
        conns.append(conn)
        return conn

    return HttpsFetcher(resolve=lambda h, p: ["93.184.216.34"], connect=connect,
                        clock=clock), conns


def test_socket_timeout_shrinks_to_the_time_left_before_each_read() -> None:
    clock = FakeClock()
    body = png_bytes()
    fetcher, conns = _socket_fetcher(SlowResponse(clock, 1.5, body), clock)
    policy = SourcePolicy(allow_https=True, https_timeout=10.0)
    assert fetcher.fetch("https://images.example/a.png", policy) == body
    timeouts = conns[0].sock.timeouts
    assert timeouts[0] == pytest.approx(10.0)  # before reading the response head
    assert all(b <= a for a, b in itertools.pairwise(timeouts))
    assert timeouts[-1] < 10.0 - 1.5 * 3  # several slow reads later, much less is left
    assert all(0 < t <= 10.0 for t in timeouts)


def test_slow_trickle_stops_at_the_overall_deadline() -> None:
    clock = FakeClock()
    fetcher, conns = _socket_fetcher(SlowResponse(clock, 4.0, png_bytes() * 4), clock)
    policy = SourcePolicy(allow_https=True, https_timeout=10.0)
    with pytest.raises(ToolCallError) as e:
        fetcher.fetch("https://images.example/a.png", policy)
    assert "time limit" in e.value.message and clock.now <= 100.0 + 12.0
    assert conns[0].closed


@pytest.mark.parametrize(("url", "host"), [
    ("https://[2606:4700::1111]/a.png", "[2606:4700::1111]"),
    ("https://[2606:4700::1111]:8443/a.png", "[2606:4700::1111]:8443"),
    ("https://93.184.216.34/a.png", "93.184.216.34"),
])
def test_host_header_brackets_ipv6_literals(store, allowed: Path, url: str, host: str) -> None:
    r, conns, _ = https_resolver(store, allowed, addresses=("2606:4700::1111",))
    r.resolve(url)
    assert conns[0].requests[0][2]["Host"] == host


# --- R-T-P11-007 R2: P3-1 / P3-2 -------------------------------------------------------------------


def test_home_dot_directories_stay_excluded_when_home_is_spelled_in_another_case(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "Home"
    home.mkdir()
    set_home(monkeypatch, home)
    policy = SourcePolicy(allowed_dirs=(str(tmp_path / "HOME"),))
    root = policy._roots[0]
    assert not policy.is_allowed(root / ".ssh" / "key.png")
    assert policy.is_allowed(root / "pics" / "a.png")


def _png_header(width: int, height: int) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_decompression_bomb_is_input_too_large() -> None:
    with pytest.raises(ToolCallError) as e:
        check_image_bytes(_png_header(20000, 20000), SourcePolicy(), "x")
    assert code_of(e) == "input_too_large"
    assert e.value.details.get("max_pixels") == SourcePolicy().max_pixels


# --- R-T-P11-007-L2c P3-1: malformed https address -------------------------------------------


@pytest.mark.parametrize("url", ["https://[bad/a.png", "https://[::1/a.png",
                                 "https://user:secret@[bad/a.png", "HTTPS://[x/secret.png"])
def test_https_malformed_brackets_are_invalid_argument_without_echo(
    store, allowed: Path, url: str
) -> None:
    r, conns, seen = https_resolver(store, allowed)
    with pytest.raises(ToolCallError) as e:
        r.resolve(url)
    assert code_of(e) == "invalid_argument"
    assert conns == [] and seen == []  # no DNS lookup, no connection
    rendered = f"{e.value} {e.value.message} {e.value.details}"
    assert "[" not in rendered and "secret" not in rendered and "bad" not in rendered
