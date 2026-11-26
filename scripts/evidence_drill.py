#!/usr/bin/env python3
"""取证卷端到端演练（仅用标准库）。

场景（16 页、每页 256B）：

1. 从 A 启动并要求留证，只先写 4 页 -> 取证暂停；
2. 暂停期间读取旧证已完成页，未写页明确 409；安装首版到 B（分区 B 被覆写）；
3. 首版试启动 B 时留证（与 A 只差一页，实存恰好 4096+256=4352B），写 4 页即暂停；
4. 暂停期间读取 A 旧证的原页；未确认再次重启，**不留证**回退到 A；
5. 把 B 覆写成另一版 U，再继续写暂停的 B 取证——仍还原当时的 T 镜像；
6. 额度已满时再次留证 -> 超额，启动照常，日志说明原因，已有取证/额度不变；
7. 删除 A 取证 -> 日志显示已删除，B 取证仍可读，额度立即可用；
8. 模拟写失败 -> 启动照常，取证标失败、额度回到失败前；
9. 未完成留证时硬杀服务再启动 -> 该取证标失败并清理，旧证仍可读。

用法：.venv/bin/python scripts/evidence_drill.py
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import firmware as fw  # noqa: E402

PORT = int(os.environ.get("EVIDENCE_DRILL_PORT", "8792"))
BASE = f"http://127.0.0.1:{PORT}"
PAGE = fw.PAGE_SIZE
N = 16
LIMIT = 4352

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def info(msg: str) -> None:
    print(f"\n=== {msg} ===")


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
        except Exception:  # noqa: BLE001
            payload = {}
        return exc.code, payload


def wait_health(timeout_s: float = 40.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            code, payload = call("GET", "/api/health")
            if code == 200 and payload.get("ok"):
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.4)
    raise RuntimeError(f"server did not become healthy: {last}")


def start_server(db_path: str, ev_dir: str, log_path: Path):
    logf = open(log_path, "ab", buffering=0)
    env = {**os.environ, "DB_PATH": db_path, "EVIDENCE_DIR": ev_dir}
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(PORT),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=logf,
        stderr=subprocess.STDOUT,
    )
    wait_health()
    return proc, logf


def kill_server(proc, logf) -> None:
    proc.kill()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.wait(timeout=5)
    logf.close()


def rnd_image(tag: str, pages: int = N) -> bytes:
    out = bytearray()
    for i in range(pages):
        rng = random.Random(f"{tag}-{i}")
        out.extend(rng.getrandbits(8) for _ in range(PAGE))
    return bytes(out)


def cap() -> dict:
    return call("GET", "/api/evidence/capacity")[1]["capacity"]


def summary_ev(event: dict) -> dict:
    return (event.get("summary") or {}).get("evidence") or {}


def logs_by_id() -> dict[int, dict]:
    return {e["id"]: e for e in call("GET", "/api/boot/logs?limit=200")[1]["events"]}


def step_all(sid: str) -> None:
    while True:
        code, resp = call("POST", f"/api/installs/{sid}/step", {})
        if code == 409 and resp["detail"]["code"] == "NO_PENDING_PAGES":
            return
        check("step 200", code == 200, str(resp)[:240])
        if resp["session"]["progress"]["pages_pending"] == 0:
            check("末步校验通过", bool(resp.get("verification", {}).get("ok")))
            return


def read_page(eid: str, idx: int, **kw):
    body = {"start_page": idx, "pages": 1, **kw}
    return call("POST", f"/api/evidence/{eid}/read", body)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="gw-evidence-drill-"))
    db_path = str(tmp / "drill.db")
    ev_dir = str(tmp / "evidence")
    log_path = tmp / "uvicorn.log"
    print(f"临时数据库: {db_path}")
    print(f"取证卷:     {ev_dir}")
    print(f"服务日志:   {log_path}")

    image_a = rnd_image("A")
    image_b = rnd_image("B")           # 与 A 完全不同，各 16 个不可压缩页
    target_t = bytearray(image_a)      # 首版：A 的第 0 页换成 B 的第 0 页
    target_t[0:PAGE] = image_b[0:PAGE]
    image_t = bytes(target_t)
    image_u = rnd_image("U")           # 另一版，与 A/B/T 都不同

    proc, logf = start_server(db_path, ev_dir, log_path)
    try:
        info("0. 初始化 16 页 A/B")
        code, resp = call("POST", "/api/admin/init", {
            "image_a_hex": image_a.hex(), "image_b_hex": image_b.hex(),
        })
        check("init 200", code == 200, str(resp)[:200])
        check("初始额度 4352/4352", cap() == {
            "limit_bytes": LIMIT, "used_bytes": 0, "available_bytes": LIMIT
        }, str(cap()))

        # ------------------------------------------------------------------ #
        info("1. 从 A 启动留证，只写 4 页 -> 暂停")
        code, rb = call("POST", "/api/boot/reboot", {
            "note": "启动 A 并留证",
            "evidence": {"enabled": True, "read_now_pages": 4},
        })
        check("reboot 200 且启动 A", code == 200 and rb["selected_slot"] == "A")
        ev_a = rb["evidence"]
        check("留证已建且暂停（4 页已确认，12 页待写）",
              ev_a["ok"] and ev_a["status"] == "paused"
              and ev_a["pending_pages"] == list(range(4, 16)),
              str(ev_a))
        eid_a = ev_a["evidence_id"]
        event_a = rb["event_id"]
        check("启动日志带取证号",
              summary_ev(logs_by_id()[rb["event_id"]])["evidence_id"] == eid_a)
        check("暂停时 16 页正文已全部暂存占用 4096B",
              cap()["used_bytes"] == 16 * PAGE, str(cap()))

        code, rd = read_page(eid_a, 0)
        check("暂停时可读已写第 0 页且等于 A 原页",
              code == 200 and rd["pages"][0]["data_hex"] == image_a[:PAGE].hex(),
              str(rd)[:200])
        code, rd = read_page(eid_a, 5)
        check("未写页读取返回 409", code == 409
              and rd["detail"]["code"] == "EVIDENCE_PAGE_NOT_WRITTEN", str(rd)[:200])
        check("单次读 3 页被拒", call(
            "POST", f"/api/evidence/{eid_a}/read",
            {"start_page": 0, "pages": 3},
        )[0] == 422)
        rd2 = read_page(eid_a, 0, max_bytes=64)[1]
        check("每页最多 256B，超限被拒", call(
            "POST", f"/api/evidence/{eid_a}/read",
            {"start_page": 0, "pages": 1, "max_bytes": 300},
        )[0] == 422)
        check("可按上限截断读取", rd2["pages"][0]["returned_bytes"] == 64
              and rd2["pages"][0]["truncated"])

        # ------------------------------------------------------------------ #
        info("2. 安装首版到 B（覆写 B 分区），暂停中的 A 留证不受影响")
        code, plan = call("POST", "/api/installs/plan", {
            "target_image_hex": image_t.hex(),
            "max_transfer_bytes": 8192, "max_base_reads": 16,
        })
        check("首版 plan 201", code == 201, str(plan)[:240])
        sid_t = plan["session"]["session_id"]
        step_all(sid_t)
        code, cur = call("GET", f"/api/installs/{sid_t}")
        check("首版 verified", cur["session"]["status"] == "verified")
        code, rd = read_page(eid_a, 2)
        check("B 已被安装覆写后，暂停的 A 证仍可读第 2 页",
              code == 200 and rd["pages"][0]["data_hex"] == image_a[2 * PAGE:3 * PAGE].hex())

        # ------------------------------------------------------------------ #
        info("3. 试启动 T 时留证：与 A 只差一页，实存恰好 4352B")
        code, rb = call("POST", "/api/boot/reboot", {
            "note": "试启动 T 并留证",
            "evidence": {"enabled": True, "read_now_pages": 4},
        })
        check("试启动 B/T", code == 200 and rb["role"] == "trial"
              and rb["selected_slot"] == "B", str(rb)[:240])
        ev_t = rb["evidence"]
        check("T 留证暂停（只差 1 页 -> 新增 256B）",
              ev_t["ok"] and ev_t["status"] == "paused", str(ev_t))
        eid_t = ev_t["evidence_id"]
        check("两份 16 页镜像同时留证且实存恰好 4352B",
              cap()["used_bytes"] == LIMIT and cap()["available_bytes"] == 0,
              str(cap()))

        # ------------------------------------------------------------------ #
        info("4. 暂停 T 留证时读取 A 旧证；未确认再次重启（不留证）回退 A")
        code, rd = read_page(eid_a, 0)
        check("暂停 T 留证期间 A 旧证原页可读",
              code == 200 and rd["pages"][0]["data_hex"] == image_a[:PAGE].hex())
        code, rb2 = call("POST", "/api/boot/reboot", {"note": "未确认，回退"})
        check("不留证的重启完成回退",
              code == 200 and rb2["selected_slot"] == "A"
              and rb2["role"] == "rollback", str(rb2)[:240])
        check("未请求留证时证据块为 not_requested",
              rb2["evidence"]["status"] == "not_requested")
        check("未请求留证时日志无取证号",
              rb2["event_id"] in logs_by_id()
              and "evidence" not in (logs_by_id()[rb2["event_id"]]["summary"] or {}))

        # ------------------------------------------------------------------ #
        info("5. 把 B 覆写成 U 后，继续写 T 留证仍还原当时的 T 镜像")
        code, plan2 = call("POST", "/api/installs/plan", {
            "target_image_hex": image_u.hex(),
            "max_transfer_bytes": 8192, "max_base_reads": 16,
        })
        check("第二版 plan 201", code == 201, str(plan2)[:240])
        sid_u = plan2["session"]["session_id"]
        step_all(sid_u)
        code, cur = call("GET", f"/api/installs/{sid_u}")
        check("第二版 verified（B 分区已是 U）", cur["session"]["status"] == "verified")

        code, cont = call("POST", f"/api/evidence/{eid_t}/continue", {})
        check("继续写完成", code == 200 and cont["result"]["status"] == "complete",
              str(cont)[:240])
        mism = []
        for idx in range(N):
            code, rd = read_page(eid_t, idx)
            if code != 200 or rd["pages"][0]["data_hex"] != image_t[idx * PAGE: (idx + 1) * PAGE].hex():
                mism.append(idx)
        check("T 证 16 页全部等于当时的 T 镜像（B 已被 U 覆写）", not mism, str(mism))
        code, rd = read_page(eid_t, 0)
        check("读取返回当时镜像摘要", rd["image_sha256"] == fw.sha256_hex(image_t))
        check("读取返回实读条数", rd["pages_read_at_boot"] == N)
        check("实存字节数可查",
              rd["capacity"]["used_bytes"] == LIMIT, str(rd["capacity"]))

        # ------------------------------------------------------------------ #
        info("6. 额度已满：再次留证超额，启动照常，日志说明原因")
        code, rb3 = call("POST", "/api/boot/reboot", {
            "note": "额度满仍要求留证",
            "evidence": {"enabled": True},
        })
        check("超额不影响试启动 U（启动照常）",
              code == 200 and rb3["selected_slot"] == "B"
              and rb3["role"] == "trial", str(rb3)[:240])
        check("留证结果超额失败", rb3["evidence"]["ok"] is False
              and rb3["evidence"]["error_code"] == "EVIDENCE_CAPACITY_EXCEEDED")
        log_ev = summary_ev(logs_by_id()[rb3["event_id"]])
        check("日志说明留证失败原因",
              log_ev.get("status") == "failed"
              and "EVIDENCE_CAPACITY_EXCEEDED" == log_ev.get("error_code")
              and "超过可用额度" in (log_ev.get("message") or ""), str(log_ev))
        check("超额后额度不变", cap()["used_bytes"] == LIMIT, str(cap()))
        check("已有两份仍可读",
              read_page(eid_a, 0)[0] == 200 and read_page(eid_t, 15)[0] == 200)

        # ------------------------------------------------------------------ #
        info("7. 删除 A 留证：日志显示已删除，其余可读，额度立即可用")
        code, dele = call("DELETE", f"/api/evidence/{eid_a}")
        check("删除 200", code == 200 and dele["evidence"]["status"] == "deleted")
        # A 与 T 共享 15 页，只回收 A 独有的第 0 页 256B
        check("删除后额度立即回收 256B",
              dele["capacity"]["used_bytes"] == 4096
              and dele["capacity"]["available_bytes"] == 256,
              str(dele["capacity"]))
        check("日志显示已删除",
              summary_ev(logs_by_id()[event_a])["status"] == "deleted",
              str(summary_ev(logs_by_id()[event_a])))
        check("删除 A 后 T 证仍可读所有页",
              all(read_page(eid_t, i)[0] == 200 for i in range(N)))
        code, gone = read_page(eid_a, 0)
        check("已删除取证不可读", code in (404, 410), str(gone)[:160])

        # ------------------------------------------------------------------ #
        info("8. 模拟写失败：启动照常，取证标失败，额度回到失败前")
        used_before = cap()["used_bytes"]
        code, rb4 = call("POST", "/api/boot/reboot", {
            "note": "模拟留证写失败",
            "evidence": {"enabled": True, "fail_after_pages": 2},
        })
        check("写失败不影响启动", code == 200 and rb4["selected_slot"] in ("A", "B"))
        check("留证结果失败", rb4["evidence"]["ok"] is False
              and rb4["evidence"]["error_code"] == "SIMULATED_WRITE_FAILURE")
        check("额度回到失败前", cap()["used_bytes"] == used_before,
              f"{cap()} vs {used_before}")
        check("T 证仍可读", read_page(eid_t, 0)[0] == 200)

        # ------------------------------------------------------------------ #
        info("9. 未完成留证时硬杀服务 -> 再启动标失败并清理，旧证仍可读")
        code, rb5 = call("POST", "/api/boot/reboot", {
            "note": "留下未完成取证",
            "evidence": {"enabled": True, "read_now_pages": 2},
        })
        check("创建了暂停中的取证", rb5["evidence"]["ok"]
              and rb5["evidence"]["status"] == "paused", str(rb5["evidence"]))
        eid_p = rb5["evidence"]["evidence_id"]
        used_p = cap()["used_bytes"]
        kill_server(proc, logf)
        proc, logf = start_server(db_path, ev_dir, log_path)
        code, got = call("GET", f"/api/evidence/{eid_p}")
        check("重启后未完成取证标为失败",
              code == 200 and got["evidence"]["status"] == "failed"
              and got["evidence"]["error_code"] == "SERVICE_RESTART",
              str(got)[:240])
        check("残留正文已清理（额度只含已完成取证）",
              cap()["used_bytes"] < used_p and cap()["used_bytes"] == 4096,
              f"{cap()} (before {used_p})")
        check("重启后 T 证仍可凭取证号查页",
              read_page(eid_t, 0)[0] == 200
              and read_page(eid_t, 0)[1]["image_sha256"] == fw.sha256_hex(image_t))
        check("失败取证不可读", read_page(eid_p, 0)[0] in (404, 410))

        # ------------------------------------------------------------------ #
        info("10. 启动日志汇总")
        for e in reversed(call("GET", "/api/boot/logs?limit=50")[1]["events"]):
            body = summary_ev(e)
            print(f"  #{e['id']:>2} {e['event_type']:<7} slot={e['selected_slot']} "
                  f"role={e['boot_role'] or '-':<9} "
                  f"evidence={body.get('evidence_id') or '-':<20} "
                  f"status={body.get('status') or '-':<14} {e['reason'][:46]}")
    finally:
        try:
            kill_server(proc, logf)
        except Exception:  # noqa: BLE001
            pass

    failed = [c for c in CHECKS if not c[1]]
    print("\n" + "=" * 72)
    if failed:
        print(f"EVIDENCE DRILL FINISHED WITH {len(failed)} FAILURE(S):")
        for name, _, detail in failed:
            print(f"  - {name}: {detail}")
        print(f"uvicorn 日志见: {log_path}")
        return 1
    print(f"ALL EVIDENCE DRILL CHECKS PASSED ({len(CHECKS)} assertions)")
    print(f"（临时库、取证卷与服务日志保留在 {tmp}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
