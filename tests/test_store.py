"""StateStore / BlobStore / ImageStore: handles, atomic writes, expiry, startup checks.

Every store here is rooted in ``tmp_path``; nothing touches ~/nanobanana-images.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import io
import sqlite3
import threading
from typing import TYPE_CHECKING

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server import store as store_mod

if TYPE_CHECKING:
    from pathlib import Path
from nanobanana_mcp_server.store import (
    CROCKFORD_ALPHABET,
    BlobStore,
    ImageStore,
    PathEscapeError,
    format_ts,
    is_valid_image_id,
    new_image_id,
    retention_days_from_env,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def png(size: tuple[int, int] = (16, 12), color: tuple[int, int, int] = (10, 200, 30)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "images"


# --- handles ---------------------------------------------------------------------


def test_new_image_id_format_and_uniqueness() -> None:
    ids = {new_image_id() for _ in range(2000)}
    assert len(ids) == 2000
    for image_id in ids:
        assert image_id.startswith("img_")
        body = image_id[4:]
        assert len(body) == 26
        assert set(body) <= set(CROCKFORD_ALPHABET)
        assert not set(body) & set("ILOU")
        assert body[0] in "01234567"  # 26 chars x 5 bits = 130 >= 128 bits
        assert is_valid_image_id(image_id)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "img_",
        "img_" + "0" * 25,  # too short
        "img_" + "0" * 27,  # too long
        "img_" + "0" * 25 + "I",  # not Crockford (I/L/O/U excluded)
        "img_" + "0" * 25 + "U",
        "img_" + "a" * 26,  # lowercase is not the canonical form
        "IMG_" + "0" * 26,
        "file_" + "0" * 26,
        "img_" + "0" * 25 + "/",
        "img_../../etc/passwd",
        None,
        123,
    ],
)
def test_is_valid_image_id_rejects_malformed(value: object) -> None:
    assert is_valid_image_id(value) is False


def test_image_id_is_not_derived_from_content(root: Path, clock: Clock) -> None:
    s = ImageStore(root, clock=clock)
    a = s.store_bytes(png(), prompt="same")
    b = s.store_bytes(png(), prompt="same")
    assert a.image_id != b.image_id
    assert a.sha256 == b.sha256  # content hash is kept, but only as a column
    assert a.sha256 not in a.image_id


# --- retention config ------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("0", None), (" 7 ", 7), ("-1", None), ("abc", None)],
)
def test_retention_days_from_env(raw: str | None, expected: int | None) -> None:
    env = {} if raw is None else {"NANOBANANA_RETENTION_DAYS": raw}
    assert retention_days_from_env(env) == expected


# --- state db --------------------------------------------------------------------


def test_state_db_uses_wal_and_design_tables(root: Path) -> None:
    s = ImageStore(root)
    assert s.state.journal_mode().lower() == "wal"
    db = root / ".nanobanana" / "state.db"
    assert db.is_file()
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(images)")}
    assert {"images", "spend_ledger", "model_status"} <= tables
    assert {
        "image_id", "owner", "kind", "storage_key", "thumb_key", "sha256", "mime_type",
        "width", "height", "size_bytes", "parent_ids", "prompt", "params", "model_id",
        "est_cost_usd", "created_at", "expires_at", "gemini_file", "gemini_file_expires_at",
    } <= cols  # fmt: skip


# --- writes ----------------------------------------------------------------------


def test_store_bytes_layout_and_record(root: Path, clock: Clock) -> None:
    s = ImageStore(root, clock=clock)
    data = png((20, 10))
    rec = s.store_bytes(data, prompt="A banana on a desk!", params={"n": 1}, model_id="m")
    path = root / rec.storage_key
    assert path.read_bytes() == data
    assert path.parent.parent == root.resolve()
    assert path.name.endswith(f"-a-banana-on-a-desk-{rec.image_id[-6:]}.png")
    assert (rec.width, rec.height, rec.mime_type) == (20, 10, "image/png")
    assert rec.owner == "local" and rec.kind == "generated"
    assert rec.created_at == "2026-11-30T10:00:00Z"
    assert rec.expires_at is None  # local default: never expires
    assert s.get(rec.image_id) == rec
    assert list((root / ".nanobanana" / "tmp").iterdir()) == []  # staging cleaned


def test_atomic_write_leaves_no_partial_file_on_failure(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobs = BlobStore(root)

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", boom)
    with pytest.raises(OSError):
        blobs.write_bytes("2026-11-30/x.png", b"data")
    assert not (root / "2026-11-30" / "x.png").exists()
    assert list(blobs.tmp_dir.iterdir()) == []


def test_failed_row_insert_removes_the_new_file(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = ImageStore(root)

    def fail(rec: object) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(s.state, "insert_image", fail)
    with pytest.raises(sqlite3.OperationalError):
        s.store_bytes(png(), prompt="x")
    assert list(root.rglob("*.png")) == []


def test_register_file_inside_root_is_relative_and_not_moved(root: Path, clock: Clock) -> None:
    s = ImageStore(root, clock=clock)
    f = root / "gen_1.png"
    f.write_bytes(png())
    rec = s.register_file(f, prompt="p")
    assert rec.storage_key == "gen_1.png"
    assert f.is_file()
    assert s.read_image(rec.image_id) == (f.read_bytes(), "image/png")


def test_register_file_outside_root_keeps_absolute_key(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    outside = tmp_path / "elsewhere" / "copy.png"
    outside.parent.mkdir()
    outside.write_bytes(png())
    rec = s.register_file(outside)
    assert rec.storage_key == str(outside.resolve())
    assert s.read_image(rec.image_id) is not None


def test_register_file_rejects_non_images(root: Path) -> None:
    s = ImageStore(root)
    f = root / "notes.txt"
    f.write_text("hello")
    with pytest.raises(ValueError):
        s.register_file(f)
    with pytest.raises(FileNotFoundError):
        s.register_file(root / "missing.png")


def test_concurrent_writes_from_threads(root: Path) -> None:
    s = ImageStore(root)
    ids: list[str] = []

    def work() -> None:
        for _ in range(5):
            ids.append(s.store_bytes(png(), prompt="t").image_id)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 20
    assert all(s.get(i) is not None for i in ids)


# --- path safety -----------------------------------------------------------------


def test_symlink_escape_is_rejected_for_read_and_delete(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    secret = tmp_path / "secret.png"
    secret.write_bytes(png())
    link = root / "link.png"
    link.symlink_to(secret)

    with pytest.raises(PathEscapeError):
        s.blobs.resolve_inside("link.png")
    assert s.blobs.exists("link.png") is False
    assert s.blobs.delete("link.png") is False
    assert secret.is_file() and link.is_symlink()


@pytest.mark.parametrize("key", ["../outside.png", "a/../../outside.png"])
def test_dotdot_keys_cannot_escape(tmp_path: Path, root: Path, key: str) -> None:
    s = ImageStore(root)
    target = tmp_path / "outside.png"
    target.write_bytes(png())
    with pytest.raises(PathEscapeError):
        s.blobs.resolve_inside(key)
    with pytest.raises(PathEscapeError):
        s.blobs.write_bytes(key, b"x")
    assert s.blobs.delete(key) is False
    assert target.read_bytes() == png()


def test_symlink_inside_root_to_inside_root_is_not_deleted(root: Path) -> None:
    s = ImageStore(root)
    real = root / "real.png"
    real.write_bytes(png())
    (root / "alias.png").symlink_to(real)
    assert s.blobs.delete("alias.png") is False
    assert real.is_file()


def test_external_keys_are_never_deleted(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    outside = tmp_path / "user.png"
    outside.write_bytes(png())
    assert s.blobs.delete(str(outside)) is False
    assert outside.is_file()


# --- expiry ----------------------------------------------------------------------


def test_expiry_boundary(root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    rec = s.store_bytes(png(), prompt="e")
    assert rec.expires_at == format_ts(T0 + timedelta(days=1))
    path = root / rec.storage_key

    clock.now = T0 + timedelta(days=1) - timedelta(seconds=1)
    assert s.purge_expired() == 0
    assert s.get(rec.image_id) is not None

    clock.now = T0 + timedelta(days=1)  # the boundary instant counts as expired
    assert s.get(rec.image_id) is None
    assert s.purge_expired() == 1
    assert not path.exists()
    assert s.state.get_image(rec.image_id) is None


def test_no_retention_never_expires(root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=None, clock=clock)
    rec = s.store_bytes(png())
    clock.now = T0 + timedelta(days=3650)
    assert s.purge_expired() == 0
    assert s.get(rec.image_id) is not None


def test_expiry_never_deletes_external_files(tmp_path: Path, root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    outside = tmp_path / "output_path_copy.png"
    outside.write_bytes(png())
    rec = s.register_file(outside)
    clock.now = T0 + timedelta(days=2)
    assert s.purge_expired() == 1
    assert s.state.get_image(rec.image_id) is None
    assert outside.is_file()


def test_expiry_keeps_file_shared_by_a_live_row(root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    f = root / "shared.png"
    f.write_bytes(png())
    old = s.register_file(f, kind="generated")
    keep = s.register_file(f, kind="imported")  # imported rows never expire
    clock.now = T0 + timedelta(days=2)
    assert s.purge_expired() == 1
    assert s.get(old.image_id) is None
    assert s.get(keep.image_id) is not None
    assert f.is_file()


def test_lazy_hourly_purge_on_read(root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    rec = s.store_bytes(png())
    other = s.store_bytes(png())
    clock.now = T0 + timedelta(hours=23, minutes=50)
    assert s.purge_expired() == 0

    clock.now = T0 + timedelta(days=1, minutes=10)  # rec expired, last purge 20 min ago
    assert s.get(rec.image_id) is None  # hidden at once...
    assert s.state.get_image(rec.image_id) is not None  # ...but not yet purged

    clock.now = T0 + timedelta(days=1, minutes=55)  # an hour after the last purge
    s.get(other.image_id)
    assert s.state.get_image(rec.image_id) is None
    assert not (root / rec.storage_key).exists()


# --- thumbnails ------------------------------------------------------------------


def test_thumbnail_is_jpeg_512_and_cached(root: Path) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png((2048, 1024)))
    thumb = s.read_thumbnail(rec.image_id)
    assert thumb is not None and len(thumb) <= 80 * 1024
    with PILImage.open(io.BytesIO(thumb)) as im:
        assert im.format == "JPEG"
        assert im.size == (512, 256)
    stored = s.state.get_image(rec.image_id)
    assert stored is not None and stored.thumb_key == f".nanobanana/thumbs/{rec.image_id}.jpg"
    assert (root / stored.thumb_key).read_bytes() == thumb


# --- startup consistency ---------------------------------------------------------


def test_startup_drops_rows_without_files(root: Path) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png())
    s.read_thumbnail(rec.image_id)
    (root / rec.storage_key).unlink()
    result = s.check_consistency()
    assert result["stale_rows"] == 1
    assert s.state.get_image(rec.image_id) is None
    assert not (root / ".nanobanana" / "thumbs" / f"{rec.image_id}.jpg").exists()


def test_startup_cleans_own_orphans_only(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    live = s.store_bytes(png())
    s.read_thumbnail(live.image_id)

    thumbs = root / ".nanobanana" / "thumbs"
    orphan_thumb = thumbs / f"{new_image_id()}.jpg"
    orphan_thumb.write_bytes(b"x")
    stale_tmp = root / ".nanobanana" / "tmp" / "abc.part"
    stale_tmp.write_bytes(b"x")
    outside_target = tmp_path / "precious.jpg"
    outside_target.write_bytes(b"precious")
    (thumbs / "link.jpg").symlink_to(outside_target)

    # User-visible files without rows: originals, 0.4.x files, legacy thumbs.
    user_original = root / "2026-01-01" / "mine.png"
    user_original.parent.mkdir()
    user_original.write_bytes(png())
    legacy_flat = root / "gen_20250101_1_1_abc.png"
    legacy_flat.write_bytes(png())
    legacy_temp = root / "temp_images" / "x.png"
    legacy_temp.parent.mkdir()
    legacy_temp.write_bytes(png())

    result = s.check_consistency()

    assert result == {"stale_rows": 0, "orphan_files": 2}
    assert not orphan_thumb.exists() and not stale_tmp.exists()
    assert (thumbs / f"{live.image_id}.jpg").is_file()
    assert (thumbs / "link.jpg").is_symlink() and outside_target.read_bytes() == b"precious"
    assert user_original.is_file() and legacy_flat.is_file() and legacy_temp.is_file()
    assert (root / live.storage_key).is_file()


def test_open_runs_startup_steps(root: Path, clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    rec = s.store_bytes(png())
    s.close()
    clock.now = T0 + timedelta(days=5)
    reopened = ImageStore.open(root, retention_days=1, clock=clock)
    assert reopened.state.get_image(rec.image_id) is None
    assert reopened.state.get_meta("legacy_import_v1") is not None


def test_meta_shape(root: Path, clock: Clock) -> None:
    s = ImageStore(root, clock=clock)
    rec = s.store_bytes(png(), prompt="hi", params={"resolution": "1k"}, model_id="mid")
    meta = s.meta(rec.image_id)
    assert meta is not None
    assert meta["image_id"] == rec.image_id
    assert meta["uri"] == f"nanobanana://images/{rec.image_id}"
    assert meta["path"] == str((root / rec.storage_key).resolve())
    assert meta["prompt"] == "hi" and meta["params"] == {"resolution": "1k"}
    assert meta["sha256"] == rec.sha256
    assert meta["download_url"] is None
    assert s.meta("img_" + "0" * 26) is None
