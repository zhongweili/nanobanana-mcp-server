"""Image sources for ``generate_image`` / ``edit_image`` (design 3.5, 6.5, 6.6).

A source is one flat string:

* an image handle ``img_…`` (both profiles);
* a local absolute or ``~`` path (local profile only; design 6.5 rules);
* an ``https://`` address (off by default; ``NANOBANANA_ALLOW_HTTPS_SOURCES``).

Paths and addresses are imported into the store on first use and get an
``image_id``; the same bytes used again reuse the live record. Every failure is
a ``ToolCallError`` with a design 3.8 code (``source_not_allowed``,
``image_not_found``, ``image_expired``, ``input_too_large``,
``invalid_argument``). Nothing here prints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import http.client
import io
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import tempfile
import time
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlsplit

from PIL import Image as PILImage

from .core.exceptions import ToolCallError
from .engine import InputImage
from .store import IMAGE_ID_PREFIX, SVG_MIME, is_svg
from .utils.validation_utils import IMAGE_EXTENSIONS, _system_dir_roots

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from .store import ImageRecord, ImageStore

logger = logging.getLogger(__name__)

LOCAL: Final = "local"
REMOTE: Final = "remote"
# A file or a URL may hold 20 MB, and so may the ``image_id`` of an imported one. An image the
# server itself made may hold 50 MB, so that its large 4K PNGs can be edited; ``upscale_image``
# takes 50 MB from any source (and imports it: hence the rule for imported handles). That is
# about 67 MB of base64: Google's pages give 20 MB or (newer) 100 MB for a whole inline
# request. The pixel limit is the same for every kind of source.
MAX_SOURCE_BYTES: Final = 20 * 1024 * 1024
MAX_HANDLE_BYTES: Final = 50 * 1024 * 1024
MAX_SOURCE_PIXELS: Final = 50_000_000
HTTPS_TIMEOUT_SECONDS: Final = 10.0
# Pillow format name -> MIME type accepted as an input image.
_FORMATS: Final = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp",
                   "GIF": "image/gif"}
# Cloud metadata addresses (most are link-local or private already; listed explicitly).
_METADATA_HOSTS: Final = frozenset(
    {"169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254"}
)


def _fail(code: str, message: str, **details: Any) -> ToolCallError:
    return ToolCallError(code, message, details=details)


# --- policy --------------------------------------------------------------------------


def default_allowed_dirs(storage_root: str | None = None) -> list[str]:
    """Home, the working directory (unless it is ``/``), the temp dir and the storage root."""
    dirs = [str(Path.home()), tempfile.gettempdir()]
    cwd = os.getcwd()
    if os.path.realpath(cwd) != os.path.realpath(os.sep):
        dirs.insert(1, cwd)
    if storage_root:
        dirs.append(storage_root)
    return dirs


def parse_allowed_dirs(value: str | None) -> list[str]:
    """``NANOBANANA_ALLOWED_DIRS``: entries separated by ``os.pathsep``; blanks ignored."""
    return [p.strip() for p in (value or "").split(os.pathsep) if p.strip()]


@dataclass(frozen=True)
class SourcePolicy:
    """Which sources this deployment accepts (built once from ``ServerConfig``)."""

    profile: str = LOCAL
    allowed_dirs: tuple[str, ...] = ()
    allow_https: bool = False
    max_bytes: int = MAX_SOURCE_BYTES  # files, https addresses and what was imported from them
    max_handle_bytes: int = MAX_HANDLE_BYTES  # images the server made
    max_pixels: int = MAX_SOURCE_PIXELS
    https_timeout: float = HTTPS_TIMEOUT_SECONDS
    _roots: tuple[Path, ...] = field(default=(), init=False, repr=False, compare=False)
    _home: Path = field(default=Path("/"), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        roots = []
        for d in self.allowed_dirs:
            try:
                roots.append(Path(os.path.expanduser(d)).resolve())
            except (OSError, RuntimeError, ValueError):
                logger.warning("Ignoring unusable allowed directory %r", d)
        object.__setattr__(self, "_roots", tuple(roots))
        object.__setattr__(self, "_home", Path.home().resolve())

    @classmethod
    def from_config(cls, config: Any) -> SourcePolicy:
        dirs = list(getattr(config, "allowed_dirs", ()) or ())
        if not dirs:
            dirs = default_allowed_dirs(getattr(config, "image_output_dir", None) or None)
        elif getattr(config, "image_output_dir", None):
            dirs.append(config.image_output_dir)
        return cls(
            profile=getattr(config, "profile", LOCAL),
            allowed_dirs=tuple(dirs),
            allow_https=bool(getattr(config, "allow_https_sources", False)),
        )

    @property
    def local(self) -> bool:
        return self.profile == LOCAL

    def is_allowed(self, real: Path) -> bool:
        """``real`` (already resolved) is inside an allowed root, not a system directory,
        and not inside a dot-directory directly under the home directory (unless another
        allowed root that is not home covers it)."""
        text = str(real).casefold()
        for system in _system_dir_roots():
            if text == system or text.startswith(system.rstrip("/") + "/"):
                return False
        for root in self._roots:
            if not real.is_relative_to(root):
                continue
            # Case-insensitive: on macOS ``/Users/ME`` and ``/Users/me`` are one directory.
            if str(root).casefold() == str(self._home).casefold():
                rel = real.relative_to(root).parts
                if rel and rel[0].startswith("."):
                    continue
            return True
        return False

    def check_output_path(self, output_path: str) -> None:
        """Write rule (design 6.5): an absolute or ``~`` path without ``..`` whose real
        target is inside the allowed directories."""
        expanded = os.path.expanduser(output_path)
        if ".." in Path(expanded).parts:
            raise _fail("source_not_allowed", "output_path must not contain '..'.",
                        output_path=output_path)
        if not os.path.isabs(expanded):
            raise _fail("source_not_allowed",
                        "output_path must be an absolute path or one starting with '~'.",
                        output_path=output_path)
        try:
            real = Path(os.path.realpath(expanded))
        except (OSError, ValueError) as e:
            raise _fail("invalid_argument", f"output_path cannot be resolved: {e}") from None
        if not self.is_allowed(real):
            raise _fail(
                "source_not_allowed",
                "output_path is outside the allowed directories (NANOBANANA_ALLOWED_DIRS).",
                output_path=output_path,
            )


# --- classification ------------------------------------------------------------------

# ``C:\x.png`` or ``C:/x.png``. ``C:x.png`` is relative to the drive's current directory.
_WINDOWS_DRIVE_PATH: Final = re.compile(r"[A-Za-z]:[\\/]")


def classify(source: str) -> str:
    """``handle`` | ``https`` | ``path`` | ``relative`` | ``url`` | ``unknown``."""
    s = source.strip()
    lower = s.lower()
    if s.startswith(IMAGE_ID_PREFIX):
        return "handle"
    if lower.startswith("https://"):
        return "https"
    if "://" in s or lower.startswith(("data:", "file:")):
        return "url"
    if s.startswith(("/", "~")) or _WINDOWS_DRIVE_PATH.match(s):
        return "path"
    if "/" in s or "\\" in s or s.startswith(".") or Path(lower).suffix in IMAGE_EXTENSIONS:
        return "relative"
    return "unknown"


def _svg_source(label: str, preview_id: str | None = None, **details: Any) -> ToolCallError:
    """No tool takes an SVG: Gemini reads raster images only."""
    use = (f"Use {preview_id}, its PNG preview, instead." if preview_id
           else "Export it as a PNG first, or use the PNG preview layer_image returned with it.")
    if preview_id:
        details["preview_id"] = preview_id
    return ToolCallError("invalid_argument", f"{label} is an SVG; sources must be PNG, JPEG, WebP "
                         f"or GIF. {use}", details=details)


# --- image checks ---------------------------------------------------------------------


def _check_limits(label: str, policy: SourcePolicy, *, size_bytes: int | None = None,
                  pixels: tuple[int, int] | None = None, made_here: bool = False) -> None:
    """``input_too_large`` over the byte limit (higher for an image the server made) or the pixel limit."""
    max_bytes = policy.max_handle_bytes if made_here else policy.max_bytes
    if size_bytes is not None and size_bytes > max_bytes:
        raise _fail("input_too_large", f"{label} is larger than {max_bytes} bytes.",
                    max_bytes=max_bytes)
    if pixels is not None and pixels[0] * pixels[1] > policy.max_pixels:
        raise _fail("input_too_large", f"{label} has {pixels[0]}x{pixels[1]} pixels; the limit is "
                    f"{policy.max_pixels} pixels.", max_pixels=policy.max_pixels)


def check_image_bytes(data: bytes, policy: SourcePolicy, label: str) -> str:
    """MIME type of ``data`` after Pillow verifies it; size and pixel limits enforced."""
    _check_limits(label, policy, size_bytes=len(data))
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            fmt = im.format or ""
            _check_limits(label, policy, pixels=im.size)
            im.verify()
    except ToolCallError:
        raise
    except PILImage.DecompressionBombError:
        raise _fail("input_too_large", f"{label} has too many pixels; the limit is "
                    f"{policy.max_pixels} pixels.", max_pixels=policy.max_pixels) from None
    except Exception:
        if is_svg(data):
            raise _svg_source(label) from None
        raise _fail("invalid_argument", f"{label} is not a readable image.") from None
    mime = _FORMATS.get(fmt)
    if mime is None:
        raise _fail("invalid_argument",
                    f"{label} is a {fmt or 'unknown'} image; use PNG, JPEG, WebP or GIF.")
    return mime


def _read_local(source: str, policy: SourcePolicy) -> tuple[bytes, Path]:
    """Design 6.5 read rules: no ``..``; realpath inside the allowed dirs; a regular
    image file within the size limit, opened without following a last-moment symlink."""
    expanded = os.path.expanduser(source.strip())
    if ".." in Path(expanded).parts:
        raise _fail("source_not_allowed", "Paths containing '..' are not accepted.",
                    source=source)
    if not os.path.isabs(expanded):
        raise _fail("source_not_allowed", "Use an absolute path or one starting with '~'.",
                    source=source)
    try:
        real = Path(os.path.realpath(expanded))
    except (OSError, ValueError):
        raise _fail("invalid_argument", "The path cannot be resolved.", source=source) from None
    if not policy.is_allowed(real):
        raise _fail(
            "source_not_allowed",
            "The file is outside the allowed directories (NANOBANANA_ALLOWED_DIRS); "
            "symbolic links are followed before this check.",
            source=source,
        )
    allowed = ", ".join(sorted(IMAGE_EXTENSIONS))
    if Path(expanded).suffix.lower() == ".svg":
        raise _svg_source("The file", source=source)
    if (Path(expanded).suffix.lower() not in IMAGE_EXTENSIONS
            or real.suffix.lower() not in IMAGE_EXTENSIONS):
        raise _fail("invalid_argument", f"Not an image file name ({allowed}).", source=source)
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise _fail("image_not_found", "No such file.", source=source) from None
    except OSError:
        raise _fail("source_not_allowed", "The file cannot be opened.", source=source) from None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise _fail("invalid_argument", "Not a regular file.", source=source)
    with os.fdopen(fd, "rb") as f:
        if st.st_size > policy.max_bytes:
            raise _fail("input_too_large", f"The file is larger than {policy.max_bytes} bytes.",
                        source=source, max_bytes=policy.max_bytes)
        data = f.read(policy.max_bytes + 1)
    return data, real


# --- HTTPS ---------------------------------------------------------------------------------


class _Connection(Protocol):
    def request(self, method: str, url: str, *, headers: dict[str, str]) -> None: ...
    def getresponse(self) -> Any: ...
    def close(self) -> None: ...


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to an already-checked IP; TLS still verifies the original host name."""

    def __init__(self, ip: str, host: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]
        except BaseException:
            sock.close()  # a failed handshake must not leak the TCP socket
            raise


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _connect(ip: str, host: str, port: int, timeout: float) -> _Connection:
    return _PinnedHTTPSConnection(ip, host, port, timeout)


# IPv6 prefixes whose low 32 bits carry an IPv4 address that the network may reach:
# RFC 6052 well-known NAT64, RFC 2765 SIIT (``::ffff:0:a.b.c.d``) and the deprecated
# IPv4-compatible form (``::a.b.c.d``). The embedded IPv4 decides.
_EMBEDS_IPV4_LOW32: Final = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("::ffff:0:0:0/96"),
    ipaddress.IPv6Network("::/96"),
)
# IPv6 transition prefixes refused outright: RFC 8215 local-use NAT64 (the IPv4 sits
# at a prefix-length-dependent offset) and Teredo (the client address is obfuscated).
_REFUSED_V6: Final = (
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("2001::/32"),
)
_ISATAP_IIDS: Final = frozenset({0x00005EFE, 0x02005EFE})


def is_public_address(ip_text: str) -> bool:
    """Only globally routable unicast addresses; no loopback, private, link-local,
    multicast, reserved or cloud metadata addresses. IPv6 forms that carry an IPv4
    address (mapped, NAT64, SIIT, IPv4-compatible, 6to4) are judged by that IPv4
    address, ISATAP by both; local-use NAT64 and Teredo are refused."""
    try:
        ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _REFUSED_V6):
            return False
        low32 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.ipv4_mapped is not None:
            return _is_public(ip.ipv4_mapped)
        if any(ip in net for net in _EMBEDS_IPV4_LOW32):
            return _is_public(low32)
        if ip.sixtofour is not None:
            return _is_public(ip.sixtofour)
        if (int(ip) >> 32) & 0xFFFFFFFF in _ISATAP_IIDS:
            return _is_public(ip) and _is_public(low32)
    return _is_public(ip)


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if str(ip) in _METADATA_HOSTS:
        return False
    return bool(ip.is_global) and not ip.is_multicast


@dataclass
class HttpsFetcher:
    """GET one image over HTTPS with SSRF guards (design 6.6)."""

    resolve: Callable[[str, int], Sequence[str]] = _resolve
    connect: Callable[[str, str, int, float], _Connection] = _connect
    clock: Callable[[], float] = time.monotonic

    def fetch(self, url: str, policy: SourcePolicy) -> bytes:
        try:
            parts = urlsplit(url.strip())
            hostname = parts.hostname
        except ValueError:
            # e.g. an unclosed IPv6 bracket ("https://[bad/a.png"); never echo the address.
            raise _fail("invalid_argument", "The https:// address is malformed.") from None
        if (parts.scheme.lower() != "https" or not hostname
                or parts.username is not None or parts.password is not None
                or "@" in parts.netloc):
            # Never echo the address: it may carry a secret.
            raise _fail("source_not_allowed", "Only plain https:// addresses (no user name "
                        "or password) are accepted.")
        host: str = hostname
        try:
            explicit_port = parts.port
        except ValueError:
            explicit_port = -1
        if explicit_port is not None and not 1 <= explicit_port <= 65535:
            raise _fail("invalid_argument", "The https address has an invalid port.", host=host)
        port = explicit_port or 443
        try:
            addresses = list(self.resolve(host, port))
        except (OSError, UnicodeError):
            raise _fail("invalid_argument", "The host name does not resolve.", host=host) from None
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise _fail("source_not_allowed",
                        "The address resolves to a loopback, private, link-local or "
                        "metadata address.", host=host)
        target = parts.path or "/"
        if parts.query:
            target += f"?{parts.query}"
        host_header = f"[{host}]" if ":" in host else host
        if port != 443:
            host_header += f":{port}"
        deadline = self.clock() + policy.https_timeout
        conn = self.connect(addresses[0], host, port, policy.https_timeout)
        try:
            conn.request("GET", target, headers={
                "Host": host_header,
                "User-Agent": "nanobanana-mcp-server",
                "Accept": "image/*",
            })
            self._shrink_timeout(conn, deadline, policy)
            resp = conn.getresponse()
            status = int(resp.status)
            if 300 <= status < 400:
                raise _fail("source_not_allowed", "Redirects are not followed.", status=status)
            if status == 404:
                raise _fail("image_not_found", "The server answered 404.", status=status)
            if status != 200:
                raise _fail("invalid_argument", f"The server answered {status}.", status=status)
            length = resp.getheader("Content-Length")
            if length and length.isdigit() and int(length) > policy.max_bytes:
                raise _fail("input_too_large", f"The image is larger than {policy.max_bytes} bytes.",
                            max_bytes=policy.max_bytes)
            chunks: list[bytes] = []
            total = 0
            while True:
                self._shrink_timeout(conn, deadline, policy)
                chunk = resp.read(min(1 << 16, policy.max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > policy.max_bytes:
                    raise _fail("input_too_large",
                                f"The image is larger than {policy.max_bytes} bytes.",
                                max_bytes=policy.max_bytes)
            return b"".join(chunks)
        except ToolCallError:
            raise
        except (OSError, http.client.HTTPException):
            raise _fail("invalid_argument", "The image could not be downloaded.", host=host) from None
        finally:
            conn.close()

    def _shrink_timeout(self, conn: _Connection, deadline: float, policy: SourcePolicy) -> None:
        """Fail once the overall time limit has passed; otherwise let the next socket
        operation wait no longer than the time that is left."""
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise _fail("input_too_large", "Download exceeded the time limit.",
                        timeout_s=policy.https_timeout)
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)


# --- resolver ----------------------------------------------------------------------------


@dataclass
class ResolvedSource:
    source: str
    data: bytes
    mime_type: str
    record: ImageRecord | None
    imported: bool

    @property
    def image_id(self) -> str | None:
        return self.record.image_id if self.record else None

    def input_image(self) -> InputImage:
        return InputImage(data=self.data, mime_type=self.mime_type)

    def as_dict(self, *, show_source: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"image_id": self.image_id, "imported": self.imported}
        if show_source:
            out["source"] = self.source
        return out


class SourceResolver:
    """Turn source strings into image bytes plus a handle (blocking; run in a thread)."""

    def __init__(self, store: ImageStore | None, policy: SourcePolicy,
                 fetcher: HttpsFetcher | None = None) -> None:
        self.store = store
        self.policy = policy
        self.fetcher = fetcher or HttpsFetcher()

    def resolve_all(self, sources: Iterable[str], role: str) -> list[ResolvedSource]:
        return [self.resolve(s, f"{role} {i}") for i, s in enumerate(sources, start=1)]

    def resolve(self, source: str, label: str = "image") -> ResolvedSource:
        if not isinstance(source, str) or not source.strip():
            raise _fail("invalid_argument", f"{label}: empty image source.")
        kind = classify(source)
        if kind == "handle":
            return self._from_handle(source.strip(), label)
        if kind == "https":
            if not self.policy.allow_https:
                raise _fail("source_not_allowed",
                            f"{label}: https sources are disabled on this server "
                            "(NANOBANANA_ALLOW_HTTPS_SOURCES).")
            data = self.fetcher.fetch(source, self.policy)
            return self._import(source, data, label, origin="https")
        if kind in ("path", "relative"):
            if not self.policy.local:
                raise _fail("source_not_allowed",
                            f"{label}: this server only accepts image_id handles"
                            + (" and https addresses." if self.policy.allow_https else "."))
            if kind == "relative":
                raise _fail("source_not_allowed",
                            f"{label}: relative locations are not accepted; use an absolute "
                            "path or one starting with '~'.", source=source)
            data, real = _read_local(source, self.policy)
            return self._import(source, data, label, origin="file", real=real)
        if kind == "url":
            raise _fail("source_not_allowed", f"{label}: only https:// addresses are accepted.")
        accepted = "an image_id (img_…)" + (", an absolute or ~ path" if self.policy.local else "")
        raise _fail("invalid_argument", f"{label}: expected {accepted} or an https:// address.")

    def _from_handle(self, image_id: str, label: str) -> ResolvedSource:
        store = self.store
        rec = store.get(image_id) if store is not None else None
        if rec is None:
            raw = None
            if store is not None:
                try:
                    raw = store.state.get_image(image_id)
                except Exception:
                    raw = None
            if raw is not None and raw.expires_at is not None:
                raise _fail("image_expired",
                            f"{label}: {image_id} has expired. Generate it again or use "
                            "another handle.", image_id=image_id, expired_at=raw.expires_at)
            raise _fail("image_not_found", f"{label}: no image with handle {image_id}.",
                        image_id=image_id)
        if rec.mime_type == SVG_MIME:
            preview_id = str((rec.params or {}).get("preview_id") or "")
            live = store is not None and store.get(preview_id) is not None
            raise _svg_source(f"{label}: {image_id}", preview_id if live else None,
                              image_id=image_id)
        _check_limits(label, self.policy, made_here=rec.kind in ("generated", "edited"),
                      size_bytes=rec.size_bytes,
                      pixels=(rec.width, rec.height) if rec.width and rec.height else None)
        found = store.read_image(image_id) if store is not None else None
        if found is None:
            raise _fail("image_not_found", f"{label}: the file behind {image_id} is missing.",
                        image_id=image_id)
        data, mime = found
        return ResolvedSource(image_id, data, mime, rec, imported=False)

    def _import(self, source: str, data: bytes, label: str, *, origin: str,
                real: Path | None = None) -> ResolvedSource:
        mime = check_image_bytes(data, self.policy, label)
        store = self.store
        if store is None:
            return ResolvedSource(source, data, mime, None, imported=False)
        digest = hashlib.sha256(data).hexdigest()
        rec = store.find_by_sha256(digest)
        if rec is not None:
            return ResolvedSource(source, data, mime, rec, imported=False)
        params: dict[str, Any] = {"imported_from": origin}
        if origin == "file" and real is not None:
            params["source_path"] = str(real)
        elif origin == "https":
            params["source_url"] = source.strip()
        rec = store.store_bytes(data, kind="imported", mime_type=mime, params=params)
        logger.info("Imported %s source as %s", origin, rec.image_id)
        return ResolvedSource(source, data, mime, rec, imported=True)
