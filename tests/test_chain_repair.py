"""Tests for package-chain diagnosis and chain repair.

Covers the lost-intermediate-ZIP scenario from the issue:

* missing ZIPs are judged by the registered ``backups.package`` path and the
  status API reports exactly which link of the newest success chain is gone;
* the default download serves the newest backup with a *complete* chain;
* repair can base on the newest complete chain (value-diff freeze, which
  also covers blocks whose dirty flag was already cleared) or on zero;
* abort/retry re-resolves the baseline from the current chain;
* chain inspection never blocks block writes and post-start writes roll to
  the next attempt.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import threading
import time
import zipfile

from vdiskbackup.app import create_app
from vdiskbackup.db import BLOCK_COUNT, BLOCK_SIZE
from vdiskbackup import chain as chain_mod


def make_app(tmp_path, **kw):
    return create_app({
        "DATABASE": str(tmp_path / "vdisk.db"),
        "PACKAGES_DIR": str(tmp_path / "packages"),
        "TESTING": True,
        **kw,
    })


def hexblock(text: str) -> str:
    return (text.encode() + b"\x00" * BLOCK_SIZE)[:BLOCK_SIZE].hex()


def put(client, block_id: int, text: str):
    r = client.put(f"/api/block/{block_id}", json={"data": hexblock(text)})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def start(client, payload=None):
    r = client.post("/api/backup/start", json=payload or {"delay_ms": 0})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def wait_done(client, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = client.get("/api/status").get_json()
        if not st["state"]["busy"] and st["state"]["phase"] in (
            "success", "aborted", "failed"
        ):
            return st
        time.sleep(0.02)
    raise AssertionError("backup did not finish in time")


def get_package(client, backup_id=None, default=False):
    url = "/download" if default or backup_id is None else f"/download?id={backup_id}"
    r = client.get(url)
    assert r.status_code == 200, (r.status_code, r.data[:200])
    return zipfile.ZipFile(io.BytesIO(r.data)), r


def manifest(zf):
    return json.loads(zf.read("manifest.json"))


def bodies(zf, m):
    return {b["id"]: zf.read(b["file"]) for b in m["blocks"]}


def build_four_backups(c):
    """Linear chain 1..4 with disjoint block groups; package #2 is the one
    that will be 'lost'."""
    for bid, ids, tag in [
        (1, [10, 11], "B1"),
        (2, [20, 21], "B2"),
        (3, [30, 31], "B3"),
        (4, [40, 41], "B4"),
    ]:
        for i in ids:
            put(c, i, f"{tag}-{i}")
        st = start(c)
        assert st["latest_backup"]["id"] == bid
        done = wait_done(c)
        assert done["state"]["phase"] == "success", done["state"]


def delete_registered_package(app, backup_id: int) -> str:
    store = app.extensions["vdisk"]["store"]
    row = store.backup_by_id(backup_id)
    path = row["package"]
    assert path and os.path.exists(path)
    os.remove(path)
    return path


def assert_chain_matches_disk(app, backup_id: int) -> None:
    """Reconstruct the chain rooted at backup_id and compare every block."""
    store = app.extensions["vdisk"]["store"]
    rows = chain_mod.all_backup_rows(store)
    image = chain_mod.reconstruct_image(backup_id, rows)
    for i in range(BLOCK_COUNT):
        live = bytes(store.read_block(i)["body"])
        assert image[i] == live, f"chain #{backup_id} image mismatch at block {i}"


# ------------------------------------------------------------- chain diagnosis
def test_chain_report_flags_missing_middle_by_registered_path(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    registered = delete_registered_package(app, 2)

    ch = c.get("/api/status").get_json()["chain"]
    assert ch["latest_success_id"] == 4
    lc = ch["latest_chain"]
    assert lc["complete"] is False
    assert lc["reached_zero"] is True
    missing = lc["missing"]
    assert [m["id"] for m in missing] == [2]
    assert missing[0]["reason"] == "package-file-missing"
    assert missing[0]["package"] == registered  # judged by registered path
    assert missing[0]["file"] == "backup-2.zip"
    # Newest chain-complete top is #1 (chains of #2/#3/#4 all cross #2).
    assert ch["default_id"] == 1
    assert ch["complete_ids"] == [1]
    assert ch["chains"]["4"]["complete"] is False
    assert ch["chains"]["4"]["missing_ids"] == [2]
    assert ch["chains"]["1"]["complete"] is True

    # The page ships the diagnosis banner and baseline selector.
    page = c.get("/").get_data(as_text=True)
    assert 'id="chain-banner"' in page and 'id="baseline-mode"' in page
    js = c.get("/static/app.js").get_data(as_text=True)
    assert "renderChain" in js and "baseline-mode" in js
    css = c.get("/static/style.css").get_data(as_text=True)
    assert "chain-banner" in css


def test_default_download_skips_broken_tip_but_explicit_packages_stay(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    # Default download must be the newest *complete-chain* package (#1),
    # not the newest success (#4) whose chain crosses the missing #2.
    zf, resp = get_package(c, default=True)
    m = manifest(zf)
    assert m["backup_id"] == 1
    assert "backup-1.zip" in resp.headers["Content-Disposition"]
    assert sorted(bodies(zf, m)) == [10, 11]

    # The broken-tip ZIP itself is still on disk and explicitly downloadable
    # ("已有可用包照常下载"), even though its chain cannot be restored alone.
    zf4, _ = get_package(c, 4)
    m4 = manifest(zf4)
    assert m4["backup_id"] == 4 and m4["base_backup_id"] == 3
    assert sorted(bodies(zf4, m4)) == [40, 41]

    # The missing package id is explicitly 404 with a path diagnostic.
    r = c.get("/download?id=2")
    assert r.status_code == 404
    payload = r.get_json()
    assert payload["ok"] is False and "2" in payload["error"]


def test_registered_path_is_authoritative_not_guessed_name(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    put(c, 1, "keep-me")
    start(c)
    wait_done(c)
    store = app.extensions["vdisk"]["store"]
    orig = store.backup_by_id(1)["package"]
    alt_dir = tmp_path / "packages" / "alt"
    alt_dir.mkdir(parents=True, exist_ok=True)
    alt = alt_dir / "renamed-chain-link.zip"
    shutil.copyfile(orig, alt)
    os.remove(orig)
    with store.tx() as conn:
        conn.execute("UPDATE backups SET package=? WHERE id=1", (str(alt),))

    ch = c.get("/api/status").get_json()["chain"]
    assert ch["latest_chain"]["complete"] is True
    assert ch["files"]["1"]["path"] == str(alt)
    zf, _ = get_package(c, default=True)
    m = manifest(zf)
    assert m["backup_id"] == 1
    assert bodies(zf, m)[1].startswith(b"keep-me")


# --------------------------------------------------------------- repair flow
def test_chain_baseline_repair_exports_value_diffs_including_cleared_dirty(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    # All dirty flags were cleared by the four successful starts; the blocks
    # that only lived in missing #2 (20,21) and later links (30..41) are
    # clean again.  A dirty-only freeze would miss them.
    assert c.get("/api/disk").get_json()["dirty"] == 0

    st = start(c, {"delay_ms": 0, "baseline": "chain"})
    nb = st["latest_backup"]
    assert nb["id"] == 5
    assert nb["base_id"] == 1            # actual baseline number recorded
    assert nb["baseline_mode"] == "diff"
    done = wait_done(c)
    assert done["state"]["phase"] == "success", done["state"]

    zf, _ = get_package(c, 5)
    m = manifest(zf)
    # Same ZIP format, same manifest shape, actual baseline in the manifest.
    assert m["format"] == "vdisk-incremental-v1"
    assert m["backup_id"] == 5
    assert m["base_backup_id"] == 1
    assert m["base_kind"] == "backup"
    got = bodies(zf, m)
    assert sorted(got) == [20, 21, 30, 31, 40, 41]
    assert got[20].startswith(b"B2-20") and got[21].startswith(b"B2-21")
    assert got[30].startswith(b"B3-30") and got[40].startswith(b"B4-40")

    # The repaired chain 5 -> 1 -> 0 is complete and reproduces the disk at
    # the repair run's start (no writes happened during this fast export).
    ch = c.get("/api/status").get_json()["chain"]
    assert ch["latest_success_id"] == 5
    assert ch["latest_chain"]["complete"] is True
    assert [n["id"] for n in ch["latest_chain"]["nodes"] if n["kind"] == "backup"] == [5, 1]
    assert ch["default_id"] == 5
    assert_chain_matches_disk(app, 5)

    # And the default download now hands out the repaired self-consistent tip.
    zf_dl, resp = get_package(c, default=True)
    assert manifest(zf_dl)["backup_id"] == 5
    assert "backup-5.zip" in resp.headers["Content-Disposition"]


def test_auto_start_after_breakage_uses_newest_complete_chain(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    # Plain start with no baseline choice must NOT keep using broken #4.
    st = start(c, {"delay_ms": 0})
    nb = st["latest_backup"]
    assert nb["id"] == 5
    assert nb["base_id"] == 1
    assert nb["baseline_mode"] == "diff"
    wait_done(c)
    zf, _ = get_package(c, 5)
    m = manifest(zf)
    assert m["base_backup_id"] == 1
    assert sorted(bodies(zf, m)) == [20, 21, 30, 31, 40, 41]
    assert_chain_matches_disk(app, 5)


def test_zero_baseline_starts_new_self_contained_chain(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    st = start(c, {"delay_ms": 0, "baseline": "zero"})
    nb = st["latest_backup"]
    assert nb["id"] == 5 and nb["base_id"] == 0 and nb["baseline_mode"] == "diff"
    wait_done(c)
    zf, _ = get_package(c, 5)
    m = manifest(zf)
    assert m["base_backup_id"] == 0 and m["base_kind"] == "zero-disk"
    got = bodies(zf, m)
    # Every block differing from the all-zero baseline: all eight written.
    assert sorted(got) == [10, 11, 20, 21, 30, 31, 40, 41]
    assert got[10].startswith(b"B1-10") and got[41].startswith(b"B4-41")
    # The zero-based package alone (chain just #5 -> 0) restores the disk.
    assert_chain_matches_disk(app, 5)
    ch = c.get("/api/status").get_json()["chain"]
    assert ch["default_id"] == 5 and ch["latest_chain"]["complete"] is True


def test_no_complete_chain_default_download_404_then_zero_repair(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    for bid in (1, 2, 3, 4):
        delete_registered_package(app, bid)

    ch = c.get("/api/status").get_json()["chain"]
    assert ch["default_id"] is None
    assert ch["latest_chain"]["complete"] is False
    assert set(ch["latest_chain"]["missing_ids"]) == {1, 2, 3, 4}

    r = c.get("/download")
    assert r.status_code == 404
    assert "complete package chain" in r.get_json()["error"]
    assert c.get("/download?id=1").status_code == 404
    # Page still renders and offers the zero-disk escape hatch.
    assert 'id="baseline-mode"' in c.get("/").get_data(as_text=True)

    st = start(c, {"delay_ms": 0, "baseline": "zero"})
    assert st["latest_backup"]["base_id"] == 0
    wait_done(c)
    zf, _ = get_package(c, default=True)
    assert manifest(zf)["backup_id"] == 5
    assert_chain_matches_disk(app, 5)


# ------------------------------------------------------------- abort + retry
def test_abort_repair_then_retry_reselects_current_chain(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    # Repair attempt #5 with enough throttle to abort mid-export.
    r = start(c, {"delay_ms": 250, "baseline": "chain"})
    aborted_id = r["latest_backup"]["id"]
    assert aborted_id == 5 and r["latest_backup"]["base_id"] == 1
    time.sleep(0.2)
    ar = c.post("/api/backup/abort")
    assert ar.status_code == 200
    done = wait_done(c)
    assert done["state"]["phase"] == "aborted", done["state"]

    # Existing usable packages keep downloading; the aborted attempt has none.
    zf, _ = get_package(c, default=True)
    assert manifest(zf)["backup_id"] == 1
    assert c.get(f"/download?id={aborted_id}").status_code == 404

    # A write after the abort is part of the retry-start盘面.
    put(c, 50, "E-after-abort")

    # Retry with no explicit baseline: resolver re-reads the current chain
    # (still broken at #2 -> newest complete #1) and uses value-diff again.
    r = start(c, {"delay_ms": 0, "retry": True})
    nb = r["latest_backup"]
    assert nb["id"] == 6
    assert nb["base_id"] == 1
    assert nb["baseline_mode"] == "diff"
    done = wait_done(c)
    assert done["state"]["phase"] == "success", done["state"]

    zf, _ = get_package(c, 6)
    m = manifest(zf)
    got = bodies(zf, m)
    assert sorted(got) == [20, 21, 30, 31, 40, 41, 50]
    assert got[20].startswith(b"B2-20")
    assert got[50].startswith(b"E-after-abort")
    assert_chain_matches_disk(app, 6)
    # Freeze cleared dirty for the whole diff set; nothing remains dirty.
    assert c.get("/api/disk").get_json()["dirty"] == 0
    # The chain is healthy again and the default target is the retry tip.
    ch = c.get("/api/status").get_json()["chain"]
    assert ch["default_id"] == 6 and ch["latest_chain"]["complete"] is True


def test_failed_repair_retry_with_explicit_zero_choice(tmp_path, monkeypatch):
    """An export failure of a zero-chain rebuild is retryable with the same
    explicit strategy and keeps old packages downloadable."""
    import vdiskbackup.engine as engine

    app = make_app(tmp_path)
    c = app.test_client()
    put(c, 7, "zero-chain-block")
    start(c)
    wait_done(c)  # backup #1 healthy

    real_sha = engine._sha256_file

    def explode(_path):
        raise OSError("simulated zip failure")

    monkeypatch.setattr(engine, "_sha256_file", explode)
    r = start(c, {"delay_ms": 0, "baseline": "zero"})
    failed_id = r["latest_backup"]["id"]
    assert failed_id == 2 and r["latest_backup"]["base_id"] == 0
    done = wait_done(c)
    assert done["state"]["phase"] == "failed"
    assert "simulated zip failure" in done["state"]["error"]
    # Old healthy package still served by default (chain #1 complete).
    zf, _ = get_package(c, default=True)
    assert manifest(zf)["backup_id"] == 1
    monkeypatch.setattr(engine, "_sha256_file", real_sha)

    r = start(c, {"delay_ms": 0, "retry": True, "baseline": "zero"})
    assert r["latest_backup"]["id"] == 3
    assert r["latest_backup"]["base_id"] == 0
    wait_done(c)
    zf, _ = get_package(c, 3)
    m = manifest(zf)
    assert m["base_backup_id"] == 0
    assert sorted(bodies(zf, m)) == [7]
    assert_chain_matches_disk(app, 3)


# ------------------------------------------- concurrency / next-round window
def test_writes_during_chain_repair_are_frozen_out_and_roll_to_next(tmp_path):
    app = make_app(tmp_path)
    c1 = app.test_client()
    c2 = app.test_client()

    # #1: baseline chain link holding blocks 1..5.
    for i in range(1, 6):
        put(c1, i, f"base-{i}")
    start(c1)
    wait_done(c1)

    # #2: the link that will be lost, holding blocks 20..29.
    for n in range(10):
        put(c1, 20 + n, f"old-{n}")
    start(c1)
    wait_done(c1)
    delete_registered_package(app, 2)

    r = start(c1, {"delay_ms": 120, "baseline": "chain"})
    repair_id = r["latest_backup"]["id"]
    assert repair_id == 3

    errors = []

    def writer():
        try:
            for n in range(10):
                put(c2, 20 + n, f"during-{n}")   # overwrite frozen blocks
                put(c2, 60 + n, f"new-{n}")       # brand-new blocks
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    t.join()
    done = wait_done(c1)
    assert not errors
    assert done["state"]["phase"] == "success", done["state"]

    # Repair package #3 keeps the start-instant "old" values.
    zf, _ = get_package(c1, 3)
    m = manifest(zf)
    got = bodies(zf, m)
    assert sorted(got) == list(range(20, 30))
    for n in range(10):
        assert got[20 + n].startswith(f"old-{n}".encode())

    # The twenty post-start writes are dirty and drive the next classic
    # incremental, whose chain (#4 -> #3 -> #1) is complete.
    assert c1.get("/api/disk").get_json()["dirty"] >= 20
    r = start(c1, {"delay_ms": 0})
    assert r["latest_backup"]["base_id"] == 3
    assert r["latest_backup"]["baseline_mode"] == "dirty"
    wait_done(c1)
    zf2, _ = get_package(c1, 4)
    m2 = manifest(zf2)
    got2 = bodies(zf2, m2)
    assert sorted(got2) == list(range(20, 30)) + list(range(60, 70))
    for n in range(10):
        assert got2[20 + n].startswith(f"during-{n}".encode())
        assert got2[60 + n].startswith(f"new-{n}".encode())
    assert_chain_matches_disk(app, 4)


def test_invalid_baseline_is_rejected(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    r = c.post("/api/backup/start", json={"baseline": "totally-made-up"})
    assert r.status_code == 400
    assert "baseline" in r.get_json()["error"]
    # Nothing was started.
    st = c.get("/api/status").get_json()
    assert st["state"]["busy"] is False
    assert st["history"] == []


def test_explicit_baseline_id_and_aliases(tmp_path):
    app = make_app(tmp_path)
    c = app.test_client()
    build_four_backups(c)
    delete_registered_package(app, 2)

    # Integer baseline id #1 (chain complete) -> diff rebuild on #1.
    r = c.post("/api/backup/start", json={"delay_ms": 0, "baseline": 1})
    assert r.status_code == 200, r.get_json()
    nb = r.get_json()["latest_backup"]
    assert nb["id"] == 5 and nb["base_id"] == 1 and nb["baseline_mode"] == "diff"
    wait_done(c)
    zf, _ = get_package(c, 5)
    assert sorted(bodies(zf, manifest(zf))) == [20, 21, 30, 31, 40, 41]
    assert_chain_matches_disk(app, 5)

    # Explicit id whose chain is broken (#4 crosses missing #2) -> 409.
    r = c.post("/api/backup/start", json={"delay_ms": 0, "base_id": 4})
    assert r.status_code == 409
    err = r.get_json()["error"]
    assert "#4" in err and "不完整" in err and "#2" in err

    # String alias "full" maps to the zero-disk chain.
    r = c.post("/api/backup/start", json={"delay_ms": 0, "baseline": "full"})
    assert r.status_code == 200, r.get_json()
    nb = r.get_json()["latest_backup"]
    assert nb["id"] == 6 and nb["base_id"] == 0
    wait_done(c)
    zf, _ = get_package(c, 6)
    m = manifest(zf)
    assert m["base_backup_id"] == 0
    assert sorted(bodies(zf, m)) == [10, 11, 20, 21, 30, 31, 40, 41]


def test_chain_banner_payload_fields_for_page(tmp_path):
    """The page relies on stable chain payload field names."""
    app = make_app(tmp_path)
    c = app.test_client()
    put(c, 1, "only")
    start(c)
    wait_done(c)
    st = c.get("/api/status").get_json()
    ch = st["chain"]
    assert set(ch) >= {
        "latest_success_id", "latest_chain", "default_id", "default",
        "complete_ids", "chains", "files",
    }
    lc = ch["latest_chain"]
    assert set(lc) >= {"top_id", "complete", "nodes", "missing", "missing_ids"}
    node = lc["nodes"][0]
    assert set(node) >= {"id", "base_id", "package", "file", "exists", "reason"}
    assert ch["default"]["id"] == 1
    # Status convenience aliases and the standalone chain endpoint agree.
    assert st["chain_complete"] is True
    assert st["chain_missing"] == []
    assert st["default_download_id"] == 1
    chain_api = c.get("/api/chain").get_json()
    assert chain_api["ok"] is True
    assert chain_api["chain"]["default_id"] == 1
