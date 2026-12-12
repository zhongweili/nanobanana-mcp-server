"""Image state and blob storage: opaque handles, SQLite metadata, local files.

Layout under the storage root (``IMAGE_OUTPUT_DIR``)::

    2026-11-30/183301-a-banana-on-a-desk-7K3M9Q.png   # originals, human-browsable
    .nanobanana/state.db                              # SQLite, WAL
    .nanobanana/thumbs/img_….jpg                      # 512px JPEG thumbnails
    .nanobanana/tmp/                                  # atomic-write staging

``StateStore`` owns the metadata, ``BlobStore`` owns bytes on disk, and
``ImageStore`` combines the two. Nothing here writes to stdout: logs go through
``logging`` (stderr), because STDIO's stdout carries JSON-RPC only.

Deletion is deliberately narrow. Expiry removes rows whose ``expires_at`` has
passed and their files; the startup scan removes rows whose file is gone and
orphans inside ``.nanobanana/`` only. A file is removed only by walking from
the root without following any symlink, and ``state.db`` never. Every storage
key is root-relative: files outside the root (legacy 0.4.x files elsewhere,
``output_path`` copies) never get a row, so they are never read or deleted.

``delete_images`` (the tool of the same name) deletes by handle or age only:
rows of the caller's owner, files this service wrote (generated and edited
images, managed copies of imported sources), through the same no-follow walk,
never anything inside ``.nanobanana/`` other than the row's own thumbnail.
0.4.x files given a handle by the migration keep their file (design 4.7).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import io
import json
import logging
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import stat
import threading
import time
from typing import TYPE_CHECKING, Any, Final

from PIL import Image as PILImage

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

logger = logging.getLogger(__name__)

# --- handles -------------------------------------------------------------------

IMAGE_ID_PREFIX: Final = "img_"
IMAGE_URI_PREFIX: Final = "nanobanana://images/"
CROCKFORD_ALPHABET: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_IMAGE_ID_RE: Final = re.compile(r"^img_[0-9A-HJKMNP-TV-Z]{26}$")


def new_image_id() -> str:
    """Return a fresh handle: ``img_`` + 26 Crockford base32 chars of 128 random bits.

    The ID carries no information about the image (no content hash), so knowing an
    image does not let anyone derive its handle.
    """
    n = secrets.randbits(128)
    chars = []
    for _ in range(26):
        chars.append(CROCKFORD_ALPHABET[n & 31])
        n >>= 5
    return IMAGE_ID_PREFIX + "".join(reversed(chars))


def is_valid_image_id(value: object) -> bool:
    """True only for the canonical form produced by ``new_image_id``."""
    return isinstance(value, str) and _IMAGE_ID_RE.fullmatch(value) is not None


def image_uri(image_id: str) -> str:
    return f"{IMAGE_URI_PREFIX}{image_id}"


# --- configuration ---------------------------------------------------------------

STATE_DIRNAME: Final = ".nanobanana"
THUMB_LONG_EDGE: Final = 512
THUMB_TARGET_BYTES: Final = 80 * 1024
PURGE_INTERVAL_SECONDS: Final = 3600
# A .part younger than this may belong to another process still writing it.
TMP_GRACE_SECONDS: Final = 600
LEGACY_IMPORT_MARKER: Final = "legacy_import_v1"
SCHEMA_VERSION: Final = "1"
LOCAL_OWNER: Final = "local"


def retention_days_from_env(environ: dict[str, str] | None = None) -> int | None:
    """``NANOBANANA_RETENTION_DAYS``: unset, empty or ``0`` means images never expire.

    Anything that is not a non-negative integer is ignored with a warning, falling
    back to "never expire" (the safe choice: nothing gets deleted).
    """
    env = os.environ if environ is None else environ
    raw = env.get("NANOBANANA_RETENTION_DAYS", "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        logger.warning("Ignoring NANOBANANA_RETENTION_DAYS=%r: not an integer", raw)
        return None
    if days < 0:
        logger.warning("Ignoring NANOBANANA_RETENTION_DAYS=%r: negative", raw)
        return None
    return days or None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def format_ts(dt: datetime) -> str:
    """Fixed-width UTC timestamp, so SQL string comparison is chronological."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# --- records ---------------------------------------------------------------------


@dataclass
class ImageRecord:
    image_id: str
    owner: str
    kind: str  # generated | edited | imported
    storage_key: str  # always a path relative to the storage root
    sha256: str
    mime_type: str
    created_at: str
    thumb_key: str | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    parent_ids: list[str] = field(default_factory=list)
    prompt: str | None = None
    params: dict[str, Any] | None = None
    model_id: str | None = None
    est_cost_usd: float | None = None
    expires_at: str | None = None
    gemini_file: str | None = None
    gemini_file_expires_at: str | None = None

    @property
    def uri(self) -> str:
        return image_uri(self.image_id)

    def is_expired(self, now: datetime) -> bool:
        """Expired once ``now`` reaches ``expires_at`` (the boundary itself counts)."""
        return self.expires_at is not None and self.expires_at <= format_ts(now)


_COLUMNS: Final = (
    "image_id",
    "owner",
    "kind",
    "storage_key",
    "thumb_key",
    "sha256",
    "mime_type",
    "width",
    "height",
    "size_bytes",
    "parent_ids",
    "prompt",
    "params",
    "model_id",
    "est_cost_usd",
    "created_at",
    "expires_at",
    "gemini_file",
    "gemini_file_expires_at",
)

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS images (
  image_id      TEXT PRIMARY KEY,
  owner         TEXT NOT NULL,
  kind          TEXT NOT NULL,
  storage_key   TEXT NOT NULL,
  thumb_key     TEXT,
  sha256        TEXT NOT NULL,
  mime_type     TEXT NOT NULL,
  width INTEGER, height INTEGER, size_bytes INTEGER,
  parent_ids    TEXT NOT NULL DEFAULT '[]',
  prompt        TEXT,
  params        TEXT,
  model_id      TEXT,
  est_cost_usd  REAL,
  created_at    TEXT NOT NULL,
  expires_at    TEXT,
  gemini_file   TEXT, gemini_file_expires_at TEXT
);
CREATE INDEX IF NOT EXISTS images_owner_created ON images(owner, created_at DESC);
CREATE INDEX IF NOT EXISTS images_expires ON images(expires_at);
CREATE INDEX IF NOT EXISTS images_storage_key ON images(storage_key);
CREATE INDEX IF NOT EXISTS images_sha256 ON images(sha256);

CREATE TABLE IF NOT EXISTS spend_ledger (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, owner TEXT NOT NULL,
  model_id TEXT NOT NULL, images INTEGER NOT NULL, est_usd REAL NOT NULL, tool TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spend_owner_ts ON spend_ledger(owner, ts);

CREATE TABLE IF NOT EXISTS model_status (
  model_id TEXT PRIMARY KEY, status TEXT NOT NULL,
  source TEXT NOT NULL, checked_at TEXT NOT NULL, detail TEXT
);

CREATE TABLE IF NOT EXISTS store_meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
"""


def _record_to_row(rec: ImageRecord) -> tuple[Any, ...]:
    values = {
        **rec.__dict__,
        "parent_ids": json.dumps(rec.parent_ids),
        "params": json.dumps(rec.params) if rec.params is not None else None,
    }
    return tuple(values[c] for c in _COLUMNS)


def _row_to_record(row: sqlite3.Row) -> ImageRecord:
    data = dict(row)
    data["parent_ids"] = json.loads(data["parent_ids"] or "[]")
    data["params"] = json.loads(data["params"]) if data["params"] else None
    return ImageRecord(**data)


# --- StateStore ------------------------------------------------------------------


class StateStore:
    """SQLite metadata (WAL). One connection guarded by a lock; safe across threads."""

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def journal_mode(self) -> str:
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    # transactions --------------------------------------------------------------

    def begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self._conn.execute("COMMIT")

    def rollback(self) -> None:
        self._conn.execute("ROLLBACK")

    # images --------------------------------------------------------------------

    def insert_image(self, rec: ImageRecord) -> None:
        placeholders = ", ".join("?" for _ in _COLUMNS)
        with self._lock:
            self._conn.execute(
                f"INSERT INTO images ({', '.join(_COLUMNS)}) VALUES ({placeholders})",  # noqa: S608 (constant column names)
                _record_to_row(rec),
            )

    def get_image(self, image_id: str) -> ImageRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM images WHERE image_id = ?", (image_id,)
            ).fetchone()
        return _row_to_record(row) if row else None

    def images_by_sha256(self, sha256: str, owner: str) -> list[ImageRecord]:
        """Records holding these bytes for ``owner``, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM images WHERE sha256 = ? AND owner = ? ORDER BY created_at DESC",
                (sha256, owner),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def delete_image(self, image_id: str) -> bool:
        """Delete one row; False if no row had this ID (already deleted elsewhere)."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM images WHERE image_id = ?", (image_id,))
        return cur.rowcount > 0

    def set_thumb_key(self, image_id: str, thumb_key: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE images SET thumb_key = ? WHERE image_id = ?", (thumb_key, image_id)
            )

    def all_images(self) -> list[ImageRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM images").fetchall()
        return [_row_to_record(r) for r in rows]

    def expired_images(self, now: datetime) -> list[ImageRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM images WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (format_ts(now),),
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def count_other_refs(
        self, storage_key: str, image_id: str, *, exclude: Iterable[str] = ()
    ) -> int:
        """Rows other than ``image_id`` (and ``exclude``) that still point at ``storage_key``."""
        skip = {image_id, *exclude}
        with self._lock:
            rows = self._conn.execute(
                "SELECT image_id FROM images WHERE storage_key = ?", (storage_key,)
            ).fetchall()
        return sum(1 for row in rows if row[0] not in skip)

    def has_storage_key(self, storage_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM images WHERE storage_key = ? LIMIT 1", (storage_key,)
            ).fetchone()
        return row is not None

    def page_images(
        self,
        owner: str,
        now: datetime,
        *,
        kind: str | None = None,
        after: tuple[str, str] | None = None,
        limit: int = 20,
    ) -> list[ImageRecord]:
        """Live rows of ``owner``, newest first (``created_at``, then ``image_id``).

        ``after`` is the (created_at, image_id) of the last row of the previous page.
        """
        sql = "SELECT * FROM images WHERE owner = ? AND (expires_at IS NULL OR expires_at > ?)"
        params: list[Any] = [owner, format_ts(now)]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if after is not None:
            sql += " AND (created_at < ? OR (created_at = ? AND image_id < ?))"
            params.extend([after[0], after[0], after[1]])
        sql += " ORDER BY created_at DESC, image_id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_record(r) for r in rows]

    def usage(self, owner: str, now: datetime, *, kind: str | None = None) -> tuple[int, int]:
        """(count, total size_bytes) of the live rows of ``owner``."""
        sql = (
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM images "
            "WHERE owner = ? AND (expires_at IS NULL OR expires_at > ?)"
        )
        params: list[Any] = [owner, format_ts(now)]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return int(row[0]), int(row[1])

    def images_created_before(self, owner: str, cutoff: str, now: datetime) -> list[ImageRecord]:
        """Live rows of ``owner`` created strictly before ``cutoff``, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM images WHERE owner = ? AND created_at < ? "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "ORDER BY created_at DESC, image_id DESC",
                (owner, cutoff, format_ts(now)),
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def thumb_keys(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT thumb_key FROM images WHERE thumb_key IS NOT NULL"
            ).fetchall()
        return {r[0] for r in rows}

    # store_meta ----------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM store_meta WHERE key = ?", (key,)
            ).fetchone()
        return str(row[0]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO store_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # spend_ledger (design 6.4; read and written through budget.SpendLedger) -----

    def spend_total(self, since: str, owner: str | None = None) -> float:
        """Estimated USD booked at or after ``since`` (UTC ts), for ``owner`` or everyone."""
        sql = "SELECT COALESCE(SUM(est_usd), 0) FROM spend_ledger WHERE ts >= ?"
        params: list[Any] = [since]
        if owner is not None:
            sql += " AND owner = ?"
            params.append(owner)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return float(row[0])

    def reserve_spend(
        self,
        *,
        ts: str,
        owner: str,
        model_id: str,
        images: int,
        est_usd: float,
        tool: str,
        checks: list[tuple[str | None, str, float]],
    ) -> tuple[int | None, tuple[int, float] | None]:
        """Book ``est_usd`` unless it would pass a cap, in one ``BEGIN IMMEDIATE`` transaction.

        ``checks`` are ``(owner or None for everyone, window start, cap)``. Returns
        ``(row id, None)`` when booked, or ``(None, (index of the cap, spent))``.
        The write lock is taken before the sums are read, so two processes (or
        threads) can never both pass the same remaining amount.
        """
        with self._lock:
            self.begin_immediate()
            try:
                for index, (who, since, cap) in enumerate(checks):
                    sql = "SELECT COALESCE(SUM(est_usd), 0) FROM spend_ledger WHERE ts >= ?"
                    params: list[Any] = [since]
                    if who is not None:
                        sql += " AND owner = ?"
                        params.append(who)
                    spent = float(self._conn.execute(sql, params).fetchone()[0])
                    if spent + est_usd > cap + 1e-9:
                        self.rollback()
                        return None, (index, spent)
                cur = self._conn.execute(
                    "INSERT INTO spend_ledger(ts, owner, model_id, images, est_usd, tool) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, owner, model_id, images, est_usd, tool),
                )
                self.commit()
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self.rollback()
                raise
        return int(cur.lastrowid or 0), None

    def update_spend(self, entry_id: int, *, images: int, est_usd: float,
                     model_id: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE spend_ledger SET images = ?, est_usd = ?, "
                "model_id = COALESCE(?, model_id) WHERE id = ?",
                (images, est_usd, model_id, entry_id),
            )

    def delete_spend(self, entry_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM spend_ledger WHERE id = ?", (entry_id,))

    # model_status (design 7.3; read and written through models.ModelStatusBook) --

    def get_model_status(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT model_id, status, source, checked_at, detail FROM model_status "
                "WHERE model_id = ?",
                (model_id,),
            ).fetchone()
        return dict(row) if row else None

    def set_model_status(
        self,
        model_id: str,
        status: str,
        source: str,
        checked_at: str,
        detail: str | None,
        *,
        keep_source: str | None = None,
    ) -> None:
        """Upsert one row; with ``keep_source``, an existing row from that source is kept."""
        guard = " WHERE model_status.source != ?" if keep_source else ""
        params: tuple[Any, ...] = (model_id, status, source, checked_at, detail)
        with self._lock:
            self._conn.execute(
                "INSERT INTO model_status(model_id, status, source, checked_at, detail) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET "
                "status = excluded.status, source = excluded.source, "
                "checked_at = excluded.checked_at, detail = excluded.detail" + guard,
                (*params, keep_source) if keep_source else params,
            )


# --- BlobStore -------------------------------------------------------------------


class PathEscapeError(ValueError):
    """A storage key resolved outside the storage root (``..`` or a symlink)."""


def _is_state_db(parts: tuple[str, ...]) -> bool:
    """``.nanobanana/state.db*`` in any letter case (case-insensitive filesystems)."""
    return (
        len(parts) == 2
        and parts[0].casefold() == STATE_DIRNAME.casefold()
        and parts[1].casefold().startswith("state.db")
    )


class BlobStore:
    """Files under one root directory, written atomically, deleted only inside the root.

    Every key is root-relative (design 4.3). Absolute keys, ``..`` and symlinks
    that leave the root are refused for reads, writes and deletes alike.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).expanduser().resolve()
        self.state_dir = self.root / STATE_DIRNAME
        self.thumbs_dir = self.state_dir / "thumbs"
        self.tmp_dir = self.state_dir / "tmp"
        for d in (self.root, self.state_dir, self.thumbs_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)

    # key <-> path --------------------------------------------------------------

    def key_for(self, path: str | os.PathLike[str]) -> str:
        """Root-relative POSIX key for a file; ``PathEscapeError`` if its real path is outside."""
        real = Path(path).expanduser().resolve()
        if not real.is_relative_to(self.root) or real == self.root:
            raise PathEscapeError("file is outside the storage root")
        return real.relative_to(self.root).as_posix()

    def resolve_inside(self, key: str) -> Path:
        """Real path of a root-relative key; raises ``PathEscapeError`` if it leaves the root.

        ``resolve()`` follows every symlink, so a link inside the root that points
        outside it is rejected here, and so is any absolute key.
        """
        if Path(key).is_absolute():
            raise PathEscapeError(f"storage key is not root-relative: {key!r}")
        real = (self.root / key).resolve()
        if not real.is_relative_to(self.root):
            raise PathEscapeError(f"storage key escapes the storage root: {key!r}")
        return real

    def resolve_thumb(self, key: str) -> Path:
        """Real path of a thumbnail key; it must resolve to a file name in ``thumbs_dir``."""
        real = self.resolve_inside(key)
        if real.parent != self.thumbs_dir:
            raise PathEscapeError(f"thumbnail key is outside the thumbnail directory: {key!r}")
        return real

    def path_for_read(self, key: str) -> Path:
        """Real path to read; always inside the root."""
        return self.resolve_inside(key)

    def exists(self, key: str) -> bool:
        try:
            return self.path_for_read(key).is_file()
        except (PathEscapeError, OSError):
            return False

    def read_bytes(self, key: str) -> bytes:
        return self.path_for_read(key).read_bytes()

    def thumb_exists(self, key: str) -> bool:
        try:
            return self.resolve_thumb(key).is_file()
        except (PathEscapeError, OSError):
            return False

    def read_thumb(self, key: str) -> bytes:
        return self.resolve_thumb(key).read_bytes()

    # writes --------------------------------------------------------------------

    def write_bytes(self, key: str, data: bytes) -> Path:
        """Atomically write ``data`` at root-relative ``key``: temp file, fsync, ``os.replace``."""
        target = self.resolve_inside(key)
        # Case-insensitive: on APFS/NTFS ".NANOBANANA" is the state directory too.
        if str(target).casefold() in (
            str(self.root).casefold(),
            str(self.state_dir).casefold(),
        ):
            raise PathEscapeError(f"storage key names a directory, not a file: {key!r}")
        if _is_state_db(target.relative_to(self.root).parts):
            raise PathEscapeError(f"storage key names the store database: {key!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.tmp_dir / f"{secrets.token_hex(8)}.part"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return target

    def delete(self, key: str | None) -> bool:
        """Delete a root-relative regular file. Refuses absolute keys, escapes, symlinks.

        The walk opens each parent directory from the root with ``O_NOFOLLOW`` and
        unlinks relative to the last one, so neither a symlinked component nor a
        swap between check and unlink can redirect the delete. ``state.db*`` is
        never deleted. Returns True only if a file was removed; refusals are
        logged, never raised.
        """
        return self.remove(key) is not None

    def delete_thumb(self, key: str | None) -> bool:
        """Delete a thumbnail; only a file directly in ``.nanobanana/thumbs/`` qualifies."""
        return self.remove_thumb(key) is not None

    def remove(self, key: str | None, *, dry_run: bool = False) -> int | None:
        """Like ``delete`` but returns the bytes freed (None if nothing was removed).

        With ``dry_run`` nothing is unlinked: the same checks run and the size of
        the file that would be removed is returned.
        """
        parts = self._plain_parts(key)
        if parts is None or key is None:
            return None
        return self._unlink_nofollow(parts, key, unlink=not dry_run)

    def remove_thumb(self, key: str | None, *, dry_run: bool = False) -> int | None:
        """``remove`` for a thumbnail key (a file directly in ``.nanobanana/thumbs/``)."""
        if not key:
            return None
        parts = PurePosixPath(key).parts
        if len(parts) != 3 or parts[:2] != (STATE_DIRNAME, "thumbs"):
            logger.warning("Not deleting %r: not a thumbnail key", key)
            return None
        return self.remove(key, dry_run=dry_run)

    def _plain_parts(self, key: str | None) -> tuple[str, ...] | None:
        """The parts of a deletable root-relative key, or None (logged) if it is refused."""
        if not key:
            return None
        parts = PurePosixPath(key).parts
        if (
            Path(key).is_absolute()
            or not parts
            or any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts)
        ):
            logger.info("Not deleting %r: not a plain root-relative key", key)
            return None
        if _is_state_db(parts):
            logger.warning("Not deleting %r: store database", key)
            return None
        return parts

    def _unlink_nofollow(self, parts: tuple[str, ...], key: str, *, unlink: bool = True) -> int | None:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fds: list[int] = []
        try:
            fd = os.open(self.root, dir_flags)
            fds.append(fd)
            for part in parts[:-1]:
                fd = os.open(part, dir_flags, dir_fd=fd)
                fds.append(fd)
            st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                logger.warning("Not deleting %r: not a regular file", key)
                return None
            if unlink:
                os.unlink(parts[-1], dir_fd=fd)
            return int(st.st_size)
        except FileNotFoundError:
            return None
        except OSError as e:  # ELOOP / ENOTDIR: a symlinked or non-directory component
            logger.warning("Not deleting %r: %s", key, e)
            return None
        finally:
            for opened in reversed(fds):
                os.close(opened)


# --- ImageStore ------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _probe_image(path: Path) -> tuple[str, int, int] | None:
    """(mime, width, height) from the bytes, or None if Pillow cannot read it."""
    try:
        with PILImage.open(path) as im:
            mime = PILImage.MIME.get(im.format or "", "")
            width, height = im.size
    except Exception:
        return None
    if not mime:
        guessed, _ = mimetypes.guess_type(str(path))
        mime = guessed or "application/octet-stream"
    return mime, width, height


SVG_MIME: Final = "image/svg+xml"
# The root element, after an optional XML declaration, comments and doctype.
_SVG_START_RE: Final = re.compile(
    rb"\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*|<!DOCTYPE[^>]*>\s*)*<(?:[A-Za-z]+:)?svg[\s/>]",
    re.DOTALL | re.IGNORECASE,
)


def is_svg(data: bytes) -> bool:
    """Whether ``data`` starts like an SVG document (which Pillow cannot open)."""
    return _SVG_START_RE.match(data[:4096].removeprefix(b"\xef\xbb\xbf")) is not None


_EXT_FOR_MIME: Final = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/mpo": ".jpg",  # a JPEG carrying extra frames
    SVG_MIME: ".svg",
}


def extension_for_mime(mime: str) -> str:
    """File extension (with the dot) for image bytes of ``mime``; ``.bin`` if unknown."""
    return _EXT_FOR_MIME.get(mime, ".bin")


def _slug(text: str | None, limit: int = 40) -> str:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    slug = "-".join(words)[:limit].strip("-")
    return slug or "image"


# ``store_bytes`` names: ``YYYY-MM-DD/HHMMSS-<slug>-<last 6 of image_id><ext>``.
_MANAGED_SUFFIXES: Final = "|".join(
    sorted(re.escape(ext) for ext in {*_EXT_FOR_MIME.values(), ".bin"})
)
_MANAGED_KEY_RE: Final = re.compile(
    rf"^\d{{4}}-\d{{2}}-\d{{2}}/\d{{6}}-[a-z0-9-]+-([0-9A-HJKMNP-TV-Z]{{6}})(?:{_MANAGED_SUFFIXES})$"
)


def is_managed_copy(rec: ImageRecord) -> bool:
    """True if ``rec``'s file is one ``store_bytes`` wrote for this very handle."""
    m = _MANAGED_KEY_RE.fullmatch(rec.storage_key)
    return m is not None and m.group(1) == rec.image_id[-6:]


def own_thumb_key(rec: ImageRecord) -> bool:
    """True if ``rec.thumb_key`` is this handle's own thumbnail (``.nanobanana/thumbs/<id>.jpg``).

    ``read_thumbnail`` only ever writes that key; any other value (an edited row
    pointing at another image's thumbnail) is left alone by every delete.
    """
    return rec.thumb_key == f"{STATE_DIRNAME}/thumbs/{rec.image_id}.jpg"


@dataclass
class DeleteReport:
    """Outcome of ``ImageStore.delete_images`` (the ``delete_images`` tool result)."""

    dry_run: bool
    deleted: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # named, but newer than older_than_days
    files_kept: list[str] = field(default_factory=list)  # handle removed, file left in place
    freed_bytes: int = 0


def make_thumbnail(data: bytes) -> bytes:
    """JPEG, long edge at most 512px, stepping quality down to aim for <= 80 KB."""
    with PILImage.open(io.BytesIO(data)) as im:
        # A JPEG is decoded at a reduced size, so an 8K one does not take 200 MB here.
        im.draft(None, (2 * THUMB_LONG_EDGE, 2 * THUMB_LONG_EDGE))
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            base = PILImage.new("RGB", rgba.size, (255, 255, 255))
            base.paste(rgba, mask=rgba.getchannel("A"))
            img = base
        else:
            img = im.convert("RGB")
    img.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE))
    out = b""
    for quality in (85, 75, 65, 55, 45):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        if len(out) <= THUMB_TARGET_BYTES:
            break
    return out


class ImageStore:
    """StateStore + BlobStore behind one API, rooted at ``IMAGE_OUTPUT_DIR``."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        retention_days: int | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.blobs = BlobStore(root)
        self.root = self.blobs.root
        self.state = StateStore(self.blobs.state_dir / "state.db")
        self.retention_days = retention_days or None
        self.clock = clock

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        *,
        retention_days: int | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> ImageStore:
        """Open the store and run the startup steps: migrate, consistency check, purge."""
        store = cls(root, retention_days=retention_days, clock=clock)
        store.startup()
        return store

    def close(self) -> None:
        self.state.close()

    def startup(self) -> dict[str, int]:
        summary = {"imported": self.migrate_legacy()}
        summary.update(self.check_consistency())
        summary["expired"] = self.purge_expired()
        logger.info(
            "Image store ready at %s (retention: %s): %s",
            self.root,
            f"{self.retention_days} days" if self.retention_days else "never expires",
            summary,
        )
        return summary

    # lifecycle -----------------------------------------------------------------

    def _expires_at(self, created: datetime, kind: str) -> str | None:
        if kind == "imported" or not self.retention_days:
            return None
        return format_ts(created + timedelta(days=self.retention_days))

    def purge_expired(self) -> int:
        """Delete rows whose ``expires_at`` has been reached, plus their own files.

        Runs at startup and then hourly from the server lifespan's background
        task (``AppServices.purge_loop``); reads never purge, they only hide
        expired rows.
        """
        now = self.clock()
        removed = 0
        for rec in self.state.expired_images(now):
            if self._delete_record(rec):
                removed += 1
        if removed:
            logger.info("Expired %d image(s)", removed)
        return removed

    def _delete_record(self, rec: ImageRecord) -> bool:
        """Delete ``rec``'s row and own file; False when the row was already gone."""
        # The row delete and the shared-file check run in one BEGIN IMMEDIATE
        # transaction (like ``_delete_handle``), so no other process can add or
        # drop a row pointing at the same file in between.
        with self.state.lock:
            self.state.begin_immediate()
            try:
                if not self.state.delete_image(rec.image_id):
                    self.state.rollback()
                    return False  # already gone (another process or a concurrent delete)
                # Another live row may share the file (never the case today, but cheap
                # to guard); only then would deleting it break a valid handle.
                if self.state.count_other_refs(rec.storage_key, rec.image_id) == 0:
                    self.blobs.delete(rec.storage_key)
                self.state.commit()
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self.state.rollback()
                raise
        if own_thumb_key(rec):
            self.blobs.delete_thumb(rec.thumb_key)
        return True

    def check_consistency(self) -> dict[str, int]:
        """Drop rows whose file is gone; clean orphans inside ``.nanobanana/`` only.

        Files elsewhere under the root (user-visible originals, 0.4.x files,
        anything without a row) are never touched. Staging ``*.part`` files are
        removed only once older than ``TMP_GRACE_SECONDS``.
        """
        stale_rows = 0
        for rec in self.state.all_images():
            if not self.blobs.exists(rec.storage_key):
                logger.info("Dropping %s: file %s is missing", rec.image_id, rec.storage_key)
                self.state.delete_image(rec.image_id)
                if own_thumb_key(rec):
                    self.blobs.delete_thumb(rec.thumb_key)
                stale_rows += 1
            elif rec.thumb_key and not self.blobs.thumb_exists(rec.thumb_key):
                self.state.set_thumb_key(rec.image_id, None)

        known = self.state.thumb_keys()
        orphans = 0
        for p in self._own_files(self.blobs.thumbs_dir):
            key = p.relative_to(self.root).as_posix()
            if key not in known and self.blobs.delete_thumb(key):
                orphans += 1
        cutoff = time.time() - TMP_GRACE_SECONDS
        for p in self._own_files(self.blobs.tmp_dir):
            if p.suffix != ".part":
                continue
            try:
                if p.stat().st_mtime > cutoff:
                    continue  # possibly another process mid-write
            except OSError:
                continue
            if self.blobs.delete(p.relative_to(self.root).as_posix()):
                orphans += 1
        return {"stale_rows": stale_rows, "orphan_files": orphans}

    @staticmethod
    def _own_files(directory: Path) -> Iterable[Path]:
        """Regular, non-symlink files directly in one of the service's own directories."""
        try:
            entries = list(directory.iterdir())
        except OSError:
            return []
        return [p for p in entries if not p.is_symlink() and p.is_file()]

    # writes --------------------------------------------------------------------

    def store_bytes(
        self,
        data: bytes,
        *,
        kind: str = "generated",
        mime_type: str | None = None,
        prompt: str | None = None,
        params: dict[str, Any] | None = None,
        model_id: str | None = None,
        parent_ids: list[str] | None = None,
        owner: str = LOCAL_OWNER,
        size: tuple[int, int] | None = None,
    ) -> ImageRecord:
        """Write new image bytes under ``YYYY-MM-DD/`` atomically, then insert the row.

        ``size`` is recorded when Pillow cannot read the bytes (an SVG)."""
        probe_mime = mime_type
        width, height = size or (None, None)
        try:
            with PILImage.open(io.BytesIO(data)) as im:
                width, height = im.size
                probe_mime = probe_mime or PILImage.MIME.get(im.format or "")
        except Exception as e:
            logger.debug("Stored bytes are not a readable image: %s", e)
        mime = probe_mime or "application/octet-stream"
        image_id = new_image_id()
        created = self.clock()
        local = created.astimezone()
        name = f"{local:%H%M%S}-{_slug(prompt)}-{image_id[-6:]}{extension_for_mime(mime)}"
        key = f"{local:%Y-%m-%d}/{name}"
        self.blobs.write_bytes(key, data)
        rec = ImageRecord(
            image_id=image_id,
            owner=owner,
            kind=kind,
            storage_key=key,
            sha256=hashlib.sha256(data).hexdigest(),
            mime_type=mime,
            width=width,
            height=height,
            size_bytes=len(data),
            parent_ids=list(parent_ids or []),
            prompt=prompt,
            params=params,
            model_id=model_id,
            created_at=format_ts(created),
            expires_at=self._expires_at(created, kind),
        )
        try:
            self.state.insert_image(rec)
        except Exception:
            self.blobs.delete(key)  # the file is ours and has no row: undo
            raise
        return rec

    def register_file(
        self,
        path: str | os.PathLike[str],
        *,
        kind: str = "generated",
        prompt: str | None = None,
        params: dict[str, Any] | None = None,
        model_id: str | None = None,
        parent_ids: list[str] | None = None,
        created_at: datetime | None = None,
        owner: str = LOCAL_OWNER,
        mime_type: str | None = None,
        size: tuple[int, int] | None = None,
    ) -> ImageRecord:
        """Give an existing file inside the root a handle without moving or copying it.

        Raises ``PathEscapeError`` if the file's real path (symlinks followed) is
        outside the storage root: every key is root-relative (design 4.3).
        ``mime_type`` (with ``size``, if known) vouches for a file Pillow cannot read.
        """
        real = Path(path).expanduser().resolve()
        key = self.blobs.key_for(real)
        if not real.is_file():
            raise FileNotFoundError(str(path))
        width: int | None
        height: int | None
        if mime_type is not None:
            mime, (width, height) = mime_type, size or (None, None)
        else:
            probe = _probe_image(real)
            if probe is None:
                raise ValueError(f"not a readable image: {path}")
            mime, width, height = probe
        created = created_at or self.clock()
        rec = ImageRecord(
            image_id=new_image_id(),
            owner=owner,
            kind=kind,
            storage_key=key,
            sha256=_sha256_file(real),
            mime_type=mime,
            width=width,
            height=height,
            size_bytes=real.stat().st_size,
            parent_ids=list(parent_ids or []),
            prompt=prompt,
            params=params,
            model_id=model_id,
            created_at=format_ts(created),
            expires_at=self._expires_at(created, kind),
        )
        self.state.insert_image(rec)
        return rec

    # reads ---------------------------------------------------------------------

    def get(self, image_id: str) -> ImageRecord | None:
        """The live record for a handle, or None if malformed, unknown or expired."""
        if not is_valid_image_id(image_id):
            return None
        rec = self.state.get_image(image_id)
        if rec is None or rec.is_expired(self.clock()):
            return None
        return rec

    def find_by_sha256(self, sha256: str, owner: str = LOCAL_OWNER) -> ImageRecord | None:
        """A live record whose file still holds these bytes (sources reuse it), or None."""
        now = self.clock()
        for rec in self.state.images_by_sha256(sha256, owner):
            if not rec.is_expired(now) and self.blobs.exists(rec.storage_key):
                return rec
        return None

    def read_image(self, image_id: str) -> tuple[bytes, str] | None:
        rec = self.get(image_id)
        if rec is None:
            return None
        try:
            return self.blobs.read_bytes(rec.storage_key), rec.mime_type
        except (OSError, PathEscapeError) as e:
            logger.warning("Cannot read %s: %s", image_id, e)
            return None

    def read_thumbnail(self, image_id: str) -> bytes | None:
        """512px JPEG thumbnail, created on first use under ``.nanobanana/thumbs/``.

        An SVG's is made from its PNG preview, the image named by ``params["preview_id"]``.
        """
        rec = self.get(image_id)
        if rec is None:
            return None
        if rec.thumb_key:
            try:
                return self.blobs.read_thumb(rec.thumb_key)
            except (OSError, PathEscapeError) as e:
                logger.info("Regenerating thumbnail for %s: %s", image_id, e)
        source_id = image_id
        if rec.mime_type == SVG_MIME:
            source_id = str((rec.params or {}).get("preview_id") or "")
        original = self.read_image(source_id)
        if original is None:
            return None
        try:
            thumb = make_thumbnail(original[0])
        except Exception as e:
            logger.warning("Cannot make thumbnail for %s: %s", image_id, e)
            return None
        key = f"{STATE_DIRNAME}/thumbs/{image_id}.jpg"
        self.blobs.write_bytes(key, thumb)
        self.state.set_thumb_key(image_id, key)
        return thumb

    def image_object(self, rec: ImageRecord) -> dict[str, Any]:
        """The public image object (design 3.7). Local profile: includes ``path``."""
        return {
            "image_id": rec.image_id,
            "uri": rec.uri,
            "mime_type": rec.mime_type,
            "width": rec.width,
            "height": rec.height,
            "size_bytes": rec.size_bytes,
            "kind": rec.kind,
            "parent_ids": rec.parent_ids,
            "created_at": rec.created_at,
            "expires_at": rec.expires_at,
            "path": str(self.blobs.path_for_read(rec.storage_key)),
            "download_url": None,
        }

    def meta(self, image_id: str) -> dict[str, Any] | None:
        rec = self.get(image_id)
        if rec is None:
            return None
        try:
            obj = self.image_object(rec)
        except PathEscapeError:
            return None
        obj.update(
            {
                "prompt": rec.prompt,
                "params": rec.params,
                "model_id": rec.model_id,
                "sha256": rec.sha256,
            }
        )
        return obj

    # list / delete (tools list_images, delete_images; design 3.6) ----------------

    def list_page(
        self,
        *,
        owner: str = LOCAL_OWNER,
        kind: str | None = None,
        after: tuple[str, str] | None = None,
        limit: int = 20,
    ) -> tuple[list[ImageRecord], bool]:
        """One page of live records, newest first, and whether more follow."""
        rows = self.state.page_images(owner, self.clock(), kind=kind, after=after,
                                      limit=limit + 1)
        return rows[:limit], len(rows) > limit

    def usage(self, *, owner: str = LOCAL_OWNER, kind: str | None = None) -> tuple[int, int]:
        """(image count, total bytes) of the live records of ``owner``."""
        return self.state.usage(owner, self.clock(), kind=kind)

    def owns_file(self, rec: ImageRecord) -> bool:
        """Whether deleting ``rec`` may delete its file.

        Generated and edited images were written by this service (in place in
        the root, or as a managed copy when ``output_path`` was used); imported
        sources are managed copies. A 0.4.x file the migration registered in
        place (``imported``, not a managed name) stays: the migration promised
        never to move or delete it (design 4.7), and it may be a file the user
        once chose with ``output_path``.
        """
        return rec.kind in ("generated", "edited") or is_managed_copy(rec)

    def delete_images(
        self,
        image_ids: Iterable[str] = (),
        *,
        older_than_days: int | None = None,
        dry_run: bool = True,
        owner: str = LOCAL_OWNER,
    ) -> DeleteReport:
        """Delete handles (and their own files) by ID, by age, or by both (intersection).

        Only live rows of ``owner`` match; malformed, unknown, expired and other
        owners' IDs are reported as ``not_found``. Files go through the same
        no-follow walk as every other delete, and only when ``owns_file`` allows
        it, the key is outside ``.nanobanana/`` and no other row shares it. The
        thumbnail is removed only from ``.nanobanana/thumbs/``. ``dry_run``
        reports the same result without changing anything.
        """
        ids = list(dict.fromkeys(image_ids))
        if not ids and older_than_days is None:
            raise ValueError("give image_ids, older_than_days, or both")
        now = self.clock()
        cutoff = (format_ts(now - timedelta(days=older_than_days))
                  if older_than_days is not None else None)
        report = DeleteReport(dry_run=dry_run)
        targets: list[ImageRecord] = []
        if ids:
            for image_id in ids:
                rec = self.get(image_id) if is_valid_image_id(image_id) else None
                if rec is None or rec.owner != owner:
                    report.not_found.append(image_id)
                elif cutoff is not None and not rec.created_at < cutoff:
                    report.skipped.append(image_id)
                else:
                    targets.append(rec)
        elif cutoff is not None:
            targets = self.state.images_created_before(owner, cutoff, now)
        # IDs this batch has already handled. A dry run leaves their rows in place,
        # so they are excluded from "another row shares the file" exactly as the real
        # run's deletes would exclude them: both runs then report the same result.
        handled: set[str] = set()
        for rec in targets:
            outcome = self._delete_handle(rec, dry_run=dry_run, handled=handled)
            if outcome is None:
                report.not_found.append(rec.image_id)  # deleted concurrently
                continue
            handled.add(rec.image_id)
            freed, kept = outcome
            report.deleted.append(rec.image_id)
            report.freed_bytes += freed
            if kept:
                report.files_kept.append(rec.image_id)
        if report.deleted and not dry_run:
            logger.info("Deleted %d image(s), freed %d bytes", len(report.deleted),
                        report.freed_bytes)
        return report

    def _delete_handle(
        self, rec: ImageRecord, *, dry_run: bool, handled: set[str] | None = None
    ) -> tuple[int, bool] | None:
        """Remove one row and what it owns; (bytes freed, whether its file stays).

        None when the row was already gone (deleted by another process or call):
        nothing is removed then. A real delete runs the row delete and the shared
        file check in one ``BEGIN IMMEDIATE`` transaction, so no other process can
        add or drop a row pointing at the same file in between.
        """
        freed = 0
        removed_original = False
        handled = handled or set()
        with self.state.lock:
            if not dry_run:
                self.state.begin_immediate()
            try:
                if not dry_run and not self.state.delete_image(rec.image_id):
                    self.state.rollback()
                    return None
                parts = PurePosixPath(rec.storage_key).parts
                in_state_dir = bool(parts) and parts[0].casefold() == STATE_DIRNAME.casefold()
                shared = self.state.count_other_refs(rec.storage_key, rec.image_id,
                                                     exclude=handled) > 0
                if self.owns_file(rec) and not in_state_dir and not shared and self._inside(rec):
                    size = self.blobs.remove(rec.storage_key, dry_run=dry_run)
                    if size is not None:
                        freed += size
                        removed_original = True
                if not dry_run:
                    self.state.commit()
            except BaseException:
                if not dry_run:
                    with contextlib.suppress(sqlite3.Error):
                        self.state.rollback()
                raise
        if own_thumb_key(rec):
            freed += self.blobs.remove_thumb(rec.thumb_key, dry_run=dry_run) or 0
        kept = not removed_original and self._present(rec.storage_key)
        return freed, kept

    def _inside(self, rec: ImageRecord) -> bool:
        """The key's real path (symlinks followed) is inside the root."""
        try:
            self.blobs.resolve_inside(rec.storage_key)
        except (PathEscapeError, OSError, RuntimeError):
            logger.warning("Not deleting the file of %s: it leaves the storage root",
                           rec.image_id)
            return False
        return True

    def _present(self, key: str) -> bool:
        """Something (file or link) is still at ``key`` under the root.

        A key that leaves the root lexically (absolute, or ``..`` past the root) is
        never looked up: its file was not touched, so it counts as kept.
        """
        # Lexically normalised, so "sub/../x" counts even when "sub" does not exist.
        target = os.path.normpath(os.path.join(self.root, key))
        root = os.path.normpath(str(self.root))
        if os.path.isabs(key) or os.path.commonpath([root, target]) != root or target == root:
            return True
        return os.path.lexists(target)

    # 0.4.x migration (design 4.7) ------------------------------------------------

    def migrate_legacy(self) -> int:
        """Import 0.4.x records once; files stay where they are and are never deleted.

        Sources (read-only): ``<root>/images.db`` (Flash path) and
        ``<root>/temp_images/image_registry.json`` (NB2/Pro path). Only files that
        still exist and open as images are imported, as ``kind='imported'`` with
        no expiry. Relative paths are taken relative to the root, and a file is
        imported only if its real path (every symlink followed) is inside the
        root; anything else (0.4.x ``output_path`` files elsewhere, links that
        leave the root) is skipped and only counted in the log. A ``store_meta`` marker makes this run once; the import also
        skips files that already have a row, so an interrupted run can resume.
        """
        if self.state.get_meta(LEGACY_IMPORT_MARKER):
            return 0
        candidates = [
            *self._legacy_db_candidates(self.root / "images.db"),
            *self._legacy_registry_candidates(self.root / "temp_images" / "image_registry.json"),
        ]
        imported = 0
        outside = 0
        with self.state.lock:
            self.state.begin_immediate()
            try:
                if self.state.get_meta(LEGACY_IMPORT_MARKER):  # another process won
                    self.state.rollback()
                    return 0
                seen: set[str] = set()
                for path, created, prompt, params in candidates:
                    try:
                        raw = Path(path).expanduser()
                        real = (raw if raw.is_absolute() else self.root / raw).resolve()
                    except (OSError, RuntimeError):
                        continue
                    try:
                        key = self.blobs.key_for(real)
                    except PathEscapeError:
                        outside += 1
                        continue
                    if not real.is_file():
                        continue
                    if key in seen or self.state.has_storage_key(key):
                        continue
                    seen.add(key)
                    try:
                        self.register_file(
                            real,
                            kind="imported",
                            prompt=prompt,
                            params=params,
                            created_at=created,
                        )
                    except (OSError, ValueError) as e:
                        logger.debug("Skipping legacy file %s: %s", real, e)
                        continue
                    imported += 1
                self.state.set_meta(
                    LEGACY_IMPORT_MARKER,
                    json.dumps(
                        {
                            "at": format_ts(self.clock()),
                            "imported": imported,
                            "skipped_outside_root": outside,
                        }
                    ),
                )
                self.state.commit()
            except BaseException:
                self.state.rollback()
                raise
        if imported:
            logger.info("Imported %d image(s) from 0.4.x storage", imported)
        if outside:
            logger.info("Skipped %d legacy record(s) outside the storage root", outside)
        return imported

    @staticmethod
    def _legacy_db_candidates(
        db_path: Path,
    ) -> list[tuple[str, datetime | None, str | None, dict[str, Any] | None]]:
        if not db_path.is_file():
            return []
        out: list[tuple[str, datetime | None, str | None, dict[str, Any] | None]] = []
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT path, metadata, created_at, parent_file_id FROM images ORDER BY id"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.warning("Cannot read legacy %s: %s", db_path, e)
            return []
        for path, metadata, created_at, parent_file_id in rows:
            if not path:
                continue
            meta = _loads_dict(metadata)
            if parent_file_id:
                meta["legacy_parent_file_id"] = parent_file_id
            out.append((str(path), _parse_legacy_ts(created_at), _prompt_of(meta), meta or None))
        return out

    @staticmethod
    def _legacy_registry_candidates(
        registry_path: Path,
    ) -> list[tuple[str, datetime | None, str | None, dict[str, Any] | None]]:
        if not registry_path.is_file():
            return []
        try:
            data = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning("Cannot read legacy %s: %s", registry_path, e)
            return []
        if not isinstance(data, dict):
            return []
        out: list[tuple[str, datetime | None, str | None, dict[str, Any] | None]] = []
        for info in data.values():
            if not isinstance(info, dict) or not info.get("full_path"):
                continue
            raw_meta = info.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            created = _parse_legacy_ts(info.get("created_at"))
            out.append((str(info["full_path"]), created, _prompt_of(meta), meta or None))
        return out


def _loads_dict(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _prompt_of(meta: dict[str, Any]) -> str | None:
    for key in ("prompt", "generation_prompt", "instruction", "edit_instruction"):
        value = meta.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parse_legacy_ts(value: Any) -> datetime | None:
    """0.4.x used epoch floats (registry) and SQLite CURRENT_TIMESTAMP / isoformat (db)."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
