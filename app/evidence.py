"""独立取证卷：把一次模拟启动真正读出的固件镜像留存下来。

设计
----
* 正文存放在独立目录（默认 ``data/evidence``，Docker 中为 ``/evidence``），
  与分区 SQLite 分离；SQLite 只存索引（索引不计容量）。
* 卷内正文是**内容寻址的共享块**：每页取 ``raw`` 与 ``zlib`` 中更短者，
  文件名即“原始页 SHA-256 + 编码”。同一页被多份留证引用只存一份，
  因此压缩和差量都按实存字节计。
* 采集创建时把整份镜像的编码页写入块区，上限
  :data:`MAX_EVIDENCE_BYTES` (4352) 立即按实存字节占用（“暂存也计”）。
  随后逐页“确认写入”：确认前该页对读取不可见（409），确认后可按页号读取。
  两份各 16 页且只差一页的镜像：4096 + 256 = 4352B，恰好可同时留证。
* 采集可以只确认前几页就暂停（``paused``）；继续写只使用启动时已落盘的
  块，**分区随后被安装覆写也不影响**原启动事件的镜像。也可模拟写失败：
  失败/删除会释放块引用（无人引用的块立即删除），已有留证与可用额度不变。
* 超额或写失败都不阻断启动/回退，原因写入对应启动日志的 ``evidence`` 块。
* 服务异常退出后由 :func:`recover` 把未完成取证标为失败并清理残留正文。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .firmware import MAX_PAGES, PAGE_SIZE

MAX_EVIDENCE_BYTES = 4352
MAX_PAGES_PER_READ = 2
MAX_PAGE_BYTES = PAGE_SIZE

OPEN_STATUSES = ("writing", "paused")
READABLE_STATUSES = ("writing", "paused", "complete")

_FAILURE_TEXT = {
    "SIMULATED_WRITE_FAILURE": (
        "模拟留证写失败；本次启动/回退已完成，已有留证与额度不变"
    ),
    "EVIDENCE_CAPACITY_EXCEEDED": (
        "留证正文超过取证卷可用额度；本次启动/回退已完成，已有留证与额度不变"
    ),
    "SERVICE_RESTART": (
        "服务异常退出，未完成的留证已标为失败并清理残留正文；"
        "已完成的其他留证仍可读取"
    ),
}


class EvidenceError(Exception):
    """带错误码的取证错误，便于 API 映射 HTTP 状态。"""

    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def evidence_dir() -> Path:
    raw = os.environ.get("EVIDENCE_DIR") or os.environ.get("GATEWAY_EVIDENCE_DIR")
    path = Path(raw) if raw else Path("data") / "evidence"
    (path / "blocks").mkdir(parents=True, exist_ok=True)
    return path


def _block_relative_path(key: str, encoding: str) -> str:
    return f"blocks/{key}.{encoding}"


def _block_path(key: str, encoding: str) -> Path:
    return evidence_dir() / _block_relative_path(key, encoding)


def encode_page(raw: bytes) -> tuple[str, bytes]:
    """取 raw 与 zlib 中更短的编码，返回 (encoding, blob)。"""
    if len(raw) != PAGE_SIZE:
        raise EvidenceError(
            "BAD_PAGE_SIZE", f"页长度 {len(raw)} 字节，应为 {PAGE_SIZE}", 422
        )
    compressed = zlib.compress(raw, 9)
    if len(compressed) < len(raw):
        return "zlib", compressed
    return "raw", raw


def decode_page(blob: bytes, encoding: str) -> bytes:
    if encoding == "raw":
        raw = blob
    elif encoding == "zlib":
        raw = zlib.decompress(blob)
    else:  # pragma: no cover - 由受控写入产生
        raise EvidenceError("BAD_ENCODING", f"未知编码 {encoding}", 500)
    if len(raw) != PAGE_SIZE:
        raise EvidenceError("BAD_STORED_PAGE", "取证页解压后长度错误", 500)
    return raw


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# 额度核算
# --------------------------------------------------------------------------- #

def volume_used(conn) -> int:
    """已用正文 = 所有仍有留证引用的唯一块实存字节（暂存的页已计入）。"""
    return int(
        conn.execute(
            "SELECT COALESCE(SUM(stored_bytes), 0) AS s FROM evidence_blobs"
            " WHERE refcount > 0"
        ).fetchone()["s"]
    )


def capacity(conn) -> dict[str, int]:
    used = volume_used(conn)
    return {
        "limit_bytes": MAX_EVIDENCE_BYTES,
        "used_bytes": used,
        "available_bytes": max(0, MAX_EVIDENCE_BYTES - used),
    }


# --------------------------------------------------------------------------- #
# 规划与创建
# --------------------------------------------------------------------------- #

def plan_pages(conn, image: bytes) -> tuple[list[dict[str, Any]], int]:
    """计算每页编码与去重后的新增实存字节；不写任何内容。"""
    if not image or len(image) % PAGE_SIZE != 0:
        raise EvidenceError("INVALID_IMAGE", "取证镜像必须非空且为整页", 422)
    page_count = len(image) // PAGE_SIZE
    if page_count > MAX_PAGES:
        raise EvidenceError(
            "INVALID_IMAGE", f"取证镜像 {page_count} 页，超过 {MAX_PAGES} 页", 422
        )

    stored_keys = {
        r["key"]
        for r in conn.execute(
            "SELECT DISTINCT key FROM evidence_blobs WHERE refcount > 0"
        ).fetchall()
    }

    seen: set[str] = set()
    new_bytes = 0
    plan: list[dict[str, Any]] = []
    for idx in range(page_count):
        raw = image[idx * PAGE_SIZE : (idx + 1) * PAGE_SIZE]
        encoding, blob = encode_page(raw)
        key = sha256_hex(raw)
        in_store = key in stored_keys
        is_new = not in_store and key not in seen
        if is_new:
            seen.add(key)
            new_bytes += len(blob)
        plan.append(
            {
                "index": idx,
                "page_sha256": key,
                "encoding": encoding,
                "blob": blob,
                "stored_bytes": len(blob),
                "in_store": in_store,
                "is_new": is_new,
            }
        )
    return plan, new_bytes


def new_evidence_id() -> str:
    return "ev_" + uuid.uuid4().hex[:16]


def get_evidence(conn, evidence_id: str):
    row = conn.execute(
        "SELECT * FROM evidence WHERE id=?", (evidence_id,)
    ).fetchone()
    if row is None:
        raise EvidenceError(
            "EVIDENCE_NOT_FOUND", f"取证号 {evidence_id} 不存在", 404
        )
    return row


def evidence_summary(conn, row, *, detail: bool = True) -> dict[str, Any]:
    """启动日志 / 查询接口共用的取证视图（状态实时，含删除与失败）。"""
    pages = conn.execute(
        "SELECT * FROM evidence_pages WHERE evidence_id=? ORDER BY idx",
        (row["id"],),
    ).fetchall()
    # 实存按“该份取证引用到的唯一块”计；重复页/共享页不重复累加。
    committed = [p for p in pages if p["stored_at"] is not None]
    stored_bytes = sum(
        {p["blob_key"]: int(p["stored_bytes"]) for p in pages if p["blob_key"]}
        .values()
    )
    out: dict[str, Any] = {
        "evidence_id": row["id"],
        "boot_event_id": row["boot_event_id"],
        "boot_role": row["boot_role"],
        "selected_slot": row["selected_slot"],
        "status": row["status"],
        "page_count": row["page_count"],
        "pages_read_at_boot": row["page_count"],
        "written_pages": row["written_pages"],
        "pending_pages": [p["idx"] for p in pages if p["stored_at"] is None],
        "image_sha256": row["image_sha256"],
        "image_size_bytes": row["page_count"] * PAGE_SIZE,
        "stored_bytes": stored_bytes,
        "committed_bytes": sum(
            {p["blob_key"]: int(p["stored_bytes"]) for p in committed if p["blob_key"]}
            .values()
        ),
        "failure_reason": row["failure_reason"],
        "error_code": row["error_code"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "readable": row["status"] in READABLE_STATUSES,
    }
    if detail:
        out["pages"] = [
            {
                "index": p["idx"],
                "page_sha256": p["page_sha256"],
                "encoding": p["encoding"],
                "stored_bytes": int(p["stored_bytes"]),
                "stored": p["stored_at"] is not None,
            }
            for p in pages
        ]
    return out


def _remaining_pages(conn, eid: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM evidence_pages WHERE evidence_id=?"
            " AND stored_at IS NULL",
            (eid,),
        ).fetchone()["c"]
    )


def start_capture(
    conn,
    *,
    boot_event_id: int,
    boot_role: str,
    selected_slot: str,
    image: bytes,
    write_now_pages: Optional[int] = None,
    fail_after_pages: Optional[int] = None,
) -> dict[str, Any]:
    """为一次启动创建取证；失败不打断启动，返回 ``ok=False`` 的诊断。

    ``write_now_pages`` 省略时一次写完；否则确认该数量后进入 ``paused``。
    ``fail_after_pages`` 提供时，写到该页后模拟失败（取证标失败并清理）。
    """
    try:
        plan, required = plan_pages(conn, image)
    except EvidenceError as exc:
        return {
            "ok": False,
            "status": "failed",
            "error_code": exc.code,
            "message": f"取证镜像不合法：{exc.message}；启动照常完成，本次不留证",
        }

    available = capacity(conn)["available_bytes"]
    if required > available:
        return {
            "ok": False,
            "status": "failed",
            "error_code": "EVIDENCE_CAPACITY_EXCEEDED",
            "message": (
                f"留证需新增 {required}B 正文，超过可用额度 {available}B；"
                "启动照常完成，本次不留证，已有取证与额度不变"
            ),
            "required_bytes": required,
            "available_bytes": available,
        }

    eid = new_evidence_id()
    ts = now_iso()
    conn.execute(
        "INSERT INTO evidence(id, boot_event_id, boot_role, selected_slot, status,"
        " page_count, image_sha256, written_pages, failure_reason,"
        " error_code, created_at, updated_at, deleted_at)"
        " VALUES(?,?,?,?, 'writing', ?,?, 0, NULL, NULL, ?, ?, NULL)",
        (eid, boot_event_id, boot_role, selected_slot, len(plan),
         sha256_hex(image), ts, ts),
    )
    for item in plan:
        conn.execute(
            "INSERT INTO evidence_pages(evidence_id, idx, page_sha256, encoding,"
            " blob_key, stored_bytes, stored_at, updated_at)"
            " VALUES(?,?,?,?, NULL, 0, NULL, ?)",
            (eid, item["index"], item["page_sha256"], item["encoding"], ts),
        )

    # 把整份镜像的编码页写入共享块区：暂存即计入额度；分区随后被安装覆写
    # 也不会影响本份留存的原启动镜像。
    try:
        _stage_blocks(conn, eid, plan)
    except OSError as exc:
        fail_capture(conn, eid, "EVIDENCE_WRITE_FAILED")
        return {
            "ok": False,
            "status": "failed",
            "evidence_id": eid,
            "error_code": "EVIDENCE_WRITE_FAILED",
            "message": f"留证正文写入失败（{exc}）；启动照常完成，已有取证与额度不变",
        }
    except Exception as exc:  # noqa: BLE001 - 任何留证异常都不阻断启动
        fail_capture(conn, eid, "EVIDENCE_INTERNAL_ERROR")
        return {
            "ok": False,
            "status": "failed",
            "evidence_id": eid,
            "error_code": "EVIDENCE_INTERNAL_ERROR",
            "message": f"留证内部错误（{exc}）；启动照常完成，已有取证与额度不变",
        }

    target = len(plan) if write_now_pages is None else min(write_now_pages, len(plan))
    if fail_after_pages is not None:
        target = min(target, fail_after_pages)
    for idx in range(target):
        _commit_page(conn, eid, idx)

    if fail_after_pages is not None:
        fail_capture(conn, eid, "SIMULATED_WRITE_FAILURE")
        return {
            "ok": False,
            "status": "failed",
            "evidence_id": eid,
            "error_code": "SIMULATED_WRITE_FAILURE",
            "message": "模拟取证写失败；启动照常完成，已有取证与额度不变",
        }

    if _remaining_pages(conn, eid) == 0:
        _complete(conn, eid)
    else:
        conn.execute(
            "UPDATE evidence SET status='paused', updated_at=? WHERE id=?",
            (now_iso(), eid),
        )
    row = get_evidence(conn, eid)
    return {
        "ok": True,
        "evidence_id": eid,
        "status": row["status"],
        "written_pages": row["written_pages"],
        "pending_pages": _remaining_pages(conn, eid),
        "capacity": capacity(conn),
    }


def _stage_blocks(conn, eid: str, plan: list[dict[str, Any]]) -> None:
    """写入共享块区，并为该份取证建立引用（同页只存一份、只计一次）。"""
    referenced: set[tuple[str, str]] = set()
    for item in plan:
        key, encoding = item["page_sha256"], item["encoding"]
        block = conn.execute(
            "SELECT * FROM evidence_blobs WHERE key=? AND encoding=?",
            (key, encoding),
        ).fetchone()
        if block is None:
            _atomic_write(_block_path(key, encoding), item["blob"])
            conn.execute(
                "INSERT INTO evidence_blobs(key, encoding, rel_path, stored_bytes,"
                " refcount) VALUES(?,?,?,?, 0)",
                (key, encoding, _block_relative_path(key, encoding),
                 len(item["blob"])),
            )
            stored = len(item["blob"])
        else:
            stored = int(block["stored_bytes"])
        if (key, encoding) not in referenced:
            referenced.add((key, encoding))
            conn.execute(
                "UPDATE evidence_blobs SET refcount = refcount + 1"
                " WHERE key=? AND encoding=?",
                (key, encoding),
            )
        conn.execute(
            "UPDATE evidence_pages SET blob_key=?, stored_bytes=?"
            " WHERE evidence_id=? AND idx=?",
            (key, stored, eid, item["index"]),
        )


def _complete(conn, eid: str) -> None:
    conn.execute(
        "UPDATE evidence SET status='complete', updated_at=? WHERE id=?",
        (now_iso(), eid),
    )


# --------------------------------------------------------------------------- #
# 确认写入 / 暂停 / 继续 / 失败
# --------------------------------------------------------------------------- #

def _page_row(conn, eid: str, idx: int):
    row = conn.execute(
        "SELECT * FROM evidence_pages WHERE evidence_id=? AND idx=?", (eid, idx)
    ).fetchone()
    if row is None:
        raise EvidenceError(
            "EVIDENCE_PAGE_NOT_FOUND", f"取证 {eid} 没有第 {idx} 页", 404
        )
    return row


def _commit_page(conn, eid: str, idx: int) -> None:
    """确认第 idx 页已写入（幂等）；确认后即可按页号读取。"""
    ev = get_evidence(conn, eid)
    if ev["status"] not in OPEN_STATUSES:
        raise EvidenceError(
            "EVIDENCE_NOT_OPEN",
            f"取证 {eid} 状态为 {ev['status']}，不能继续写",
        )
    page = _page_row(conn, eid, idx)
    if page["stored_at"] is not None:
        return
    if page["blob_key"] is None:
        fail_capture(conn, eid, "BLOCK_MISSING")
        raise EvidenceError("BLOCK_MISSING", "取证正文缺失，取证已标失败", 500)
    conn.execute(
        "UPDATE evidence_pages SET stored_at=?, updated_at=?"
        " WHERE evidence_id=? AND idx=?",
        (now_iso(), now_iso(), eid, idx),
    )
    conn.execute(
        "UPDATE evidence SET written_pages = written_pages + 1, updated_at=?"
        " WHERE id=?",
        (now_iso(), eid),
    )


def write_page(conn, eid: str, idx: int) -> dict[str, Any]:
    _commit_page(conn, eid, idx)
    return evidence_summary(conn, get_evidence(conn, eid))


def continue_capture(
    conn,
    eid: str,
    *,
    pages: Optional[int] = None,
    fail_after_pages: Optional[int] = None,
) -> dict[str, Any]:
    ev = get_evidence(conn, eid)
    if ev["status"] != "paused":
        raise EvidenceError(
            "EVIDENCE_NOT_PAUSED",
            f"取证 {eid} 状态为 {ev['status']}，只有暂停中的取证可继续写",
        )
    pending = [
        r["idx"]
        for r in conn.execute(
            "SELECT idx FROM evidence_pages WHERE evidence_id=? AND stored_at IS NULL"
            " ORDER BY idx",
            (eid,),
        ).fetchall()
    ]
    target = len(pending) if pages is None else min(pages, len(pending))
    if fail_after_pages is not None:
        target = min(target, fail_after_pages)

    for idx in pending[:target]:
        _commit_page(conn, eid, idx)

    if fail_after_pages is not None:
        fail_capture(conn, eid, "SIMULATED_WRITE_FAILURE")
        return {
            "ok": False,
            "evidence_id": eid,
            "status": "failed",
            "error_code": "SIMULATED_WRITE_FAILURE",
            "message": "模拟取证写失败；失败原因已记入启动日志，额度已释放",
            "capacity": capacity(conn),
        }

    if _remaining_pages(conn, eid) == 0:
        _complete(conn, eid)
    row = get_evidence(conn, eid)
    return {
        "ok": True,
        "evidence_id": eid,
        "status": row["status"],
        "written_pages": row["written_pages"],
        "remaining_pages": _remaining_pages(conn, eid),
        "capacity": capacity(conn),
    }


def _release_all_pages(conn, eid: str) -> None:
    # 只释放真正建立了引用的页（blob_key 仅在引用已计数后写入），避免误减
    # 其他留证的块引用计数。
    rows = conn.execute(
        "SELECT DISTINCT page_sha256, encoding FROM evidence_pages"
        " WHERE evidence_id=? AND blob_key IS NOT NULL",
        (eid,),
    ).fetchall()
    for r in rows:
        key, encoding = r["page_sha256"], r["encoding"]
        conn.execute(
            "UPDATE evidence_blobs SET refcount = refcount - 1"
            " WHERE key=? AND encoding=?",
            (key, encoding),
        )
        left = conn.execute(
            "SELECT refcount FROM evidence_blobs WHERE key=? AND encoding=?",
            (key, encoding),
        ).fetchone()
        if left is not None and left["refcount"] <= 0:
            _block_path(key, encoding).unlink(missing_ok=True)
            conn.execute(
                "DELETE FROM evidence_blobs WHERE key=? AND encoding=?",
                (key, encoding),
            )
    conn.execute(
        "UPDATE evidence_pages SET blob_key=NULL, stored_bytes=0, stored_at=NULL"
        " WHERE evidence_id=?",
        (eid,),
    )


def fail_capture(conn, eid: str, reason: str) -> None:
    ev = get_evidence(conn, eid)
    if ev["status"] in ("complete", "deleted", "failed"):
        return
    _release_all_pages(conn, eid)
    conn.execute(
        "UPDATE evidence SET status='failed', failure_reason=?, error_code=?,"
        " updated_at=? WHERE id=?",
        (reason, reason, now_iso(), eid),
    )
    _mark_boot_event_evidence(
        conn,
        ev["boot_event_id"],
        eid,
        "failed",
        reason,
        _FAILURE_TEXT.get(
            reason, f"留证失败（{reason}）；本次启动不受影响，已有留证与额度不变"
        ),
    )


def delete_capture(conn, eid: str) -> dict[str, Any]:
    ev = get_evidence(conn, eid)
    if ev["status"] == "deleted":
        raise EvidenceError("EVIDENCE_ALREADY_DELETED", f"取证 {eid} 已删除")
    _release_all_pages(conn, eid)
    conn.execute(
        "UPDATE evidence SET status='deleted', failure_reason=NULL,"
        " error_code=NULL, deleted_at=?, updated_at=? WHERE id=?",
        (now_iso(), now_iso(), eid),
    )
    return evidence_summary(conn, get_evidence(conn, eid))


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #

def _read_stored_page(conn, ev, page) -> bytes:
    if page["stored_at"] is None or page["blob_key"] is None:
        raise EvidenceError(
            "EVIDENCE_PAGE_NOT_WRITTEN",
            f"取证 {ev['id']} 第 {page['idx']} 页尚未落盘",
            409,
        )
    path = _block_path(page["blob_key"], page["encoding"])
    try:
        blob = path.read_bytes()
    except FileNotFoundError as exc:
        raise EvidenceError(
            "EVIDENCE_PAGE_GONE", "取证页正文已不存在", 410
        ) from exc
    raw = decode_page(blob, page["encoding"])
    if sha256_hex(raw) != page["page_sha256"]:
        raise EvidenceError("EVIDENCE_PAGE_CORRUPT", "取证页摘要不一致", 500)
    return raw


def read_pages(
    conn,
    eid: str,
    *,
    start: int = 0,
    count: int = 1,
    max_bytes_per_page: int = MAX_PAGE_BYTES,
) -> dict[str, Any]:
    """凭取证号 + 页号读取原始页：单次最多 2 页，每页至多 256B。"""
    ev = get_evidence(conn, eid)
    if ev["status"] == "deleted":
        raise EvidenceError("EVIDENCE_DELETED", f"取证 {eid} 已删除", 410)
    if ev["status"] == "failed":
        raise EvidenceError("EVIDENCE_FAILED", f"取证 {eid} 已失败", 410)
    if count < 1 or count > MAX_PAGES_PER_READ:
        raise EvidenceError(
            "TOO_MANY_PAGES", f"单次最多读取 {MAX_PAGES_PER_READ} 页", 422
        )
    if max_bytes_per_page < 1 or max_bytes_per_page > MAX_PAGE_BYTES:
        raise EvidenceError(
            "PAGE_BYTES_OUT_OF_RANGE", f"每页最多 {MAX_PAGE_BYTES} 字节", 422
        )
    if start < 0 or start + count > ev["page_count"]:
        raise EvidenceError(
            "PAGE_OUT_OF_RANGE",
            f"页范围 {start}..{start + count - 1} 超出 0..{ev['page_count'] - 1}",
            422,
        )

    out_pages = []
    bytes_returned = 0
    for idx in range(start, start + count):
        page = _page_row(conn, eid, idx)
        raw = _read_stored_page(conn, ev, page)
        if sha256_hex(raw) != page["page_sha256"]:
            raise EvidenceError("EVIDENCE_PAGE_CORRUPT", "取证页摘要不一致", 500)
        trimmed = raw[:max_bytes_per_page]
        bytes_returned += len(trimmed)
        out_pages.append(
            {
                "index": idx,
                "page_sha256": page["page_sha256"],
                "encoding": page["encoding"],
                "stored_bytes": int(page["stored_bytes"]),
                "raw_bytes_available": len(raw),
                "returned_bytes": len(trimmed),
                "truncated": len(trimmed) < len(raw),
                "data_hex": trimmed.hex(),
                "data_base64": base64.b64encode(trimmed).decode(),
            }
        )
    return {
        "evidence_id": eid,
        "status": ev["status"],
        "boot_event_id": ev["boot_event_id"],
        "image_sha256": ev["image_sha256"],
        "image_size_bytes": ev["page_count"] * PAGE_SIZE,
        "pages_read_at_boot": ev["page_count"],
        "pages_returned": len(out_pages),
        "bytes_returned": bytes_returned,
        "pages": out_pages,
        "capacity": capacity(conn),
    }


# --------------------------------------------------------------------------- #
# 启动恢复 / 重置
# --------------------------------------------------------------------------- #

def _mark_boot_event_evidence(
    conn, boot_event_id: Optional[int], eid: str, status: str,
    reason: Optional[str], message: Optional[str] = None,
) -> None:
    if boot_event_id is None:
        return
    row = conn.execute(
        "SELECT summary_json FROM boot_events WHERE id=?", (boot_event_id,)
    ).fetchone()
    if row is None:
        return
    try:
        summary = json.loads(row["summary_json"] or "{}")
    except json.JSONDecodeError:  # pragma: no cover
        summary = {}
    summary["evidence"] = {
        "evidence_id": eid,
        "status": status,
        "error_code": reason,
        "failure_reason": reason,
        "message": message,
    }
    conn.execute(
        "UPDATE boot_events SET summary_json=? WHERE id=?",
        (json.dumps(summary, ensure_ascii=False), boot_event_id),
    )


def recover(conn) -> list[dict[str, Any]]:
    """启动时调用：未完成取证标失败、清理残留正文与临时文件。"""
    rows = conn.execute(
        "SELECT * FROM evidence WHERE status IN ('writing', 'paused')"
    ).fetchall()
    results = []
    for row in rows:
        eid = row["id"]
        _release_all_pages(conn, eid)
        conn.execute(
            "UPDATE evidence SET status='failed', failure_reason=?, error_code=?,"
            " updated_at=? WHERE id=?",
            ("SERVICE_RESTART", "SERVICE_RESTART", now_iso(), eid),
        )
        _mark_boot_event_evidence(
            conn, row["boot_event_id"], eid, "failed", "SERVICE_RESTART",
            "服务异常退出，未完成的留证已标为失败并清理残留正文；"
            "已完成的其他留证仍可读取",
        )
        results.append(
            {"evidence_id": eid, "status": "failed", "error_code": "SERVICE_RESTART"}
        )

    # 清理无引用块文件与异常退出留下的半写临时文件
    referenced = {
        (r["key"], r["encoding"])
        for r in conn.execute(
            "SELECT key, encoding FROM evidence_blobs WHERE refcount > 0"
        ).fetchall()
    }
    for path in evidence_dir().glob("blocks/*"):
        if not path.is_file():
            continue
        if path.suffix == ".tmp":
            path.unlink(missing_ok=True)
            continue
        parts = path.name.rsplit(".", 1)
        if len(parts) == 2 and (parts[0], parts[1]) not in referenced:
            path.unlink(missing_ok=True)
    return results


def purge_all(conn) -> None:
    """重置演练时一并清空取证索引与正文（init 语义：全部重置）。"""
    conn.execute("DELETE FROM evidence_pages")
    conn.execute("DELETE FROM evidence_blobs")
    conn.execute("DELETE FROM evidence")
    for path in evidence_dir().glob("blocks/*"):
        if path.is_file():
            path.unlink(missing_ok=True)
