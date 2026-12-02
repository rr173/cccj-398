"""阅点服务的单元/集成测试（标准库 unittest，无第三方依赖）。

运行：
  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from reading_point.api import build_server  # noqa: E402
from reading_point.demo import run_demo  # noqa: E402
from reading_point.errors import ManuscriptWithdrawn, PageNotPublic  # noqa: E402
from reading_point.images import code_for_seed, tiny_png  # noqa: E402
from reading_point.service import (  # noqa: E402
    OUTCOME_ATTACHED,
    OUTCOME_REJECTED,
    REASON_NO_RECEIPT,
    REASON_RECEIPT_VERIFIED,
    LibraryService,
)
from reading_point.shapes import validate_shape  # noqa: E402

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def make_ann(code: str, *, ordinal=3, label="第三页", created="2026-09-18T08:00:00Z",
             annotation_id="ann-test-1") -> bytes:
    return json.dumps(
        {
            "annotation_id": annotation_id,
            "format": "rp-offline-annotation/1",
            "page": {"image_code": code, "ordinal": ordinal, "label": label,
                     "edition_version": "v1"},
            "shape": {"kind": "rect", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.05},
            "text": "测试批注",
            "created_at": created,
        },
        ensure_ascii=False,
    ).encode("utf-8")


class ABEvidenceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "rp.db"
        self.svc = LibraryService(self.db)

    def tearDown(self):
        self.svc.close()
        self._tmp.cleanup()

    def _build_ab_world(self):
        svc = self.svc
        svc.create_manuscript("M1", "同一本手稿")
        svc.add_page("M1", "p1", seed="s1")
        svc.add_page("M1", "p2", seed="s2")
        svc.add_page("M1", "p3", seed="shared-page-3")
        ed = svc.release_edition(
            "M1", "v1",
            [{"page_id": "p1", "ordinal": 1, "label": "第一页"},
             {"page_id": "p2", "ordinal": 2, "label": "第二页"},
             {"page_id": "p3", "ordinal": 3, "label": "第三页"}])
        svc.create_borrow("M1", "甲", "B-JIA")
        svc.create_borrow("M1", "乙", "B-YI")
        rc = svc.record_receipt(
            "B-JIA", "p3", edition_id=ed["edition_id"], ordinal=3,
            label="第三页", evidence="交接单-A")
        code = svc.get_page("p3")["image_code"]
        return ed, rc, code

    def test_identical_annotations_only_receipt_holder_attaches(self):
        _, rc, code = self._build_ab_world()
        ann = make_ann(code)
        self.svc.withdraw_manuscript("M1", "撤回", at="2026-09-20T18:00:00Z")

        with self.assertRaises(ManuscriptWithdrawn):
            self.svc.create_borrow("M1", "新人", "B-NEW")

        ra = self.svc.ingest_annotation(
            "B-JIA", ann, arrived_at="2026-09-22T11:00:00Z")
        rb = self.svc.ingest_annotation(
            "B-YI", ann, arrived_at="2026-09-22T11:05:00Z")

        self.assertEqual(ra["raw_sha256"], rb["raw_sha256"])
        self.assertNotEqual(ra["submission_id"], rb["submission_id"])
        da, db_ = ra["decision"], rb["decision"]
        self.assertEqual(da["outcome"], OUTCOME_ATTACHED)
        self.assertEqual(da["reason_code"], REASON_RECEIPT_VERIFIED)
        self.assertEqual(da["resolved_page_id"], "p3")
        self.assertEqual(da["matched_receipt_id"], rc["receipt_id"])
        self.assertEqual(da["late_after_withdrawal"], 1)
        self.assertEqual(db_["outcome"], OUTCOME_REJECTED)
        self.assertEqual(db_["reason_code"], REASON_NO_RECEIPT)
        self.assertIsNone(db_["resolved_page_id"])

        # 乙的借阅详情：零凭证 + 拒绝判定
        yi = self.svc.get_borrow("B-YI")
        self.assertEqual(yi["receipts"], [])
        self.assertEqual(yi["decision_counts"]["rejected"], 1)
        jia = self.svc.get_borrow("B-JIA")
        self.assertEqual(jia["decision_counts"]["attached"], 1)

    def test_restart_reopens_and_keeps_original_decisions(self):
        _, _, code = self._build_ab_world()
        ann = make_ann(code)
        ra = self.svc.ingest_annotation("B-JIA", ann)
        rb = self.svc.ingest_annotation("B-YI", ann)
        sha_a = ra["raw_sha256"]
        sub_a = ra["submission_id"]
        self.svc.close()

        svc2 = LibraryService(self.db)
        try:
            decisions = {d["borrow_id"]: d for d in svc2.list_decisions()}
            self.assertEqual(decisions["B-JIA"]["outcome"], OUTCOME_ATTACHED)
            self.assertEqual(decisions["B-JIA"]["resolved_page_id"], "p3")
            self.assertEqual(decisions["B-YI"]["outcome"], OUTCOME_REJECTED)
            self.assertEqual(decisions["B-YI"]["reason_code"], REASON_NO_RECEIPT)
            raw = svc2.get_submission_raw(sub_a)
            self.assertEqual(hashlib_sha(raw), sha_a)
            self.assertTrue(svc2.verify_integrity()["ok"])
        finally:
            svc2.close()
        # 防止 tearDown 再次 close 已关闭连接报错
        self.svc = LibraryService(self.db)

    def test_cross_manuscript_same_content_is_scoped_by_borrow_receipt(self):
        svc = self.svc
        svc.create_manuscript("M1", "稿一")
        svc.create_manuscript("M2", "稿二")
        svc.add_page("M1", "px", seed="identical-scan")
        svc.add_page("M2", "qy", seed="identical-scan")  # 字节完全相同
        self.assertEqual(svc.get_page("px")["image_code"],
                         svc.get_page("qy")["image_code"])
        e1 = svc.release_edition("M1", "v1", [{"page_id": "px", "ordinal": 3,
                                               "label": "第三页"}])
        e2 = svc.release_edition("M2", "v1", [{"page_id": "qy", "ordinal": 2,
                                               "label": "第二叶"}])
        svc.create_borrow("M1", "甲", "B1")
        svc.create_borrow("M2", "丁", "B2")
        svc.create_borrow("M2", "戊", "B3")  # 仅分配号
        svc.record_receipt("B1", "px", edition_id=e1["edition_id"], ordinal=3,
                           label="第三页")
        svc.record_receipt("B2", "qy", edition_id=e2["edition_id"], ordinal=2,
                           label="第二叶")
        code = svc.get_page("px")["image_code"]
        code_only = json.dumps(
            {"page": {"image_code": code},
             "shape": {"kind": "point", "x": 0.1, "y": 0.1}}).encode()

        r1 = svc.ingest_annotation("B1", code_only)
        r2 = svc.ingest_annotation("B2", code_only)
        r3 = svc.ingest_annotation("B3", code_only)
        self.assertEqual(r1["decision"]["resolved_page_id"], "px")
        self.assertEqual(r2["decision"]["resolved_page_id"], "qy")
        self.assertEqual(r3["decision"]["outcome"], OUTCOME_REJECTED)
        self.assertEqual(r3["decision"]["reason_code"], REASON_NO_RECEIPT)

        # 带 M1 页序线索的包交给丁（其 receipt 是 M2 同码但不同位）-> 隔离待裁
        mismatch = make_ann(code, ordinal=3, label="第三页")
        rm = svc.ingest_annotation("B2", mismatch)
        self.assertEqual(rm["decision"]["outcome"], "quarantined")
        self.assertEqual(rm["decision"]["reason_code"], "receipt_position_mismatch")


class EditionSyncTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.svc = LibraryService(self.tmp / "rp.db")

    def tearDown(self):
        self.svc.close()
        self._tmp.cleanup()

    def test_reorder_syncs_public_ref_and_keeps_original_snapshot(self):
        svc = self.svc
        svc.create_manuscript("M3", "公开稿")
        for pid, seed in [("a", "qa"), ("b", "qb"), ("c", "qc")]:
            svc.add_page("M3", pid, seed=seed)
        v1 = svc.release_edition(
            "M3", "v1",
            [{"page_id": "a", "ordinal": 1, "label": "第一页"},
             {"page_id": "b", "ordinal": 2, "label": "第二页"},
             {"page_id": "c", "ordinal": 3, "label": "第三页"}])
        svc.create_borrow("M3", "丙", "BING")
        svc.record_receipt("BING", "b", edition_id=v1["edition_id"], ordinal=2,
                           label="第二页")
        code_b = svc.get_page("b")["image_code"]
        res = svc.ingest_annotation("BING", make_ann(
            code_b, ordinal=2, label="第二页", annotation_id="m3-b"))
        pub = svc.publish_annotation(res["annotation"]["annotation_id"],
                                    at="2026-09-03T10:00:00Z")
        self.assertEqual(pub["ordinal"], 2)

        v2 = svc.release_edition(
            "M3", "v2",
            [{"page_id": "b", "ordinal": 1, "label": "第二页（修订名）"},
             {"page_id": "c", "ordinal": 2, "label": "第三页"},
             {"page_id": "a", "ordinal": 3, "label": "第一页"}])
        sync = v2["reference_sync"]
        self.assertEqual(sync["updated"], 1)
        self.assertEqual(sync["changes"][0]["to"]["ordinal"], 1)
        self.assertEqual(sync["changes"][0]["to"]["label"], "第二页（修订名）")

        pubs = svc.public_annotations("M3")
        self.assertEqual(len(pubs), 1)
        self.assertEqual(pubs[0]["page"]["ordinal"], 1)
        self.assertEqual(pubs[0]["page"]["edition_version"], "v2")

        detail = svc.get_borrow("BING")
        snap = detail["receipts"][0]["snapshot"]
        self.assertEqual((snap["edition_version"], snap["ordinal"], snap["label"]),
                         ("v1", 2, "第二页"))
        self.assertEqual(detail["receipts"][0]["current_reference"]["ordinal"], 1)
        self.assertTrue(svc.verify_integrity()["ok"])

    def test_later_page_withdrawal_hides_public_annotation_but_preserves_it(self):
        svc = self.svc
        svc.create_manuscript("M4", "邻卷")
        svc.add_page("M4", "r1", seed="r1")
        svc.add_page("M4", "r2", seed="r2")
        ed = svc.release_edition(
            "M4", "v1",
            [{"page_id": "r1", "ordinal": 1, "label": "第一页"},
             {"page_id": "r2", "ordinal": 2, "label": "第二页"}])
        svc.create_borrow("M4", "庚", "GENG")
        svc.record_receipt("GENG", "r1", edition_id=ed["edition_id"], ordinal=1,
                           label="第一页")
        code = svc.get_page("r1")["image_code"]
        res = svc.ingest_annotation("GENG", make_ann(
            code, ordinal=1, label="第一页", annotation_id="m4-r1"))
        svc.publish_annotation(res["annotation"]["annotation_id"])
        self.assertEqual(len(svc.public_annotations("M4")), 1)

        svc.withdraw_page("r1", "单页撤回")
        self.assertEqual(svc.public_annotations("M4"), [])
        with self.assertRaises(PageNotPublic):
            svc.public_page("r1")
        # 同稿另一页仍公开
        self.assertEqual(svc.public_page("r2")["page_id"], "r2")
        # 保全通道仍能看到原页、凭证与批注判定
        bundle = svc.preservation_page("r1")
        self.assertFalse(bundle["visibility"]["public"])
        self.assertEqual(len(bundle["receipts"]), 1)
        self.assertEqual(bundle["annotations"][0]["state"], OUTCOME_ATTACHED)
        self.assertTrue(svc.verify_integrity()["ok"])


class PayloadValidationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.svc = LibraryService(Path(self._tmp.name) / "rp.db")
        self.svc.create_manuscript("M", "m")
        self.svc.add_page("M", "p", seed="x")
        ed = self.svc.release_edition("M", "v1", [{"page_id": "p", "ordinal": 1}])
        self.svc.create_borrow("M", "u", "B1")
        self.svc.record_receipt("B1", "p", edition_id=ed["edition_id"], ordinal=1)

    def tearDown(self):
        self.svc.close()
        self._tmp.cleanup()

    def test_garbage_bytes_get_payload_invalid_decision_and_raw_kept(self):
        res = self.svc.ingest_annotation("B1", b"{not json", arrived_at="2026-09-01T00:00:00Z")
        self.assertEqual(res["decision"]["reason_code"], "payload_invalid")
        self.assertFalse(res["annotation"] is None)
        raw = self.svc.get_submission_raw(res["submission_id"])
        self.assertEqual(raw, b"{not json")

    def test_bad_shape_rejected(self):
        code = self.svc.get_page("p")["image_code"]
        bad = json.dumps({"page": {"image_code": code},
                          "shape": {"kind": "rect", "x": 0.9, "y": 0, "w": 0.5, "h": 0.1}}).encode()
        res = self.svc.ingest_annotation("B1", bad)
        self.assertEqual(res["decision"]["reason_code"], "payload_invalid")

    def test_bad_ordinal_is_recorded_as_decision_not_raised(self):
        code = self.svc.get_page("p")["image_code"]
        bad = json.dumps({"page": {"image_code": code, "ordinal": 0},
                          "shape": {"kind": "point", "x": 0.1, "y": 0.1}}).encode()
        res = self.svc.ingest_annotation("B1", bad)
        self.assertEqual(res["decision"]["outcome"], OUTCOME_REJECTED)
        self.assertEqual(res["decision"]["reason_code"], "payload_invalid")
        # 提交字节与原判定仍然落库，可重启回查
        self.assertIsNotNone(self.svc.get_submission_raw(res["submission_id"]))

    def test_unknown_borrow_recorded_and_rejected(self):
        res = self.svc.ingest_annotation("GHOST", b'{"page":{"image_code":"img_x"},"shape":{"kind":"point","x":0,"y":0}}')
        self.assertEqual(res["decision"]["reason_code"], "borrow_not_found")
        self.assertEqual(self.svc.list_decisions(borrow_id="GHOST")[0]["borrow_id"], "GHOST")

    def test_shape_and_image_primitives(self):
        self.assertEqual(code_for_seed("a"), code_for_seed("a"))
        self.assertNotEqual(code_for_seed("a"), code_for_seed("b"))
        self.assertTrue(tiny_png("a").startswith(PNG_SIG))
        validate_shape({"kind": "polygon", "points": [[0, 0], [1, 0], [0, 1]]})
        with self.assertRaises(Exception):
            validate_shape({"kind": "point", "x": 2, "y": 0})


class DemoAndCliTest(unittest.TestCase):
    def test_demo_report_all_checks_pass(self):
        with tempfile.TemporaryDirectory() as td:
            report = run_demo(Path(td) / "demo.db", verbose=False)
        self.assertTrue(report["ok"], report.get("failures"))
        self.assertGreaterEqual(report["checks_total"], 40)
        self.assertEqual(report["jia"]["decision"]["outcome"], OUTCOME_ATTACHED)
        self.assertEqual(report["yi"]["decision"]["outcome"], OUTCOME_REJECTED)

    def test_cli_demo_subprocess_exit_zero(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cli-demo.db"
            proc = subprocess.run(
                [sys.executable, "-m", "reading_point.cli", "demo", "--db", str(db)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("演示全部通过", proc.stdout)
            self.assertTrue(db.exists())


class HttpBoundaryTest(unittest.TestCase):
    def test_http_public_boundary_and_ingest(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "demo.db"
            report = run_demo(db, verbose=False)
            svc = LibraryService(db)
            httpd = build_server(svc, "127.0.0.1", 0)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                def get(path):
                    return urllib.request.urlopen(base + path, timeout=10)

                with get("/api/public/index") as r:
                    index = json.loads(r.read().decode())
                ms_ids = {m["ms_id"] for m in index["manuscripts"]}
                self.assertNotIn("M1", ms_ids)
                self.assertIn("M3", ms_ids)

                with get("/api/public/annotations") as r:
                    pubs = json.loads(r.read().decode())["annotations"]
                pub_ids = {a["annotation_id"] for a in pubs}
                # 甲挂在撤回 M1 原页上的批注绝不出现在公共流
                self.assertNotIn(report["jia"]["annotation_id"], pub_ids)
                self.assertTrue(any(a["page"]["page_id"] == "pg_m3_q2"
                                   and a["page"]["ordinal"] == 3 for a in pubs))

                # 撤回页的公开 API -> 404
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    get("/api/public/pages/pg_m1_p3")
                self.assertEqual(cm.exception.code, 404)

                # 公开 HTML 首页可访问且含索引标题
                with get("/") as r:
                    html = r.read().decode("utf-8")
                self.assertIn("公开索引", html)
                self.assertNotIn("pg_m1_p3", html)

                # 小图代号图可取（PNG）
                with get("/img/img_8b2c525f6e8552f2.png") as r:
                    png = r.read()
                self.assertTrue(png.startswith(PNG_SIG))

                # 经 HTTP 原始字节通道再交回一份字节一致包给乙 -> 仍被拒
                ann = (ROOT / "examples" / "ann_page3.json").read_bytes()
                req = urllib.request.Request(
                    base + "/api/internal/ingest?borrow_id=B-YI-0002",
                    data=ann, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=10) as r:
                    ing = json.loads(r.read().decode())
                self.assertEqual(ing["decision"]["reason_code"], REASON_NO_RECEIPT)

                # 保全通道可查甲的原借阅
                with get("/api/preservation/borrows/B-JIA-0001") as r:
                    bj = json.loads(r.read().decode())
                self.assertEqual(bj["status"], "transferred")
                self.assertEqual(bj["receipts"][0]["snapshot"]["ordinal"], 3)
            finally:
                httpd.shutdown()
                httpd.server_close()
                svc.close()
                thread.join(timeout=5)


def hashlib_sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    unittest.main(verbosity=2)
