"""StateStore / BlobStore / ImageStore: handles, atomic writes, expiry, startup checks.

Every store here is rooted in ``tmp_path``; nothing touches ~/nanobanana-images.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import io
import os
import sqlite3
import threading
import time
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


def test_register_file_outside_root_is_refused(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    outside = tmp_path / "elsewhere" / "copy.png"
    outside.parent.mkdir()
    outside.write_bytes(png())
    with pytest.raises(PathEscapeError):
        s.register_file(outside)
    (root / "in.png").symlink_to(outside)  # a link inside the root does not help
    with pytest.raises(PathEscapeError):
        s.register_file(root / "in.png")
    assert s.state.all_images() == []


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
    rec = s.store_bytes(png())
    _tamper(s, rec.image_id, storage_key=str(outside), thumb_key=str(outside))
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


def test_expiry_deletes_row_and_checks_sharing_in_one_immediate_transaction(
    root: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-T-P11-009 P3-2: like delete_images, the row delete and the shared-file
    # count run under BEGIN IMMEDIATE; a failure rolls the row back.
    s = ImageStore(root, retention_days=1, clock=clock)
    rec = s.store_bytes(png())
    calls: list[str] = []
    real_begin = s.state.begin_immediate
    monkeypatch.setattr(s.state, "begin_immediate",
                        lambda: (calls.append("begin"), real_begin())[1])

    def broken(key: str | None) -> bool:
        calls.append("delete")
        raise OSError("disk went away")

    monkeypatch.setattr(s.blobs, "delete", broken)
    clock.now = T0 + timedelta(days=2)
    with pytest.raises(OSError):
        s.purge_expired()
    assert calls == ["begin", "delete"]
    assert s.state.get_image(rec.image_id) is not None  # rolled back, not half-deleted
    assert (root / rec.storage_key).is_file()
    monkeypatch.undo()
    assert s.purge_expired() == 1
    assert s.state.get_image(rec.image_id) is None
    assert not (root / rec.storage_key).exists()


def test_two_processes_expiring_rows_that_share_a_file(root: Path, clock: Clock) -> None:
    # Two connections purge at once; the file goes exactly when its last row does.
    import threading

    first = ImageStore(root, retention_days=1, clock=clock)
    second = ImageStore(root, retention_days=1, clock=clock)
    try:
        f = root / "shared.png"
        f.write_bytes(png())
        a = first.register_file(f, kind="generated")
        b = first.register_file(f, kind="generated")
        clock.now = T0 + timedelta(days=2)
        barrier = threading.Barrier(2)
        counts: list[int] = []

        def purge(s: ImageStore) -> None:
            barrier.wait()
            counts.append(s.purge_expired())

        threads = [threading.Thread(target=purge, args=(s,)) for s in (first, second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sum(counts) == 2  # each row counted once, by the purge that deleted it
        assert first.state.get_image(a.image_id) is None
        assert first.state.get_image(b.image_id) is None
        assert not f.exists()
    finally:
        first.close()
        second.close()


def test_purge_counts_only_rows_it_deleted(
    root: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-T-P11-009-L2c P3-1: a row another process deleted between the listing and
    # the delete is not counted (deterministic version of the race above).
    s = ImageStore(root, retention_days=1, clock=clock)
    try:
        gone, kept = s.store_bytes(png()), s.store_bytes(png((8, 8)))
        clock.now = T0 + timedelta(days=2)
        listed = s.state.expired_images(clock.now)
        assert {r.image_id for r in listed} == {gone.image_id, kept.image_id}
        assert s.state.delete_image(gone.image_id)  # "another process" got there first
        monkeypatch.setattr(s.state, "expired_images", lambda now: listed)
        assert s.purge_expired() == 1
        assert s.state.get_image(kept.image_id) is None
        assert (root / gone.storage_key).is_file()  # its row was not ours to delete
    finally:
        s.close()


def test_reads_hide_expired_rows_and_never_purge(root: Path, clock: Clock) -> None:
    # Purging is the lifespan task's job (AppServices.purge_loop, see
    # tests/test_engine.py); a read only hides what has expired.
    s = ImageStore(root, retention_days=1, clock=clock)
    rec = s.store_bytes(png())
    other = s.store_bytes(png())
    clock.now = T0 + timedelta(hours=23, minutes=50)
    assert s.purge_expired() == 0

    clock.now = T0 + timedelta(days=1, minutes=10)  # rec expired
    assert s.get(rec.image_id) is None  # hidden at once...
    assert s.state.get_image(rec.image_id) is not None  # ...but not purged by the read

    clock.now = T0 + timedelta(days=3)  # however long, reads still do not purge
    s.get(other.image_id)
    s.read_image(other.image_id)
    assert s.state.get_image(rec.image_id) is not None
    assert (root / rec.storage_key).exists()

    assert s.purge_expired() == 2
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
    old = time.time() - 3600
    os.utime(stale_tmp, (old, old))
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


# --- R-T-P11-004-L1c boundaries ------------------------------------------------------


def _tamper(s: ImageStore, image_id: str, **cols: object) -> None:
    """Rewrite columns of a row directly, as a corrupted or hostile state.db would."""
    sets = ", ".join(f"{k} = ?" for k in cols)
    with s.state.lock:
        s.state._conn.execute(
            f"UPDATE images SET {sets} WHERE image_id = ?", (*cols.values(), image_id)
        )


def test_absolute_storage_key_in_db_is_not_read(tmp_path: Path, root: Path) -> None:
    s = ImageStore(root)
    secret = tmp_path / "secret.png"
    secret.write_bytes(png(color=(1, 1, 1)))
    rec = s.store_bytes(png())
    _tamper(s, rec.image_id, storage_key=str(secret))
    assert s.read_image(rec.image_id) is None
    assert s.meta(rec.image_id) is None
    assert s.blobs.exists(str(secret)) is False
    with pytest.raises(PathEscapeError):
        s.blobs.path_for_read(str(secret))


@pytest.mark.parametrize("which", ["absolute", "user_original", "state_db"])
def test_thumb_key_outside_thumbs_is_neither_read_nor_deleted(
    tmp_path: Path, root: Path, which: str
) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png((300, 200)))
    user = s.store_bytes(png((5, 5)), prompt="user original")
    target = {
        "absolute": tmp_path / "abs.jpg",
        "user_original": root / user.storage_key,
        "state_db": root / ".nanobanana" / "state.db",
    }[which]
    if which == "absolute":
        target.write_bytes(b"not a thumbnail")
    before = target.read_bytes()
    key = str(target) if which == "absolute" else target.relative_to(root).as_posix()
    _tamper(s, rec.image_id, thumb_key=key)

    thumb = s.read_thumbnail(rec.image_id)  # regenerated, not the tampered file
    assert thumb is not None and thumb != before
    assert s.state.get_image(rec.image_id).thumb_key == f".nanobanana/thumbs/{rec.image_id}.jpg"

    _tamper(s, rec.image_id, thumb_key=key)
    assert s.blobs.delete_thumb(key) is False
    s._delete_record(s.state.get_image(rec.image_id))  # type: ignore[arg-type]
    assert target.is_file()
    if which != "state_db":
        assert target.read_bytes() == before


def test_check_consistency_does_not_delete_tampered_thumb_key(root: Path) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png())
    user = root / "2026-01-01" / "photo.png"
    user.parent.mkdir()
    user.write_bytes(png())
    _tamper(s, rec.image_id, thumb_key="2026-01-01/photo.png")
    (root / rec.storage_key).unlink()
    assert s.check_consistency()["stale_rows"] == 1
    assert user.is_file()


def test_file_swapped_for_outside_symlink_after_register_is_not_read(
    tmp_path: Path, root: Path
) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png())
    secret = tmp_path / "passwd"
    secret.write_text("root:x:0:0")
    path = root / rec.storage_key
    path.unlink()
    path.symlink_to(secret)
    assert s.read_image(rec.image_id) is None
    assert s.read_thumbnail(rec.image_id) is None
    assert s.meta(rec.image_id) is None


def test_delete_refuses_intermediate_directory_symlink(root: Path) -> None:
    s = ImageStore(root)
    precious = root / "precious"
    precious.mkdir()
    keep = precious / "keep.png"
    keep.write_bytes(png())
    (root / "alias_dir").symlink_to(precious)
    assert s.blobs.delete("alias_dir/keep.png") is False
    assert keep.is_file()
    assert s.blobs.delete("precious/keep.png") is True  # the real path still works
    assert not keep.exists()


@pytest.mark.parametrize("name", ["state.db", "state.db-wal", "state.db-shm"])
def test_delete_never_removes_state_db(root: Path, name: str) -> None:
    s = ImageStore(root)
    s.store_bytes(png())
    f = root / ".nanobanana" / name
    if not f.exists():
        f.write_bytes(b"x")
    assert s.blobs.delete(f".nanobanana/{name}") is False
    assert f.exists()


@pytest.mark.parametrize(
    "key", [".nanobanana/STATE.DB", ".NANOBANANA/state.db", ".nanobanana/State.db-wal"]
)
def test_delete_never_removes_state_db_in_any_case(root: Path, key: str) -> None:
    s = ImageStore(root)
    s.store_bytes(png())
    db_dir = root / ".nanobanana"
    before = {p.name: p.read_bytes() for p in db_dir.iterdir() if p.is_file()}
    # The guard itself must refuse, whether or not the filesystem folds case.
    target = root / key
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
    assert s.blobs.delete(key) is False
    assert target.exists()
    for name, data in before.items():
        if name.startswith("state.db"):
            assert (db_dir / name).exists()
            assert name != "state.db" or (db_dir / name).read_bytes()[:6] == data[:6]
    assert s.state.journal_mode() == "wal"  # the database is still usable


@pytest.mark.parametrize(
    "key", [".nanobanana", ".NANOBANANA", ".nanobanana/STATE.DB", ".NanoBanana/state.db-shm"]
)
def test_write_bytes_refuses_state_dir_and_db_in_any_case(root: Path, key: str) -> None:
    s = ImageStore(root)
    db = root / ".nanobanana" / "state.db"
    db_bytes = db.read_bytes()
    with pytest.raises(PathEscapeError):
        s.blobs.write_bytes(key, b"clobber")
    assert db.read_bytes() == db_bytes


def test_only_stale_part_files_are_cleaned(root: Path) -> None:
    s = ImageStore(root)
    tmp = root / ".nanobanana" / "tmp"
    fresh = tmp / "fresh.part"
    fresh.write_bytes(b"x")
    stale = tmp / "stale.part"
    stale.write_bytes(b"x")
    nine_min = time.time() - 9 * 60
    os.utime(fresh, (nine_min, nine_min))
    eleven_min = time.time() - 11 * 60
    os.utime(stale, (eleven_min, eleven_min))
    other = tmp / "note.txt"
    other.write_bytes(b"x")
    os.utime(other, (eleven_min, eleven_min))
    assert s.check_consistency()["orphan_files"] == 1
    assert fresh.is_file() and not stale.exists() and other.is_file()


@pytest.mark.parametrize("key", ["", ".", "a/..", "/nonexistent-nb-test/abs.png"])
def test_write_bytes_rejects_root_and_absolute_keys(root: Path, key: str) -> None:
    blobs = BlobStore(root)
    with pytest.raises(PathEscapeError):
        blobs.write_bytes(key, b"x")
    assert list(blobs.tmp_dir.iterdir()) == []


def test_read_thumbnail_regenerates_when_thumb_vanishes(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = ImageStore(root)
    rec = s.store_bytes(png((100, 100)))
    first = s.read_thumbnail(rec.image_id)

    def gone(key: str) -> bytes:
        raise FileNotFoundError(key)  # deleted between check and read

    monkeypatch.setattr(s.blobs, "read_thumb", gone)
    assert s.read_thumbnail(rec.image_id) == first


# --- generate_image handles and output_path (P1-2) ---------------------------------


@pytest.fixture
def attach():
    """The engine's handle step (ImageEngine._assign_handle) over a metadata list."""
    from pathlib import Path

    from nanobanana_mcp_server.engine import ImageEngine

    def use(s: ImageStore):
        engine = ImageEngine({}, output_dir=str(s.root), store=s)

        def _attach(metadata, *, output_path=None, kind, prompt, model_id, params):
            for meta in metadata:
                if not isinstance(meta, dict):
                    continue
                path = meta["full_path"]
                meta["image_id"], meta["uri"] = engine._assign_handle(
                    path,
                    Path(path).read_bytes(),
                    user_owned=bool(output_path) or bool(meta.get("output_path_used")),
                    kind=kind,
                    prompt=prompt,
                    params=params,
                    model_id=model_id,
                )

        return _attach

    return use


def test_output_path_inside_root_survives_expiry(root: Path, clock: Clock, attach) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    user_file = root / "exports" / "final_logo.png"
    user_file.parent.mkdir(parents=True)
    user_file.write_bytes(png(color=(3, 3, 3)))
    meta = [{"full_path": str(user_file), "output_path_used": True}, "not-a-dict"]
    attach(s)(
        meta, output_path=str(user_file), kind="generated", prompt="logo", model_id="m", params={}
    )
    rec = s.get(meta[0]["image_id"])
    assert rec is not None and meta[0]["uri"] == rec.uri
    assert rec.storage_key != "exports/final_logo.png"  # a managed copy, not the user file
    assert not s.state.has_storage_key("exports/final_logo.png")

    clock.now = T0 + timedelta(days=2)
    assert s.purge_expired() == 1
    s.check_consistency()
    assert user_file.read_bytes() == png(color=(3, 3, 3))
    assert not (root / rec.storage_key).exists()


def test_output_path_outside_root_gets_managed_copy(
    tmp_path: Path, root: Path, clock: Clock, attach
) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    user_file = tmp_path / "desk" / "pic.png"
    user_file.parent.mkdir()
    user_file.write_bytes(png())
    meta = [{"full_path": str(user_file)}]
    attach(s)(
        meta, output_path=str(user_file), kind="generated", prompt="p", model_id=None, params={}
    )
    rec = s.get(meta[0]["image_id"])
    assert rec is not None and not os.path.isabs(rec.storage_key)
    assert s.read_image(rec.image_id) == (png(), "image/png")
    clock.now = T0 + timedelta(days=2)
    assert s.purge_expired() == 1
    assert user_file.is_file()


def test_service_file_in_root_is_registered_in_place(root: Path, attach) -> None:
    s = ImageStore(root)
    own = root / "gen_1.png"
    own.write_bytes(png())
    meta = [{"full_path": str(own)}]
    attach(s)(meta, output_path=None, kind="generated", prompt="p", model_id=None, params={})
    rec = s.get(meta[0]["image_id"])
    assert rec is not None and rec.storage_key == "gen_1.png"
