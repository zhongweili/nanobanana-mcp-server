"""``list_images`` and ``delete_images`` (design 3.6, 0.6 T7).

Everything runs on fake Gemini models with the store rooted in ``tmp_path/out``
(the engine's output directory, as in production). The deletion gate is tested
from both sides: what must be deleted (rows, files this service wrote, their
thumbnails) and what must never be (``output_path`` files, import sources, 0.4.x
files, anything outside the root, symlink targets, ``state.db`` and its WAL/SHM).
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import itertools
import json
import os
from pathlib import Path
from typing import Any

from fastmcp import Client
from mcp.shared.exceptions import MCPError
from mcp.types import ResourceLink, TextContent
import pytest

from nanobanana_mcp_server.store import (
    DeleteReport,
    ImageRecord,
    ImageStore,
    format_ts,
    new_image_id,
)
from tests._fakes import FakeModels, image_response, png_bytes, tool_app

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

T0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "out"


@pytest.fixture
def store(root: Path, clock: Clock):
    s = ImageStore(root, clock=clock)
    yield s
    s.close()


def distinct_models() -> FakeModels:
    """Each request returns different bytes.

    The engine names files ``<tier>_<second>_<md5 of bytes>``: identical images in
    the same second land in one file shared by two handles (see
    ``test_a_file_shared_by_two_handles_goes_with_the_last_one``). Real Gemini
    output differs per call; so does this fake.
    """
    counter = itertools.count(1)
    return FakeModels(default=lambda: image_response(
        png_bytes((8, 8), (next(counter) % 256, 20, 30))))


def app_for(tmp_path: Path, store: ImageStore | None) -> Any:
    server, _ = tool_app(tmp_path, store=store, models=distinct_models())
    return server


@pytest.fixture
def app(tmp_path: Path, store: ImageStore):
    return app_for(tmp_path, store)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A user directory outside the storage root (inside the allowed dirs)."""
    d = tmp_path / "user"
    d.mkdir()
    return d


async def call(server: Any, name: str, args: dict[str, Any]) -> Any:
    async with Client(server) as client:
        return await client.call_tool(name, args, raise_on_error=False)


async def generate(server: Any, **args: Any) -> dict[str, Any]:
    result = await call(server, "generate_image", {"prompt": "a red cube", **args})
    assert result.is_error is False, result.content
    return result.structured_content["images"][0]


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error is True
    return json.loads(result.content[0].text)["error"]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root: Path) -> dict[str, str]:
    """Every regular file under ``root`` (no symlinks followed) and its hash, minus the db."""
    out: dict[str, str] = {}
    for dirpath, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if rel.casefold().startswith(".nanobanana/state.db") or p.is_symlink():
                continue
            out[rel] = digest(p)
    return out


def forged_row(store: ImageStore, key: str, *, kind: str = "generated", owner: str = "local",
               thumb: str | None = None, created: datetime | None = None) -> str:
    """A row as only a bug or a tampered database could produce it."""
    rec = ImageRecord(
        image_id=new_image_id(), owner=owner, kind=kind, storage_key=key, sha256="0" * 64,
        mime_type="image/png", created_at=format_ts(created or store.clock()), thumb_key=thumb,
        size_bytes=1,
    )
    store.state.insert_image(rec)
    return rec.image_id


# --- list_images -----------------------------------------------------------------------------


async def test_empty_store_lists_nothing(app: Any) -> None:
    result = await call(app, "list_images", {})
    assert result.is_error is False
    assert result.structured_content == {
        "images": [], "next_cursor": None, "total_count": 0, "total_bytes": 0, "warnings": [],
    }
    assert result.content[0].text.startswith("0 image(s) stored, 0 bytes.")


async def test_lists_newest_first_and_pages_with_the_cursor(
    app: Any, store: ImageStore, clock: Clock
) -> None:
    ids = []
    for _ in range(5):
        ids.append((await generate(app, preview="none"))["image_id"])
        clock.advance(minutes=1)
    newest_first = list(reversed(ids))
    total_bytes = sum(store.get(i).size_bytes for i in ids)

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        args: dict[str, Any] = {"limit": 2}
        if cursor:
            args["cursor"] = cursor
        page = (await call(app, "list_images", args)).structured_content
        assert (page["total_count"], page["total_bytes"]) == (5, total_bytes)
        seen += [i["image_id"] for i in page["images"]]
        cursor = page["next_cursor"]
        pages += 1
        if cursor is None:
            break
    assert seen == newest_first
    assert pages == 3


async def test_same_second_images_page_without_gaps_or_repeats(app: Any) -> None:
    # The clock does not move: created_at ties are broken by image_id.
    ids = {(await generate(app, preview="none"))["image_id"] for _ in range(5)}
    seen: list[str] = []
    cursor = None
    while True:
        args: dict[str, Any] = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = (await call(app, "list_images", args)).structured_content
        seen += [i["image_id"] for i in page["images"]]
        if not (cursor := page["next_cursor"]):
            break
    assert sorted(seen) == sorted(ids) and len(seen) == 5


async def test_kind_filter_and_totals_per_kind(app: Any, outside: Path) -> None:
    gen = await generate(app, preview="none")
    src = outside / "src.png"
    src.write_bytes(png_bytes((9, 9), (1, 1, 1)))
    edit = await call(app, "edit_image", {"image": str(src), "instruction": "bluer",
                                          "preview": "none"})
    edited_id = edit.structured_content["images"][0]["image_id"]
    imported_id = edit.structured_content["inputs"][0]["image_id"]
    by_kind = {}
    for kind in ("all", "generated", "edited", "imported"):
        page = (await call(app, "list_images", {"kind": kind})).structured_content
        by_kind[kind] = ([i["image_id"] for i in page["images"]], page["total_count"])
    assert by_kind["generated"] == ([gen["image_id"]], 1)
    assert by_kind["edited"] == ([edited_id], 1)
    assert by_kind["imported"] == ([imported_id], 1)
    assert by_kind["all"][1] == 3


async def test_entries_are_image_objects_with_local_path_and_resource_links(app: Any) -> None:
    gen = await generate(app, preview="none")
    result = await call(app, "list_images", {})
    (image,) = result.structured_content["images"]
    assert image["image_id"] == gen["image_id"]
    assert image["uri"] == f"nanobanana://images/{gen['image_id']}"
    assert image["path"] == gen["path"] and Path(image["path"]).is_file()
    assert set(image) == {"image_id", "uri", "mime_type", "width", "height", "size_bytes",
                          "kind", "parent_ids", "created_at", "expires_at", "path",
                          "download_url"}
    text, link = result.content
    assert isinstance(text, TextContent) and gen["image_id"] in text.text
    assert isinstance(link, ResourceLink) and str(link.uri) == image["uri"]


def _cursor(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


@pytest.mark.parametrize("cursor", [
    "not-a-cursor", "%%%", _cursor("x"), _cursor(["2026-11-01T12:00:00Z"]),
    _cursor(["yesterday", "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"]),
    _cursor(["2026-11-01T12:00:00Z", "img_../../state.db"]),
    _cursor(["2026-11-01T12:00:00Z", "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", "extra"]),
    # R-T-P11-008 P3-4: only the canonical two-string list is a cursor.
    _cursor(["2026-1-1T1:2:3Z", "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"]),
    _cursor({"2026-11-01T12:00:00Z": 1, "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A": 2}),
    _cursor([20261101, "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"]),
    _cursor(["2026-11-01T12:00:00Z", ["img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"]]),
])
async def test_bad_cursor_is_invalid_argument_without_echo(app: Any, cursor: str) -> None:
    result = await call(app, "list_images", {"cursor": cursor})
    err = error_of(result)
    assert err["code"] == "invalid_argument"
    assert cursor not in result.content[0].text


@pytest.mark.parametrize("args", [{"limit": 0}, {"limit": 101}, {"kind": "deleted"},
                                  {"cursor": "x" * 513}])
async def test_list_arguments_outside_the_schema_are_rejected(app: Any, args: dict) -> None:
    result = await call(app, "list_images", args)
    assert result.is_error is True
    assert "validation error" in result.content[0].text.lower()


async def test_expired_images_are_not_listed(tmp_path: Path, clock: Clock) -> None:
    store = ImageStore(tmp_path / "out", retention_days=1, clock=clock)
    try:
        server = app_for(tmp_path, store)
        await generate(server, preview="none")
        assert (await call(server, "list_images", {})).structured_content["total_count"] == 1
        clock.advance(days=2)
        page = (await call(server, "list_images", {})).structured_content
    finally:
        store.close()
    assert (page["total_count"], page["images"]) == (0, [])


async def test_other_owners_are_not_listed(app: Any, store: ImageStore) -> None:
    forged_row(store, "2026-11-01/alice.png", owner="alice")
    page = (await call(app, "list_images", {})).structured_content
    assert (page["total_count"], page["images"]) == (0, [])


async def test_without_a_store_lists_nothing_with_a_warning(tmp_path: Path) -> None:
    server = app_for(tmp_path, None)
    result = await call(server, "list_images", {})
    assert result.is_error is False
    assert result.structured_content["images"] == []
    assert "unavailable" in result.structured_content["warnings"][0]


# --- delete_images: what is deleted ---------------------------------------------------------


async def test_dry_run_is_the_default_and_changes_nothing(app: Any, root: Path,
                                                          store: ImageStore) -> None:
    gen = await generate(app)  # thumbnail preview: the store keeps a thumbnail too
    rec = store.get(gen["image_id"])
    assert rec is not None and rec.thumb_key
    before = tree(root)
    result = await call(app, "delete_images", {"image_ids": [gen["image_id"]]})
    body = result.structured_content
    assert body["dry_run"] is True and body["deleted"] == [gen["image_id"]]
    expected = rec.size_bytes + (root / rec.thumb_key).stat().st_size
    assert body["freed_bytes"] == expected
    assert tree(root) == before
    assert store.get(gen["image_id"]) is not None
    assert "Nothing was deleted" in result.content[0].text


async def test_delete_removes_row_file_and_thumbnail(app: Any, root: Path,
                                                     store: ImageStore) -> None:
    keep = await generate(app)
    gen = await generate(app)
    rec = store.get(gen["image_id"])
    original, thumb = Path(gen["path"]), root / rec.thumb_key
    freed = original.stat().st_size + thumb.stat().st_size
    result = await call(app, "delete_images", {"image_ids": [gen["image_id"]],
                                               "dry_run": False})
    body = result.structured_content
    assert (body["deleted"], body["freed_bytes"], body["files_kept"]) == (
        [gen["image_id"]], freed, [])
    assert not original.exists() and not thumb.exists()
    assert store.state.get_image(gen["image_id"]) is None
    assert Path(keep["path"]).is_file() and store.get(keep["image_id"]) is not None
    async with Client(app) as client:
        with pytest.raises(MCPError):
            await client.read_resource(f"nanobanana://images/{gen['image_id']}")
    listed = (await call(app, "list_images", {})).structured_content
    assert [i["image_id"] for i in listed["images"]] == [keep["image_id"]]


async def test_deleting_again_is_not_found_and_changes_nothing(app: Any, root: Path) -> None:
    gen = await generate(app)
    other = await generate(app)
    args = {"image_ids": [gen["image_id"]], "dry_run": False}
    await call(app, "delete_images", args)
    before = tree(root)
    again = (await call(app, "delete_images", args)).structured_content
    assert (again["deleted"], again["not_found"], again["freed_bytes"]) == (
        [], [gen["image_id"]], 0)
    assert tree(root) == before and Path(other["path"]).is_file()


async def test_unknown_well_formed_id_is_not_found(app: Any, root: Path) -> None:
    await generate(app)
    before = tree(root)
    unknown = new_image_id()
    body = (await call(app, "delete_images", {"image_ids": [unknown],
                                              "dry_run": False})).structured_content
    assert (body["deleted"], body["not_found"], body["freed_bytes"]) == ([], [unknown], 0)
    assert tree(root) == before


async def test_duplicate_ids_are_deleted_once(app: Any) -> None:
    gen = await generate(app)
    body = (await call(app, "delete_images", {"image_ids": [gen["image_id"]] * 3,
                                              "dry_run": False})).structured_content
    assert body["deleted"] == [gen["image_id"]] and body["not_found"] == []


async def test_older_than_days_deletes_only_older_images(app: Any, store: ImageStore,
                                                         clock: Clock) -> None:
    old = await generate(app)
    clock.advance(days=10)
    new = await generate(app)
    dry = (await call(app, "delete_images", {"older_than_days": 5})).structured_content
    assert dry["deleted"] == [old["image_id"]] and dry["dry_run"] is True
    assert store.get(old["image_id"]) is not None
    done = (await call(app, "delete_images", {"older_than_days": 5,
                                              "dry_run": False})).structured_content
    assert done["deleted"] == [old["image_id"]]
    assert store.get(old["image_id"]) is None and not Path(old["path"]).exists()
    assert store.get(new["image_id"]) is not None and Path(new["path"]).is_file()


async def test_ids_and_age_together_delete_only_the_listed_old_ones(
    app: Any, store: ImageStore, clock: Clock
) -> None:
    old_listed = await generate(app)
    old_unlisted = await generate(app)
    clock.advance(days=10)
    new_listed = await generate(app)
    body = (await call(app, "delete_images", {
        "image_ids": [old_listed["image_id"], new_listed["image_id"]],
        "older_than_days": 5, "dry_run": False,
    })).structured_content
    assert body["deleted"] == [old_listed["image_id"]]
    assert body["skipped"] == [new_listed["image_id"]]
    assert store.get(old_unlisted["image_id"]) is not None
    assert store.get(new_listed["image_id"]) is not None


@pytest.mark.parametrize("args", [{}, {"image_ids": []}, {"dry_run": False},
                                  {"image_ids": [], "dry_run": False}])
async def test_a_filter_is_required(app: Any, root: Path, args: dict) -> None:
    await generate(app)
    before = tree(root)
    result = await call(app, "delete_images", args)
    assert error_of(result)["code"] == "invalid_argument"
    assert tree(root) == before


@pytest.mark.parametrize("args", [
    {"image_ids": [new_image_id() for _ in range(101)]},
    {"older_than_days": 0}, {"older_than_days": -1}, {"older_than_days": 36501},
])
async def test_delete_arguments_outside_the_schema_are_rejected(app: Any, args: dict) -> None:
    result = await call(app, "delete_images", args)
    assert result.is_error is True
    assert "validation error" in result.content[0].text.lower()


async def test_expired_ids_are_not_found(tmp_path: Path, clock: Clock) -> None:
    store = ImageStore(tmp_path / "out", retention_days=1, clock=clock)
    try:
        server = app_for(tmp_path, store)
        gen = await generate(server)
        clock.advance(days=2)
        body = (await call(server, "delete_images", {"image_ids": [gen["image_id"]],
                                                     "dry_run": False})).structured_content
    finally:
        store.close()
    assert body["not_found"] == [gen["image_id"]] and body["deleted"] == []


# --- delete_images: what is never deleted ----------------------------------------------------


@pytest.mark.parametrize("bad_id", [
    "../.nanobanana/state.db",
    ".nanobanana/state.db",
    "img_../../../etc/passwd",
    "img_7k3m9q2xvb4nh8tr6wdj5yce1a",  # lower case is not the canonical form
    "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1U",  # U is not a Crockford digit
    "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1",   # 25 characters
    " img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A",
    "/etc/passwd",
    "",
])
async def test_forged_ids_are_rejected_before_anything_runs(app: Any, root: Path,
                                                            bad_id: str) -> None:
    await generate(app)
    before = tree(root)
    result = await call(app, "delete_images", {"image_ids": [bad_id], "dry_run": False})
    assert result.is_error is True
    assert "validation error" in result.content[0].text.lower()
    assert tree(root) == before


@pytest.mark.parametrize("bad_id", ["../.nanobanana/state.db", "img_../../x", "IMG_x", "",
                                    "img_7k3m9q2xvb4nh8tr6wdj5yce1a"])
def test_store_treats_forged_ids_as_not_found(store: ImageStore, root: Path,
                                              bad_id: str) -> None:
    rec = store.store_bytes(png_bytes(), prompt="keep")
    before = tree(root)
    report = store.delete_images([bad_id], dry_run=False)
    assert report == DeleteReport(dry_run=False, not_found=[bad_id])
    assert tree(root) == before and store.get(rec.image_id) is not None


async def test_output_path_file_survives_deleting_its_handle(app: Any, outside: Path,
                                                             store: ImageStore) -> None:
    target = outside / "mine.png"
    gen = await generate(app, output_path=str(target))
    assert gen["output_file"] == str(target) and target.is_file()
    managed = Path(gen["path"])
    assert managed != target and managed.is_file()
    user_bytes = digest(target)
    body = (await call(app, "delete_images", {"image_ids": [gen["image_id"]],
                                              "dry_run": False})).structured_content
    assert body["deleted"] == [gen["image_id"]] and body["files_kept"] == []
    assert not managed.exists()  # the store's own copy is gone
    assert target.is_file() and digest(target) == user_bytes  # the caller's file is not


async def test_import_source_file_survives_deleting_the_imported_handle(
    app: Any, outside: Path, store: ImageStore
) -> None:
    src = outside / "source.png"
    src.write_bytes(png_bytes((12, 12), (5, 6, 7)))
    gen = await call(app, "generate_image", {"prompt": "x", "reference_images": [str(src)]})
    imported_id = gen.structured_content["inputs"][0]["image_id"]
    managed = store.root / store.get(imported_id).storage_key
    body = (await call(app, "delete_images", {"image_ids": [imported_id],
                                              "dry_run": False})).structured_content
    assert body["deleted"] == [imported_id] and body["files_kept"] == []
    assert not managed.exists()
    assert src.read_bytes() == png_bytes((12, 12), (5, 6, 7))


async def test_legacy_imported_file_stays_and_only_its_handle_goes(
    tmp_path: Path, clock: Clock
) -> None:
    root = tmp_path / "out"
    legacy = root / "temp_images"
    legacy.mkdir(parents=True)
    old = legacy / "old.png"
    old.write_bytes(png_bytes())
    (legacy / "image_registry.json").write_text(json.dumps(
        {"old": {"full_path": str(old), "created_at": 1750000000.0, "metadata": {}}}))
    store = ImageStore.open(root, clock=clock)
    try:
        server = app_for(tmp_path, store)
        (image,) = (await call(server, "list_images", {})).structured_content["images"]
        dry = (await call(server, "delete_images", {"image_ids": [image["image_id"]]})
               ).structured_content
        body = (await call(server, "delete_images", {"image_ids": [image["image_id"]],
                                                     "dry_run": False})).structured_content
        assert store.get(image["image_id"]) is None
    finally:
        store.close()
    assert dry["files_kept"] == [image["image_id"]] and dry["freed_bytes"] == 0
    assert body["deleted"] == [image["image_id"]]
    assert body["files_kept"] == [image["image_id"]] and body["freed_bytes"] == 0
    assert old.read_bytes() == png_bytes()


async def test_symlink_in_place_of_the_image_is_not_followed(
    app: Any, store: ImageStore, outside: Path
) -> None:
    victim = outside / "victim.png"
    victim.write_bytes(b"precious")
    gen = await generate(app)
    original = Path(gen["path"])
    original.unlink()
    original.symlink_to(victim)
    body = (await call(app, "delete_images", {"image_ids": [gen["image_id"]],
                                              "dry_run": False})).structured_content
    assert body["deleted"] == [gen["image_id"]]
    assert body["files_kept"] == [gen["image_id"]]  # the link was left alone
    assert victim.read_bytes() == b"precious"
    assert original.is_symlink()
    assert store.state.get_image(gen["image_id"]) is None


async def test_symlinked_directory_in_the_key_is_not_followed(
    app: Any, store: ImageStore, outside: Path
) -> None:
    # An imported source is a managed copy under YYYY-MM-DD/; swap that directory
    # for a link to a user directory holding a file of the same name.
    src = outside / "source.png"
    src.write_bytes(png_bytes((10, 10), (3, 3, 3)))
    gen = await call(app, "generate_image", {"prompt": "x", "reference_images": [str(src)]})
    imported_id = gen.structured_content["inputs"][0]["image_id"]
    key = store.get(imported_id).storage_key
    day_dir = store.root / key.split("/")[0]
    decoy = outside / "decoy"
    decoy.mkdir()
    (decoy / Path(key).name).write_bytes(b"user file")
    for child in day_dir.iterdir():
        child.unlink()
    day_dir.rmdir()
    day_dir.symlink_to(decoy, target_is_directory=True)
    body = (await call(app, "delete_images", {"image_ids": [imported_id],
                                              "dry_run": False})).structured_content
    assert body["deleted"] == [imported_id]
    assert (decoy / Path(key).name).read_bytes() == b"user file"


@pytest.mark.parametrize("key", [
    ".nanobanana/state.db",
    ".nanobanana/state.db-wal",
    ".nanobanana/state.db-shm",
    ".NANOBANANA/STATE.DB",
    ".Nanobanana/State.db-WAL",
])
def test_rows_pointing_at_the_database_never_delete_it(store: ImageStore, root: Path,
                                                       key: str) -> None:
    store.state.journal_mode()  # make sure the WAL and SHM exist
    db_files = {p.name: p.stat().st_ino for p in (root / ".nanobanana").iterdir()
                if p.name.startswith("state.db")}
    assert "state.db" in db_files
    image_id = forged_row(store, key, thumb=key)
    report = store.delete_images([image_id], dry_run=False)
    assert report.deleted == [image_id] and report.freed_bytes == 0
    after = {p.name: p.stat().st_ino for p in (root / ".nanobanana").iterdir()
             if p.name.startswith("state.db")}
    assert after == db_files
    assert store.state.get_image(image_id) is None  # the database still works


@pytest.mark.parametrize("make_key", [
    lambda victim, root: "../user/victim.png",
    lambda victim, root: "sub/../../user/victim.png",
    lambda victim, root: str(victim),  # absolute
    lambda victim, root: "./../user/victim.png",
])
def test_rows_pointing_outside_the_root_never_delete_there(
    store: ImageStore, root: Path, outside: Path, make_key: Any
) -> None:
    victim = outside / "victim.png"
    victim.write_bytes(b"precious")
    image_id = forged_row(store, make_key(victim, root), thumb="../user/victim.png")
    dry = store.delete_images([image_id], dry_run=True)
    report = store.delete_images([image_id], dry_run=False)
    assert dry.freed_bytes == 0 and report.freed_bytes == 0
    assert report.deleted == [image_id] and report.files_kept == [image_id]
    assert victim.read_bytes() == b"precious"


def test_rows_pointing_into_the_state_dir_never_delete_there(store: ImageStore,
                                                            root: Path) -> None:
    # A thumbnail of another image must not go because some row names it as original.
    other = store.store_bytes(png_bytes(), prompt="other")
    store.read_thumbnail(other.image_id)
    thumb_key = store.get(other.image_id).thumb_key
    image_id = forged_row(store, thumb_key)
    report = store.delete_images([image_id], dry_run=False)
    assert report.deleted == [image_id] and report.files_kept == [image_id]
    assert (root / thumb_key).is_file()


def test_other_owners_images_are_not_found(store: ImageStore, root: Path) -> None:
    alice = store.store_bytes(png_bytes(), prompt="alice", owner="alice")
    before = tree(root)
    report = store.delete_images([alice.image_id], dry_run=False, owner="local")
    assert report.not_found == [alice.image_id] and report.deleted == []
    by_age = store.delete_images(older_than_days=1, dry_run=False, owner="local")
    assert by_age.deleted == []
    assert tree(root) == before and store.get(alice.image_id) is not None


def test_a_file_shared_by_two_handles_goes_with_the_last_one(store: ImageStore,
                                                             root: Path) -> None:
    path = root / "shared.png"
    path.write_bytes(png_bytes())
    first = store.register_file(path, kind="generated")
    second = store.register_file(path, kind="generated")
    one = store.delete_images([first.image_id], dry_run=False)
    assert one.files_kept == [first.image_id] and path.is_file()
    two = store.delete_images([second.image_id], dry_run=False)
    assert two.files_kept == [] and two.freed_bytes == len(png_bytes())
    assert not path.exists()


def test_store_requires_a_filter(store: ImageStore) -> None:
    with pytest.raises(ValueError, match="image_ids"):
        store.delete_images([], older_than_days=None)


async def test_without_a_store_nothing_is_deleted_with_a_warning(tmp_path: Path) -> None:
    server = app_for(tmp_path, None)
    image_id = new_image_id()
    result = await call(server, "delete_images", {"image_ids": [image_id], "dry_run": False})
    body = result.structured_content
    assert (body["deleted"], body["not_found"]) == ([], [image_id])
    assert "unavailable" in body["warnings"][0]


# --- R-T-P11-008 carry-over fixes (0.6 T8) ---------------------------------------------------


def _shared_pair(store: ImageStore, root: Path) -> tuple[Path, str, str]:
    path = root / "shared.png"
    path.write_bytes(png_bytes())
    first = store.register_file(path, kind="generated")
    second = store.register_file(path, kind="generated")
    return path, first.image_id, second.image_id


def _outcome(report: DeleteReport) -> dict[str, Any]:
    return {k: v for k, v in report.__dict__.items() if k != "dry_run"}


@pytest.mark.parametrize("by_age", [False, True], ids=["by-id", "by-age"])
def test_dry_run_matches_the_real_run_for_a_file_shared_in_one_batch(
    store: ImageStore, root: Path, clock: Clock, by_age: bool
) -> None:
    # P2-1: the dry run said "both files kept, 0 bytes" while the real run unlinked it.
    path, first, second = _shared_pair(store, root)
    clock.advance(days=3)
    args: dict[str, Any] = {"older_than_days": 1} if by_age else {"image_ids": [first, second]}
    dry = store.delete_images(**args, dry_run=True)
    assert path.is_file() and store.get(first) and store.get(second)
    real = store.delete_images(**args, dry_run=False)
    assert _outcome(dry) == _outcome(real)
    assert sorted(real.deleted) == sorted([first, second])
    assert real.freed_bytes == len(png_bytes()) and len(real.files_kept) == 1
    assert not path.exists()


def test_state_delete_image_reports_whether_a_row_was_deleted(store: ImageStore) -> None:
    rec = store.store_bytes(png_bytes(), prompt="x")
    assert store.state.delete_image(rec.image_id) is True
    assert store.state.delete_image(rec.image_id) is False


def test_a_row_deleted_elsewhere_meanwhile_is_not_found_and_keeps_its_file(
    store: ImageStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P2-2: another process deleting the same row between the lookup and the delete.
    from nanobanana_mcp_server.store import StateStore

    rec = store.store_bytes(png_bytes(), prompt="x")
    other = StateStore(store.state.db_path)
    real_get = store.get

    def get_then_lose_the_race(image_id: str) -> Any:
        found = real_get(image_id)
        other.delete_image(image_id)
        return found

    monkeypatch.setattr(store, "get", get_then_lose_the_race)
    try:
        report = store.delete_images([rec.image_id], dry_run=False)
    finally:
        other.close()
    assert report.deleted == [] and report.not_found == [rec.image_id]
    assert report.freed_bytes == 0
    assert (root / rec.storage_key).is_file()


def test_two_connections_deleting_handles_of_one_file_remove_it_exactly_once(
    root: Path, clock: Clock
) -> None:
    # P2-2: row delete and the shared-file check share one BEGIN IMMEDIATE transaction,
    # so two processes cannot both see "another row still uses it" and orphan the file.
    import threading

    a = ImageStore(root, clock=clock)
    b = ImageStore(root, clock=clock)
    try:
        path, first, second = _shared_pair(a, root)
        barrier = threading.Barrier(2)
        reports: dict[str, DeleteReport] = {}

        def run(name: str, s: ImageStore, image_id: str) -> None:
            barrier.wait()
            reports[name] = s.delete_images([image_id], dry_run=False)

        threads = [threading.Thread(target=run, args=("a", a, first)),
                   threading.Thread(target=run, args=("b", b, second))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not path.exists()
        assert reports["a"].freed_bytes + reports["b"].freed_bytes == len(png_bytes())
        assert reports["a"].deleted == [first] and reports["b"].deleted == [second]
    finally:
        a.close()
        b.close()


def test_a_forged_thumb_key_of_another_image_is_not_deleted(store: ImageStore,
                                                            root: Path) -> None:
    # P3-1: only the row's own .nanobanana/thumbs/<image_id>.jpg goes with it.
    victim = store.store_bytes(png_bytes(), prompt="victim")
    store.read_thumbnail(victim.image_id)
    victim_thumb = store.get(victim.image_id).thumb_key
    mine = store.store_bytes(png_bytes((9, 9)), prompt="mine")
    store.state.set_thumb_key(mine.image_id, victim_thumb)
    dry = store.delete_images([mine.image_id], dry_run=True)
    report = store.delete_images([mine.image_id], dry_run=False)
    assert _outcome(dry) == _outcome(report)
    assert report.deleted == [mine.image_id]
    assert (root / victim_thumb).is_file()
    assert store.read_thumbnail(victim.image_id) is not None


def test_own_thumbnail_still_goes_with_its_row(store: ImageStore, root: Path) -> None:
    rec = store.store_bytes(png_bytes(), prompt="x")
    store.read_thumbnail(rec.image_id)
    thumb = root / ".nanobanana" / "thumbs" / f"{rec.image_id}.jpg"
    assert thumb.is_file()
    store.delete_images([rec.image_id], dry_run=False)
    assert not thumb.exists()


def test_expiry_purge_keeps_a_forged_thumb_key_of_another_image(root: Path,
                                                                 clock: Clock) -> None:
    s = ImageStore(root, retention_days=1, clock=clock)
    try:
        victim = s.register_file(_write(root / "keep.png"), kind="imported")  # never expires
        s.read_thumbnail(victim.image_id)
        victim_thumb = s.get(victim.image_id).thumb_key
        old = s.store_bytes(png_bytes((9, 9)), prompt="old")
        s.state.set_thumb_key(old.image_id, victim_thumb)
        clock.advance(days=2)
        assert s.purge_expired() == 1
        assert (root / victim_thumb).is_file()
    finally:
        s.close()


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes())
    return path


@pytest.mark.parametrize("make_key", [
    lambda victim: str(victim),  # absolute
    lambda victim: "../user/victim.png",
    lambda victim: "sub/../../user/victim.png",
])
def test_keys_outside_the_root_are_never_looked_up(
    store: ImageStore, root: Path, outside: Path, make_key: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P3-2: _present must not lstat paths outside the storage root.
    victim = outside / "victim.png"
    victim.write_bytes(b"precious")
    image_id = forged_row(store, make_key(victim))
    looked_up: list[str] = []
    real_lexists = os.path.lexists

    def spy(path: Any) -> bool:
        looked_up.append(os.fspath(path))
        return real_lexists(path)

    monkeypatch.setattr(os.path, "lexists", spy)
    report = store.delete_images([image_id], dry_run=False)
    assert report.files_kept == [image_id] and report.freed_bytes == 0
    assert all(Path(p).resolve().is_relative_to(root.resolve()) for p in looked_up)
    assert victim.read_bytes() == b"precious"
