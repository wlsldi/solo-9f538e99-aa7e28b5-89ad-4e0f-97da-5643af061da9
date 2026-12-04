"""Flask application for the virtual disk + incremental online backup demo.

HTTP surface
------------
GET  /                     HTML console
GET  /api/disk             block list, dirty flags, revision counters
GET  /api/block/<id>       one block, hex + legible body
PUT  /api/block/<id>       write one block (JSON {"data": "..."} or raw body)
POST /api/backup/start     start one backup (single-flight), optional delay_ms/retry
                           and baseline: "auto" (chain-aware default) | "chain"
                           (newest complete chain, value-diff rebuild) | "zero"
                           (fresh all-zero chain) | an integer backup id
POST /api/backup/delay     change per-block throttle of the running export
POST /api/backup/pause     pause the running export
POST /api/backup/resume    resume a paused export
POST /api/backup/abort     abort the running export (keeps the old package)
GET  /api/status           live export progress + metrics + chain report + download
GET  /api/chain            package-chain integrity report (registered paths)
GET  /download[?id=N]      default = newest backup with a complete chain;
                           ?id=N downloads that specific existing package
"""

from __future__ import annotations

import base64
import os
import re
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
)
from werkzeug.exceptions import BadRequest

from .db import BLOCK_COUNT, BLOCK_SIZE, Store
from .engine import BackupManager
from . import chain

def create_app(config: dict[str, Any] | None = None) -> Flask:
    cfg = {
        "DATABASE": os.environ.get("VDISK_DB", "/data/vdisk.db"),
        "PACKAGES_DIR": os.environ.get("VDISK_PACKAGES", "/data/packages"),
        "MAX_CONTENT_LENGTH": BLOCK_SIZE * 4,
    }
    if config:
        cfg.update(config)

    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(cfg)

    db_path = app.config["DATABASE"]
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    store = Store(db_path)
    store.initialise()
    packages_dir = Path(app.config["PACKAGES_DIR"])
    manager = BackupManager(store, packages_dir)

    app.extensions["vdisk"] = {"store": store, "manager": manager}

    # ---------------------------------------------------------------- helpers
    def _json() -> dict[str, Any]:
        try:
            data = request.get_json(silent=True)
        except BadRequest:
            data = None
        return data if isinstance(data, dict) else {}

    def _error(status: int, msg: str, **extra: Any):
        payload = {"ok": False, "error": msg}
        payload.update(extra)
        return jsonify(payload), status

    def _parse_body() -> bytes:
        """Accept raw bytes or hex/base64/zero form in JSON."""
        if request.is_json:
            data = _json()
            if "data" in data:
                raw = data["data"]
                if not isinstance(raw, str):
                    raise ValueError("data must be a string")
                return _decode_block_text(raw)
            return b""
        if request.data:
            return request.get_data(cache=False, as_text=False)
        return b""

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            block_count=BLOCK_COUNT,
            block_size=BLOCK_SIZE,
        )

    # ------------------------------------------------------------------- API
    @app.get("/api/disk")
    def api_disk():
        stats = store.disk_stats()
        return jsonify({
            "ok": True,
            "block_count": stats["block_count"],
            "block_size": stats["block_size"],
            "dirty": stats["dirty"],
            "written": stats["written"],
            "revisions": stats["revisions"],
            "blocks": stats["blocks"],
        })

    @app.get("/api/block/<int:block_id>")
    def api_get_block(block_id: int):
        if not 0 <= block_id < BLOCK_COUNT:
            return _error(404, f"block id out of range 0..{BLOCK_COUNT - 1}")
        row = store.read_block(block_id)
        if row is None:
            return _error(404, "block not found")
        body = bytes(row["body"])
        return jsonify({
            "ok": True,
            "block_id": block_id,
            "rev": row["rev"],
            "dirty": bool(row["dirty"]),
            "updated_at": row["updated_at"],
            "size": len(body),
            "non_zero_bytes": sum(1 for b in body if b != 0),
            "hex": body.hex(),
            "preview": _preview(body),
        })

    @app.put("/api/block/<int:block_id>")
    def api_put_block(block_id: int):
        if not 0 <= block_id < BLOCK_COUNT:
            return _error(404, f"block id out of range 0..{BLOCK_COUNT - 1}")
        try:
            body = _parse_body()
        except ValueError as exc:
            return _error(400, str(exc))
        if len(body) != BLOCK_SIZE:
            return _error(
                400,
                f"body must be exactly {BLOCK_SIZE} bytes (got {len(body)})",
            )
        try:
            result = store.write_block(block_id, body)
        except KeyError:
            return _error(404, "block not found")
        return jsonify({"ok": True, **result})

    # --------------------------------------------------------------- backups
    @app.post("/api/backup/start")
    def api_backup_start():
        data = _json()
        try:
            delay_ms = int(data.get("delay_ms", 0) or 0)
        except (TypeError, ValueError):
            return _error(400, "delay_ms must be an integer")
        retry = bool(data.get("retry", False))
        # Baseline selection: the page sends "auto"|"chain"|"zero"; the API
        # also accepts an explicit backup id (baseline/base/base_id/...).
        baseline: str | int | None = None
        explicit_id = (
            data.get("base_id")
            if data.get("base_id") is not None
            else data.get("baseline_id", data.get("baseline_backup_id"))
        )
        if explicit_id is not None:
            try:
                baseline = int(explicit_id)
            except (TypeError, ValueError):
                return _error(400, "base_id must be an integer backup id")
        else:
            raw_baseline = data.get("baseline")
            if raw_baseline is None:
                raw_baseline = data.get("base", data.get("start_from"))
            if raw_baseline is not None:
                if isinstance(raw_baseline, bool):
                    return _error(400, "baseline must be a string or backup id")
                if isinstance(raw_baseline, int):
                    baseline = raw_baseline
                else:
                    text = str(raw_baseline).strip().lower().replace("-", "_")
                    aliases = {
                        "latest_complete": "chain", "complete": "chain",
                        "chain_complete": "chain", "baseline_chain": "chain",
                        "newest_complete": "chain",
                        "full": "zero", "zero_disk": "zero",
                        "from_zero": "zero", "zero": "zero",
                        "auto": "auto", "dirty": "auto",
                        "latest": "auto", "latest_success": "auto",
                    }
                    baseline = aliases.get(text, text)
                    if isinstance(baseline, str) and baseline.isdigit():
                        baseline = int(baseline)
                    elif baseline not in chain.ALLOWED_BASELINE:
                        return _error(
                            400,
                            "baseline must be 'auto' (chain-aware default), "
                            "'chain' (newest complete chain), 'zero' "
                            "(fresh zero-disk chain), or an integer backup id",
                        )
        try:
            status = manager.start(
                delay_ms=delay_ms, retry=retry, baseline=baseline
            )
        except RuntimeError as exc:
            return _error(409, str(exc))
        except ValueError as exc:
            return _error(409, str(exc))
        return jsonify({"ok": True, **status})

    @app.post("/api/backup/delay")
    def api_backup_delay():
        data = _json()
        try:
            delay_ms = int(data.get("delay_ms", 0) or 0)
        except (TypeError, ValueError):
            return _error(400, "delay_ms must be an integer")
        if delay_ms < 0 or delay_ms > 60_000:
            return _error(400, "delay_ms must be between 0 and 60000")
        if not manager.busy():
            return _error(409, "no backup is running")
        return jsonify({"ok": True, **manager.set_delay(delay_ms)})

    @app.post("/api/backup/pause")
    def api_backup_pause():
        if not manager.busy():
            return _error(409, "no backup is running")
        return jsonify({"ok": True, **manager.pause()})

    @app.post("/api/backup/resume")
    def api_backup_resume():
        if not manager.busy():
            return _error(409, "no backup is running")
        return jsonify({"ok": True, **manager.resume()})

    @app.post("/api/backup/abort")
    def api_backup_abort():
        if not manager.busy():
            return _error(409, "no backup is running")
        return jsonify({"ok": True, **manager.abort()})

    @app.get("/api/status")
    def api_status():
        data = manager.status()
        data["disk"] = _disk_summary(store)
        data["history"] = [_public_history(h) for h in store.history(limit=12)]
        # Convenience aliases for chain-aware clients and the console.
        chain_info = data.get("chain") or {}
        latest_chain = chain_info.get("latest_chain") or {}
        data["chain_complete"] = bool(latest_chain.get("complete"))
        data["chain_missing"] = latest_chain.get("missing") or []
        data["default_download_id"] = chain_info.get("default_id")
        return jsonify({"ok": True, **data})

    @app.get("/api/chain")
    def api_chain():
        """Package-chain integrity report (registered paths only)."""
        return jsonify({"ok": True, "chain": chain.analyze(store)})

    # -------------------------------------------------------------- download
    @app.get("/download")
    def download():
        wanted = request.args.get("id", type=int)
        if wanted is not None:
            pkg = store.successful_package(wanted)
            if pkg is None:
                row = store.backup_by_id(wanted)
                if row is not None and row.get("status") == "success":
                    return abort(
                        404,
                        description=f"backup #{wanted} registered package is "
                                    f"missing: {row.get('package')}",
                    )
                return abort(404, description="no successful package for that id")
        else:
            # Default download: the newest successful backup whose *whole*
            # registered chain exists.  A tip whose chain has a missing
            # intermediate ZIP is never served as the default.
            info = chain.analyze(store)
            default_id = info["default_id"]
            pkg = store.backup_by_id(default_id) if default_id is not None else None
            if pkg is None:
                latest_id = info.get("latest_success_id")
                if latest_id is None:
                    return abort(404, description="no successful backup yet")
                latest_chain = info.get("latest_chain") or {}
                missing = latest_chain.get("missing") or []
                details = "; ".join(
                    f"#{m.get('id')} ({m.get('file') or m.get('reason')})"
                    for m in missing
                ) or "unknown"
                return abort(
                    404,
                    description="no backup has a complete package chain; "
                                f"newest success #{latest_id} is missing link(s): {details}",
                )
        path = Path(pkg["package"])
        if not path.exists():
            return abort(404, description=f"package file is missing: {path}")
        return send_file(
            path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"vdisk-incremental-backup-{pkg['id']}.zip",
            max_age=0,
        )

    # -------------------------------------------------------------- errors
    @app.errorhandler(404)
    def not_found(exc):
        if request.path.startswith("/api/") or request.path == "/download":
            return jsonify({"ok": False, "error": getattr(exc, "description", "not found")
                            or "not found"}), 404
        return render_template("index.html", block_count=BLOCK_COUNT,
                               block_size=BLOCK_SIZE), 404

    return app


def _decode_block_text(text: str) -> bytes:
    """Decode a 4 KiB block from ``zero``, hex, or base64 text."""
    t = text.strip()
    if t == "" or t.lower() in ("zero", "zeros", "null"):
        return b"\x00" * BLOCK_SIZE
    compact = re.sub(r"(?i)0x", "", t)
    compact = re.sub(r"[\s:_-]+", "", compact)
    if len(compact) == BLOCK_SIZE * 2 and all(c in "0123456789abcdefABCDEF" for c in compact):
        return bytes.fromhex(compact)
    if len(compact) == BLOCK_SIZE // 2:
        try:
            raw = base64.b64decode(compact, validate=True)
            if len(raw) == BLOCK_SIZE:
                return raw
        except Exception:
            pass
    raise ValueError("data must be 'zero', 4096 raw bytes, 8192 hex chars, "
                     f"or {BLOCK_SIZE // 2} base64 chars")


def _preview(body: bytes) -> str:
    out = []
    for b in body[:48]:
        if b == 0:
            out.append(".")
        elif 32 <= b < 127:
            out.append(chr(b))
        else:
            out.append("·")
    return "".join(out)


def _disk_summary(store: Store) -> dict[str, Any]:
    s = store.disk_stats()
    return {
        "block_count": s["block_count"],
        "block_size": s["block_size"],
        "dirty": s["dirty"],
        "written": s["written"],
        "revisions": s["revisions"],
    }


def _public_history(h: dict[str, Any]) -> dict[str, Any]:
    out = dict(h)
    out.pop("package", None)  # do not leak server paths
    return out
