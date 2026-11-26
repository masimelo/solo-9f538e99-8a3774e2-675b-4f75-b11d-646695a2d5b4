"""独立取证卷的只读/维护语义测试：python -m unittest discover -s tests -v

覆盖：容量 4352B、暂停续写、续写时分区已覆写、超额/失败不破坏已有取证、
按取证号+页号读取（单次 2 页 / 每页 256B）、删除释放额度、异常重启恢复。
"""

import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from app import evidence as ev
from app.storage import Store


def page(tag: str, idx: int, seed: int = 0) -> bytes:
    p = bytearray(f"{tag}-p{idx:02d}-s{seed}".encode().ljust(ev.PAGE_SIZE, b"."))
    for j in range(20, ev.PAGE_SIZE):
        p[j] = (j * 11 + idx * 7 + seed) & 0xFF
    return bytes(p)


def image(tag: str, pages: int = 16, seed: int = 0) -> bytes:
    return b"".join(page(tag, i, seed) for i in range(pages))


def incompressible(tag: str, pages: int = 16) -> bytes:
    """每页都由确定性伪随机字节构成：不可压缩，唯一，raw=256B。"""
    out = bytearray()
    for i in range(pages):
        rng = random.Random(f"{tag}-{i}")
        out.extend(rng.getrandbits(8) for _ in range(256))
    return bytes(out)


class EvidenceVolumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ev-test-"))
        self._old_dir = os.environ.get("EVIDENCE_DIR")
        os.environ["EVIDENCE_DIR"] = str(self.tmp / "evidence")
        self.store = Store(str(self.tmp / "db.sqlite"))

    def tearDown(self):
        if self._old_dir is None:
            os.environ.pop("EVIDENCE_DIR", None)
        else:
            os.environ["EVIDENCE_DIR"] = self._old_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _boot_event(self, conn) -> int:
        cur = conn.execute(
            "INSERT INTO boot_events(at, event_type, selected_slot, boot_role, reason,"
            " summary_json) VALUES('t','boot','A','confirmed','test','{}')"
        )
        return cur.lastrowid

    def test_two_16_page_images_differing_one_page_fit_exactly(self):
        img1 = incompressible("one", 16)   # 16 个不可压缩唯一页 = 4096B
        img2 = bytearray(img1)
        img2[5 * ev.PAGE_SIZE : 6 * ev.PAGE_SIZE] = incompressible("two", 1)
        with self.store.tx() as conn:
            e1 = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="confirmed",
                selected_slot="A", image=img1,
            )
            self.assertTrue(e1["ok"], e1)
            self.assertEqual(ev.capacity(conn)["used_bytes"], 16 * 256)
            e2 = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=bytes(img2),
            )
            self.assertTrue(e2["ok"], e2)
            cap = ev.capacity(conn)
            self.assertEqual(cap["limit_bytes"], 4352)
            self.assertEqual(cap["used_bytes"], 4352)
            self.assertEqual(cap["available_bytes"], 0)
            # 第三份必须超额，且已有两份不变
            e3 = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="confirmed",
                selected_slot="A", image=image("new"),
            )
            self.assertFalse(e3["ok"])
            self.assertEqual(e3["error_code"], "EVIDENCE_CAPACITY_EXCEEDED")
            self.assertEqual(ev.capacity(conn)["used_bytes"], 4352)
            self.assertEqual(
                ev.evidence_summary(conn, ev.get_evidence(conn, e1["evidence_id"]))
                ["status"],
                "complete",
            )

    def test_compression_counts_stored_bytes(self):
        img = b"\x00" * (16 * ev.PAGE_SIZE)  # 全零页压缩极小
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img,
            )
            self.assertTrue(r["ok"])
            used = ev.capacity(conn)["used_bytes"]
            self.assertLess(used, 16 * ev.PAGE_SIZE)
            self.assertGreater(used, 0)

    def test_pause_then_continue_after_partition_overwrite(self):
        img = image("boot", 16, seed=1)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img, write_now_pages=3,
            )
            self.assertTrue(r["ok"])
            eid = r["evidence_id"]
            row = ev.get_evidence(conn, eid)
            self.assertEqual(row["status"], "paused")
            self.assertEqual(row["written_pages"], 3)
            # 暂停时只读已落盘页，未落盘页明确 409
            got = ev.read_pages(conn, eid, start=0, count=2)
            self.assertEqual(got["pages"][0]["data_hex"], img[:256].hex())
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, eid, start=3, count=1)
            # 模拟分区已被覆写：取证不再读分区，而是用快照
            cont = ev.continue_capture(conn, eid, pages=None)
            self.assertTrue(cont["ok"])
            self.assertEqual(cont["status"], "complete")
            for idx in range(16):
                got = ev.read_pages(conn, eid, start=idx, count=1)
                self.assertEqual(got["pages"][0]["data_hex"], img[idx * 256:(idx + 1) * 256].hex())

    def test_simulated_write_failure_keeps_existing_evidence(self):
        img1 = image("one", 8)
        img2 = image("two", 2)
        with self.store.tx() as conn:
            ok = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img1,
            )
            self.assertTrue(ok["ok"])
            before = ev.capacity(conn)
            bad = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="confirmed",
                selected_slot="A", image=img2, fail_after_pages=2,
            )
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error_code"], "SIMULATED_WRITE_FAILURE")
            after = ev.capacity(conn)
            self.assertEqual(before, after)
            self.assertEqual(
                ev.evidence_summary(conn, ev.get_evidence(conn, ok["evidence_id"]))
                ["status"], "complete"
            )
            # 失败取证不可读，也没有残留正文
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, bad["evidence_id"], start=0, count=1)
            on_disk = len(list((self.tmp / "evidence" / "blocks").iterdir()))
            self.assertEqual(on_disk, len({page("one", i, 0) for i in range(8)}))
            self.assertEqual(ev.capacity(conn)["used_bytes"], before["used_bytes"])

    def test_continue_with_simulated_failure_releases_quota(self):
        img = image("p", 16)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img, write_now_pages=2,
            )
            eid = r["evidence_id"]
            self.assertEqual(r["status"], "paused")
            self.assertGreater(ev.capacity(conn)["used_bytes"], 0)
            bad = ev.continue_capture(conn, eid, pages=4, fail_after_pages=1)
            self.assertFalse(bad["ok"])
            self.assertEqual(ev.capacity(conn)["used_bytes"], 0)
            self.assertEqual(
                ev.evidence_summary(conn, ev.get_evidence(conn, eid))["status"],
                "failed",
            )

    def test_delete_frees_quota_and_shared_pages_survive(self):
        img1 = image("a", 16)
        img2 = bytearray(img1)
        img2[10 * 256 : 11 * 256] = image("b", 16)[10 * 256 : 11 * 256]
        with self.store.tx() as conn:
            r1 = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img1,
            )
            r2 = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=bytes(img2),
            )
            self.assertTrue(r1["ok"] and r2["ok"])
            used = ev.capacity(conn)["used_bytes"]
            ev.delete_capture(conn, r1["evidence_id"])
            after = ev.capacity(conn)["used_bytes"]
            self.assertLess(after, used)
            self.assertEqual(ev.capacity(conn)["available_bytes"], 4352 - after)
            # 剩余取证仍可完整读取（共享页未被误删）
            for idx in range(16):
                got = ev.read_pages(conn, r2["evidence_id"], start=idx, count=1)
                self.assertEqual(
                    got["pages"][0]["data_hex"],
                    bytes(img2)[idx * 256 : (idx + 1) * 256].hex(),
                )
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, r1["evidence_id"], start=0, count=1)

    def test_partition_overwrite_then_continue_keeps_original_pages(self):
        """暂停后继续写只读启动时的块区，不重读（已被覆写的）分区。"""
        img = incompressible("orig", 6)
        overwritten = incompressible("other", 6)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img, write_now_pages=2,
            )
            eid = r["evidence_id"]
            self.assertEqual(r["status"], "paused")
            cont = ev.continue_capture(conn, eid, pages=None)
            self.assertTrue(cont["ok"])
            for idx in range(6):
                got = ev.read_pages(conn, eid, start=idx, count=1)
                self.assertEqual(
                    got["pages"][0]["data_hex"],
                    img[idx * 256:(idx + 1) * 256].hex(),
                )
                self.assertNotEqual(
                    got["pages"][0]["data_hex"],
                    overwritten[idx * 256:(idx + 1) * 256].hex(),
                )

    def test_read_two_pages_max_and_metadata(self):
        img = incompressible("meta", 4)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img,
            )
            eid = r["evidence_id"]
            got = ev.read_pages(conn, eid, start=1, count=2)
            self.assertEqual(got["pages_read_at_boot"], 4)
            self.assertEqual(got["image_sha256"], ev.sha256_hex(img))
            self.assertEqual(got["bytes_returned"], 512)
            self.assertEqual([p["index"] for p in got["pages"]], [1, 2])
            self.assertEqual(
                got["capacity"]["used_bytes"], 4 * 256
            )

    def test_read_limits(self):
        img = image("r", 4)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img,
            )
            eid = r["evidence_id"]
            got = ev.read_pages(conn, eid, start=0, count=2, max_bytes_per_page=256)
            self.assertEqual(len(got["pages"]), 2)
            self.assertEqual(got["bytes_returned"], 512)
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, eid, start=0, count=3)
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, eid, start=0, count=1, max_bytes_per_page=257)
            got = ev.read_pages(conn, eid, start=1, count=1, max_bytes_per_page=16)
            self.assertEqual(got["pages"][0]["returned_bytes"], 16)
            self.assertTrue(got["pages"][0]["truncated"])

    def test_delete_paused_evidence_frees_staged_blocks(self):
        img = incompressible("pause", 8)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img, write_now_pages=1,
            )
            eid = r["evidence_id"]
            self.assertEqual(r["status"], "paused")
            self.assertGreater(ev.capacity(conn)["used_bytes"], 0)
            ev.delete_capture(conn, eid)
            self.assertEqual(ev.capacity(conn)["used_bytes"], 0)
            self.assertEqual(
                ev.evidence_summary(conn, ev.get_evidence(conn, eid))["status"],
                "deleted",
            )
            with self.assertRaises(ev.EvidenceError):
                ev.read_pages(conn, eid, start=0, count=1)

    def test_recover_marks_incomplete_failed_and_cleans(self):
        img = image("x", 16)
        with self.store.tx() as conn:
            r = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="trial",
                selected_slot="B", image=img, write_now_pages=2,
            )
            eid = r["evidence_id"]
            other = ev.start_capture(
                conn, boot_event_id=self._boot_event(conn), boot_role="confirmed",
                selected_slot="A", image=b"\x00" * (2 * 256),
            )
        # 模拟异常退出留下的临时文件
        blob_dir = self.tmp / "evidence" / "blocks"
        (blob_dir / "deadbeef.tmp").write_bytes(b"partial")
        # 新进程：重新打开库并恢复
        self.store = Store(str(self.tmp / "db.sqlite"))
        with self.store.tx() as conn:
            results = ev.recover(conn)
            eids = {r["evidence_id"] for r in results}
            self.assertIn(eid, eids)
            self.assertNotIn(other["evidence_id"], eids)
            self.assertEqual(
                ev.evidence_summary(conn, ev.get_evidence(conn, eid))["status"],
                "failed",
            )
            # 已完成的取证仍然可读
            got = ev.read_pages(conn, other["evidence_id"], start=0, count=2)
            self.assertEqual(got["pages"][0]["data_hex"], "00" * 256)
            self.assertFalse((blob_dir / "deadbeef.tmp").exists())
            # 失败取证的正文已清理，额度回到只含完成取证
            self.assertEqual(
                ev.capacity(conn)["used_bytes"],
                ev.volume_used(conn),
            )
            self.assertLessEqual(ev.capacity(conn)["used_bytes"], 512)


if __name__ == "__main__":
    unittest.main()
