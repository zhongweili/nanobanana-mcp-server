"""0.4.x migration (design 4.7): read-only import, once, files never moved or deleted."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.store import LEGACY_IMPORT_MARKER, ImageStore

pytestmark = pytest.mark.unit


def png(color: tuple[int, int, int] = (1, 2, 3)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 6), color).save(buf, format="PNG")
    return buf.getvalue()


def make_legacy_db(root: Path, rows: list[tuple[str, dict]]) -> Path:
    """Same schema as 0.4.x ImageDatabaseService."""
    db = root / "images.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE TABLE images (
                id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL,
                thumb_path TEXT NOT NULL, mime_type TEXT NOT NULL, width INTEGER NOT NULL,
                height INTEGER NOT NULL, size_bytes INTEGER NOT NULL, file_id TEXT,
                file_uri TEXT, expires_at TIMESTAMP, parent_file_id TEXT, metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""
        )
        for path, meta in rows:
            conn.execute(
                "INSERT INTO images (path, thumb_path, mime_type, width, height, size_bytes,"
                " file_id, metadata, created_at) VALUES (?, ?, 'image/png', 8, 6, 10,"
                " 'files/abc', ?, '2025-06-01 12:00:00')",
                (path, path + ".thumb.jpg", json.dumps(meta)),
            )
    return db


def make_registry(root: Path, entries: dict[str, str]) -> Path:
    reg_dir = root / "temp_images"
    reg_dir.mkdir(parents=True, exist_ok=True)
    data = {
        legacy_id: {
            "id": legacy_id,
            "filename": Path(full).name,
            "full_path": full,
            "thumbnail_path": full + "_thumb.jpg",
            "size_bytes": 10,
            "thumbnail_size_bytes": 5,
            "mime_type": "image/png",
            "created_at": 1750000000.0,
            "expires_at": 1750003600.0,
            "width": 8,
            "height": 6,
            "thumbnail_width": 4,
            "thumbnail_height": 3,
            "metadata": {"prompt": f"prompt {legacy_id}"},
        }
        for legacy_id, full in entries.items()
    }
    reg = reg_dir / "image_registry.json"
    reg.write_text(json.dumps(data))
    return reg


@pytest.fixture
def legacy_root(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "images"
    root.mkdir()
    flash = root / "gen_20250601_1.png"
    flash.write_bytes(png((10, 0, 0)))
    pro = root / "temp_images" / "pro_1.png"
    pro.parent.mkdir()
    pro.write_bytes(png((0, 10, 0)))
    outside = tmp_path / "custom" / "picked.png"  # 0.4.x output_path outside the root
    outside.parent.mkdir()
    outside.write_bytes(png((0, 0, 10)))
    gone = root / "deleted_by_user.png"  # recorded but no longer on disk

    db = make_legacy_db(
        root,
        [
            (str(flash), {"prompt": "flash banana"}),
            (str(outside), {"generation_prompt": "outside"}),
            (str(gone), {}),
            (str(pro), {"prompt": "dup listed in both sources"}),
        ],
    )
    reg = make_registry(root, {"abc": str(pro), "def": str(root / "temp_images" / "gone.png")})
    return {"root": root, "flash": flash, "pro": pro, "outside": outside, "db": db, "reg": reg}


def _snapshot(paths: list[Path]) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in paths}


def test_imports_existing_files_once(legacy_root: dict[str, Path]) -> None:
    root = legacy_root["root"]
    before = _snapshot([legacy_root[k] for k in ("flash", "pro", "outside", "db", "reg")])

    store = ImageStore(root)
    assert store.migrate_legacy() == 2  # flash, pro (deduped across sources); not outside

    rows = store.state.all_images()
    assert {r.kind for r in rows} == {"imported"}
    assert all(r.expires_at is None for r in rows)
    keys = {r.storage_key for r in rows}
    assert keys == {"gen_20250601_1.png", "temp_images/pro_1.png"}
    by_key = {r.storage_key: r for r in rows}
    assert by_key["gen_20250601_1.png"].prompt == "flash banana"
    assert by_key["gen_20250601_1.png"].created_at == "2025-06-01T12:00:00Z"

    # Files are neither moved, rewritten nor deleted; legacy stores are untouched.
    assert _snapshot(list(before)) == before
    marker = json.loads(store.state.get_meta(LEGACY_IMPORT_MARKER) or "{}")
    assert marker["imported"] == 2
    assert marker["skipped_outside_root"] == 1


def test_second_run_and_reopen_do_not_duplicate(legacy_root: dict[str, Path]) -> None:
    root = legacy_root["root"]
    store = ImageStore(root)
    assert store.migrate_legacy() == 2
    assert store.migrate_legacy() == 0
    store.close()

    reopened = ImageStore.open(root)
    assert len(reopened.state.all_images()) == 2


def test_interrupted_run_resumes_without_duplicates(legacy_root: dict[str, Path]) -> None:
    store = ImageStore(legacy_root["root"])
    already = store.register_file(legacy_root["flash"], kind="imported")
    assert store.migrate_legacy() == 1
    keys = [r.storage_key for r in store.state.all_images()]
    assert len(keys) == len(set(keys)) == 2
    assert store.get(already.image_id) is not None


def test_imported_files_survive_expiry_and_consistency(legacy_root: dict[str, Path]) -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 12, 1, tzinfo=UTC)]
    store = ImageStore(legacy_root["root"], retention_days=1, clock=lambda: now[0])
    store.startup()
    now[0] += timedelta(days=365)
    assert store.purge_expired() == 0
    store.check_consistency()
    assert len(store.state.all_images()) == 2
    for k in ("flash", "pro", "outside"):
        assert legacy_root[k].is_file()


def test_no_legacy_data_sets_marker(tmp_path: Path) -> None:
    store = ImageStore(tmp_path / "fresh")
    assert store.migrate_legacy() == 0
    assert store.state.get_meta(LEGACY_IMPORT_MARKER) is not None


def test_corrupt_legacy_sources_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "images"
    root.mkdir()
    (root / "images.db").write_bytes(b"not a database")
    (root / "temp_images").mkdir()
    (root / "temp_images" / "image_registry.json").write_text("{broken")
    store = ImageStore(root)
    assert store.migrate_legacy() == 0
    assert (root / "images.db").read_bytes() == b"not a database"


def test_non_image_legacy_entry_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "images"
    root.mkdir()
    txt = root / "notes.png"
    txt.write_text("not really a png")
    make_registry(root, {"x": str(txt)})
    store = ImageStore(root)
    assert store.migrate_legacy() == 0
    assert txt.read_text() == "not really a png"


# --- path bounds (R-T-P11-004-L1c P1-1) -----------------------------------------


def test_legacy_file_outside_root_is_not_imported(tmp_path: Path) -> None:
    root = tmp_path / "images"
    root.mkdir()
    secret = tmp_path / "home" / ".ssh" / "looks_like.png"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(png((1, 2, 3)))
    make_legacy_db(root, [(str(secret), {"prompt": "escape"})])
    store = ImageStore(root)
    assert store.migrate_legacy() == 0
    assert store.state.all_images() == []
    assert secret.read_bytes() == png((1, 2, 3))


def test_legacy_symlink_in_root_pointing_outside_is_not_imported(tmp_path: Path) -> None:
    root = tmp_path / "images"
    root.mkdir()
    target = tmp_path / "elsewhere.png"
    target.write_bytes(png((4, 5, 6)))
    link = root / "temp_images" / "linked.png"
    link.parent.mkdir()
    link.symlink_to(target)
    dir_link = root / "aliasdir"
    dir_link.symlink_to(tmp_path)  # a directory link leaving the root
    make_registry(root, {"a": str(link), "b": str(dir_link / "elsewhere.png")})
    store = ImageStore(root)
    assert store.migrate_legacy() == 0
    assert store.state.all_images() == []
    assert link.is_symlink() and target.is_file()


def test_legacy_relative_path_resolves_against_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "images"
    root.mkdir()
    inside = root / "rel" / "pic.png"
    inside.parent.mkdir()
    inside.write_bytes(png((7, 8, 9)))
    cwd = tmp_path / "cwd"
    (cwd / "rel").mkdir(parents=True)
    (cwd / "rel" / "pic.png").write_bytes(png((9, 9, 9)))  # must not be the one picked
    monkeypatch.chdir(cwd)
    make_legacy_db(root, [("rel/pic.png", {"prompt": "relative"}), ("../escape.png", {})])
    (tmp_path / "escape.png").write_bytes(png())
    store = ImageStore(root)
    assert store.migrate_legacy() == 1
    (rec,) = store.state.all_images()
    assert rec.storage_key == "rel/pic.png"
    found = store.read_image(rec.image_id)
    assert found is not None and found[0] == png((7, 8, 9))
