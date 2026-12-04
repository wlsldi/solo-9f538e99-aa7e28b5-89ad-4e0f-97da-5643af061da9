"""Package-chain integrity analysis and baseline reconstruction.

Every successful backup is an incremental ZIP whose ``manifest.json`` records
``base_backup_id``: the id of the previous link, or ``0`` for the all-zero
disk.  A backup's *chain* is the sequence of links

    top -> base -> base's base -> ... -> 0

A chain is **complete** when every real backup link in it is a successful
row whose registered package file (the absolute/relative path stored in
``backups.package``) still exists on disk.  Missing ZIPs are always judged by
those registered paths -- we never guess ``backup-<id>.zip``.

The module also reconstructs the 4 KiB-block image that a complete chain
represents, which lets a rebuild freeze *every* block whose current value
differs from the chosen baseline -- including differences whose ``dirty``
flag was already cleared by earlier (possibly chain-broken) backups.
"""

from __future__ import annotations

import json
import os
import zipfile
from dataclasses import dataclass
from typing import Any

from .db import BLOCK_COUNT, BLOCK_SIZE, SUCCESS, ZERO_BLOCK, Store

ZERO_IMAGE: dict[int, bytes] = {i: ZERO_BLOCK for i in range(BLOCK_COUNT)}


# ----------------------------------------------------------------- analysis
def all_backup_rows(store: Store) -> dict[int, dict[str, Any]]:
    """All backup rows keyed by id (chain walks may reach old attempts)."""
    with store.q() as conn:
        rows = conn.execute("SELECT * FROM backups ORDER BY id").fetchall()
    return {r["id"]: dict(r) for r in rows}


def _node_report(backup_id: int, row: dict[str, Any] | None) -> dict[str, Any]:
    """One chain node with its registered-package existence verdict."""
    if row is None:
        return {
            "id": backup_id,
            "kind": "backup",
            "base_id": None,
            "status": None,
            "package": None,
            "file": None,
            "exists": False,
            "complete": False,
            "reason": "backup-row-missing",
            "reason_text": f"备份记录 #{backup_id} 不存在（登记行丢失）",
        }
    package = row.get("package")
    exists = bool(package) and os.path.exists(package)
    reason: str | None = None
    reason_text: str | None = None
    if row.get("status") != SUCCESS:
        reason = f"status-{row.get('status')}"
        reason_text = f"备份 #{backup_id} 状态为 {row.get('status')}，没有成功包"
    elif not package:
        reason = "package-not-registered"
        reason_text = f"备份 #{backup_id} 未登记包路径"
    elif not exists:
        reason = "package-file-missing"
        reason_text = f"备份 #{backup_id} 登记的 ZIP 缺失：{package}"
    return {
        "id": backup_id,
        "kind": "backup",
        "base_id": row.get("base_id"),
        "status": row.get("status"),
        "package": package,
        "file": os.path.basename(package) if package else None,
        "exists": exists,
        "complete": reason is None,
        "reason": reason,
        "reason_text": reason_text,
    }


def chain_report(top_id: int, rows: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Walk the chain rooted at ``top_id`` from newest link down to zero."""
    nodes: list[dict[str, Any]] = []
    seen: set[int] = set()
    cur = int(top_id)
    reached_zero = False
    while True:
        if cur == 0:
            nodes.append({
                "id": 0,
                "kind": "zero-disk",
                "base_id": None,
                "status": "baseline",
                "package": None,
                "file": None,
                "exists": True,
                "complete": True,
                "reason": None,
                "reason_text": None,
            })
            reached_zero = True
            break
        if cur in seen:
            nodes.append({
                "id": cur, "kind": "backup", "base_id": None, "status": None,
                "package": None, "file": None, "exists": False, "complete": False,
                "reason": "cycle", "reason_text": f"基准链在 #{cur} 处成环",
            })
            break
        seen.add(cur)
        row = rows.get(cur)
        node = _node_report(cur, row)
        nodes.append(node)
        if row is None:
            break
        nxt = row.get("base_id") or 0
        if not isinstance(nxt, int):
            break
        cur = nxt

    missing = [n for n in nodes if n.get("reason")]
    complete = reached_zero and not missing
    return {
        "top_id": int(top_id),
        "complete": complete,
        "reached_zero": reached_zero,
        "nodes": nodes,
        "missing": missing,
        "missing_ids": [n["id"] for n in missing if n.get("kind") == "backup"],
    }


def analyze(store: Store) -> dict[str, Any]:
    """Full chain picture used by /api/status and the download endpoint."""
    rows = all_backup_rows(store)
    successes = [r for r in rows.values() if r.get("status") == SUCCESS]
    latest = max(successes, key=lambda r: r["id"], default=None)

    reports: dict[int, dict[str, Any]] = {}
    for r in successes:
        reports[r["id"]] = chain_report(r["id"], rows)

    complete_ids = sorted(
        (bid for bid, rep in reports.items() if rep["complete"]),
        reverse=True,
    )
    default_id = complete_ids[0] if complete_ids else None
    default_row = rows[default_id] if default_id is not None else None
    latest_report = reports[latest["id"]] if latest is not None else None

    files: dict[str, dict[str, Any]] = {}
    chain_badges: dict[str, dict[str, Any]] = {}
    for r in successes:
        bid = r["id"]
        package = r.get("package")
        exists = bool(package) and os.path.exists(package)
        files[str(bid)] = {
            "exists": exists,
            "file": os.path.basename(package) if package else None,
            "path": package,
        }
        rep = reports[bid]
        chain_badges[str(bid)] = {
            "complete": rep["complete"],
            "missing_ids": rep["missing_ids"],
        }

    return {
        # Newest successful row regardless of chain health.
        "latest_success_id": latest["id"] if latest else None,
        "latest_success": _public_row(latest) if latest else None,
        # Chain report for that newest success -- the banner points at the
        # missing link inside exactly this chain.
        "latest_chain": latest_report,
        # Newest successful backup whose whole chain is usable; this is what
        # the default download must serve and what "chain" repair bases on.
        "default_id": default_id,
        "default": _public_row(default_row) if default_row else None,
        "complete_ids": complete_ids,
        "chains": chain_badges,
        "files": files,
    }


def _public_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    keep = {
        "id", "base_id", "status", "started_at", "finished_at", "error",
        "package_sha", "package_bytes", "exported_blocks", "baseline_mode",
    }
    return {k: row.get(k) for k in keep if k in row}


# ------------------------------------------------------------- reconstruction
def reconstruct_image(base_id: int, rows: dict[int, dict[str, Any]]) -> dict[int, bytes]:
    """Apply every ZIP in the complete chain rooted at ``base_id`` to zero.

    Returns a full ``block_count`` mapping of block id -> 4 KiB body.
    """
    if base_id == 0:
        return dict(ZERO_IMAGE)
    report = chain_report(base_id, rows)
    if not report["complete"]:
        missing = ", ".join(f"#{n['id']}" for n in report["missing"]) or "unknown"
        raise RuntimeError(f"cannot reconstruct baseline #{base_id}: chain missing {missing}")
    # Walk order is newest -> oldest; apply oldest first.
    link_ids = [n["id"] for n in report["nodes"] if n.get("kind") == "backup"]
    image = dict(ZERO_IMAGE)
    for bid in reversed(link_ids):
        row = rows[bid]
        path = row["package"]
        with zipfile.ZipFile(path, "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            for item in manifest.get("blocks", []):
                body = zf.read(item["file"])
                if len(body) != BLOCK_SIZE:
                    raise ValueError(f"package #{bid} block {item['id']} has bad size")
                image[int(item["id"])] = body
    if len(image) != BLOCK_COUNT:
        # ZERO_IMAGE already seeds every id; this is defensive.
        for i in range(BLOCK_COUNT):
            image.setdefault(i, ZERO_BLOCK)
    return image


def image_diff_blocks(image: dict[int, bytes], disk_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blocks whose live body differs from the baseline image (by value)."""
    out: list[dict[str, Any]] = []
    for r in disk_rows:
        bid = int(r["id"])
        base_body = image.get(bid, ZERO_BLOCK)
        if bytes(r["body"]) != bytes(base_body):
            out.append(r)
    return out


# -------------------------------------------------------------------- plan
@dataclass(frozen=True)
class StartPlan:
    base_id: int
    freeze: str          # "dirty" (classic window) | "diff" (value rebuild)
    strategy: str        # "latest-success" | "chain-complete" | "zero" | "explicit"
    retry_of: int | None
    message: str


ALLOWED_BASELINE = ("auto", "chain", "zero")


def resolve_plan(
    chain_info: dict[str, Any],
    *,
    baseline: str | int | None,
    retry_of: int | None = None,
) -> StartPlan:
    """Choose the actual baseline number and freeze strategy for a start.

    ``baseline`` may be:

    * ``"auto"`` (default): while the newest successful backup's chain is
      complete, keep the original incremental behaviour (base = newest
      success, freeze dirty blocks).  Once a link is missing, repair mode
      kicks in: base = newest chain-complete backup with a value-diff
      freeze; if no chain is complete, restart from the all-zero disk.
    * ``"chain"``: force a value-diff rebuild on the newest complete chain.
    * ``"zero"`` / ``0``: start a brand-new chain from the all-zero disk
      (diff vs 0).
    * an explicit positive backup id: rebuild on that specific link, which
      must itself have a complete registered chain.

    Retries go through the same resolution, so a rerun after abort/failure
    follows the chain as it exists *now* rather than clinging to a stale
    baseline.
    """
    if isinstance(baseline, bool):
        baseline = None
    if isinstance(baseline, int):
        wanted = int(baseline)
        if wanted == 0:
            return StartPlan(
                base_id=0, freeze="diff", strategy="zero", retry_of=retry_of,
                message="以全零盘为基准另起新链，导出所有与零盘不同的块",
            )
        badge = (chain_info.get("chains") or {}).get(str(wanted))
        if badge is None:
            raise ValueError(f"baseline backup #{wanted} does not exist")
        if not badge.get("complete"):
            missing = "、".join(f"#{i}" for i in badge.get("missing_ids", [])) or "?"
            raise ValueError(
                f"baseline backup #{wanted} 的包链不完整（缺 {missing}）；"
                "请选择链完整的备份或全零盘"
            )
        return StartPlan(
            base_id=wanted, freeze="diff", strategy="explicit", retry_of=retry_of,
            message=f"以指定的链齐全备份 #{wanted} 为实际基准，按块值差异补齐",
        )

    mode = (baseline or "auto").strip().lower()
    if mode.isdigit():
        return resolve_plan(chain_info, baseline=int(mode), retry_of=retry_of)
    if mode not in ALLOWED_BASELINE:
        raise ValueError(
            f"baseline must be one of {', '.join(ALLOWED_BASELINE)} "
            "or an explicit backup id"
        )

    latest_id = chain_info.get("latest_success_id")
    latest_chain = chain_info.get("latest_chain") or {}
    latest_ok = bool(latest_chain.get("complete"))
    default = chain_info.get("default")
    default_id = default["id"] if default else None

    if mode == "zero":
        return StartPlan(
            base_id=0, freeze="diff", strategy="zero", retry_of=retry_of,
            message="以全零盘为基准另起新链，导出所有与零盘不同的块",
        )

    if mode == "chain":
        if default_id is None:
            raise ValueError(
                "当前没有包链完整的成功备份可作基准；请选择“全零盘”另起新链"
            )
        return StartPlan(
            base_id=int(default_id), freeze="diff", strategy="chain-complete",
            retry_of=retry_of,
            message=f"以最近链齐全的备份 #{default_id} 为实际基准，"
                    "按块值差异补齐（含已清脏标记的差异）",
        )

    # auto
    if latest_id is not None and latest_ok:
        return StartPlan(
            base_id=int(latest_id), freeze="dirty", strategy="latest-success",
            retry_of=retry_of,
            message=f"最新成功备份 #{latest_id} 包链完整，照常按脏标记导出增量",
        )
    if default_id is not None:
        missing = latest_chain.get("missing_ids") or []
        miss_txt = ("、".join(f"#{i}" for i in missing) if missing else "?")
        return StartPlan(
            base_id=int(default_id), freeze="diff", strategy="chain-complete",
            retry_of=retry_of,
            message=f"最近成功备份 #{latest_id} 的链缺包 {miss_txt}；"
                    f"改用最近链齐全的备份 #{default_id} 为基准，按块值差异补齐",
        )
    return StartPlan(
        base_id=0, freeze="diff", strategy="zero", retry_of=retry_of,
        message="没有任何包链完整的备份；从全零盘另起一条新链",
    )
