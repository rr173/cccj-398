"""端到端情景演示：学校阅点的 A/B 对照与四项硬需求。

运行：``python -m reading_point.cli demo``

时间线使用固定时间戳，便于复现“撤稿前批注晚到 / 页序修订 / 公开版发新 /
撤回后公开边界”。脚本末尾关闭连接并以同一库文件重新打开，模拟进程重启，
复核原页与原判定仍可查。
"""

from __future__ import annotations

import json
from pathlib import Path

from .errors import ManuscriptWithdrawn, PageNotPublic
from .service import (
    OUTCOME_ATTACHED,
    OUTCOME_REJECTED,
    REASON_NO_RECEIPT,
    REASON_RECEIPT_VERIFIED,
    LibraryService,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
DEFAULT_DB = REPO_ROOT / "data" / "demo.db"

# ---- 固定时间线 ---------------------------------------------------------
T_SETUP = "2026-09-01T09:00:00Z"
T_JIA_BORROW = "2026-09-01T09:05:00Z"
T_YI_BORROW = "2026-09-01T09:06:00Z"
T_JIA_RECEIPT = "2026-09-01T09:30:00Z"
T_M1_V2 = "2026-09-12T09:00:00Z"
T_M2_SETUP = "2026-09-02T09:00:00Z"
T_M3_SETUP = "2026-09-02T09:00:00Z"
T_M3_BORROW = "2026-09-02T09:05:00Z"
T_M3_RECEIPT = "2026-09-02T09:30:00Z"
T_M3_ANN = "2026-09-03T10:00:00Z"
T_M3_V2 = "2026-09-25T09:00:00Z"
T_M4_SETUP = "2026-09-04T09:00:00Z"
T_M4_ANN = "2026-09-05T10:00:00Z"
T_WITHDRAW_M1 = "2026-09-20T18:00:00Z"
T_TRANSFER_JIA = "2026-09-21T09:00:00Z"
T_LATE = "2026-09-22T11:30:00Z"
T_WITHDRAW_M4_R1 = "2026-09-26T10:00:00Z"

SEED_C3 = "rp-demo/shared-scan-page-3"  # M1 第3页 与 M2 某页扫描内容完全相同


class Checks:
    def __init__(self, verbose: bool = True):
        self.verbose = verbose
        self.items: list[tuple[str, bool, str]] = []
        self.failures: list[str] = []

    def section(self, title: str) -> None:
        if self.verbose:
            print(f"\n=== {title} ===")

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        self.items.append((name, bool(cond), detail))
        if cond:
            if self.verbose:
                print(f"  [PASS] {name}")
        else:
            self.failures.append(name)
            if self.verbose:
                print(f"  [FAIL] {name} :: {detail}")
        return bool(cond)

    @property
    def ok(self) -> bool:
        return not self.failures


def _load_example(name: str) -> bytes:
    return (EXAMPLES / name).read_bytes()


def run_demo(db_path: str | Path | None = None, *, verbose: bool = True) -> dict:
    db_path = Path(db_path) if db_path else DEFAULT_DB
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    c = Checks(verbose=verbose)
    svc = LibraryService(db_path)

    try:
        # ------------------------------------------------------------------
        c.section("1. 建手稿与本地小图片页（含跨手稿完全相同内容页）")
        svc.create_manuscript("M1", "《河渠图志》残稿（撤回示例）", at=T_SETUP)
        svc.create_manuscript("M2", "《舆地纪胜》抄本（另一种手稿）", at=T_M2_SETUP)
        svc.create_manuscript("M3", "《水经注》校勘本（公开版发新示例）", at=T_M3_SETUP)
        svc.create_manuscript("M4", "《邻卷》（单页撤回示例）", at=T_M4_SETUP)

        svc.add_page("M1", "pg_m1_p1", seed="rp-demo/m1-page-1", at=T_SETUP)
        svc.add_page("M1", "pg_m1_p2", seed="rp-demo/m1-page-2", at=T_SETUP)
        svc.add_page("M1", "pg_m1_p3", seed=SEED_C3, at=T_SETUP)
        svc.add_page("M2", "pg_m2_a", seed="rp-demo/m2-a", at=T_M2_SETUP)
        svc.add_page("M2", "pg_m2_dup", seed=SEED_C3, at=T_M2_SETUP)  # 同字节扫描
        svc.add_page("M3", "pg_m3_q1", seed="rp-demo/m3-q1", at=T_M3_SETUP)
        svc.add_page("M3", "pg_m3_q2", seed="rp-demo/m3-q2", at=T_M3_SETUP)
        svc.add_page("M3", "pg_m3_q3", seed="rp-demo/m3-q3", at=T_M3_SETUP)
        svc.add_page("M4", "pg_m4_r1", seed="rp-demo/m4-r1", at=T_M4_SETUP)
        svc.add_page("M4", "pg_m4_r2", seed="rp-demo/m4-r2", at=T_M4_SETUP)

        c3 = svc.get_page("pg_m1_p3")["image_code"]
        c3_m2 = svc.get_page("pg_m2_dup")["image_code"]
        c.check("不同手稿中同内容扫描页得到相同小图代号", c3 == c3_m2 ==
                json.loads(_load_example("ann_page3.json"))["page"]["image_code"],
                f"{c3} vs {c3_m2}")
        c.check("但两个页实例 page_id 不同",
                svc.get_page("pg_m1_p3")["page_id"] !=
                svc.get_page("pg_m2_dup")["page_id"])

        # ------------------------------------------------------------------
        c.section("2. 固定版次 v1 与借阅号 / 实际收页凭证")
        ed_m1_v1 = svc.release_edition(
            "M1", "v1",
            [{"page_id": "pg_m1_p1", "ordinal": 1, "label": "第一页"},
             {"page_id": "pg_m1_p2", "ordinal": 2, "label": "第二页"},
             {"page_id": "pg_m1_p3", "ordinal": 3, "label": "第三页"}],
            released_at=T_SETUP, note="初始扫描页序（固定版材料）")
        ed_m2_v1 = svc.release_edition(
            "M2", "v1",
            [{"page_id": "pg_m2_a", "ordinal": 1, "label": "甲叶"},
             {"page_id": "pg_m2_dup", "ordinal": 2, "label": "同内容叶（第二叶）"}],
            released_at=T_M2_SETUP)
        ed_m3_v1 = svc.release_edition(
            "M3", "v1",
            [{"page_id": "pg_m3_q1", "ordinal": 1, "label": "第一页"},
             {"page_id": "pg_m3_q2", "ordinal": 2, "label": "第二页"},
             {"page_id": "pg_m3_q3", "ordinal": 3, "label": "第三页"}],
            released_at=T_M3_SETUP)
        ed_m4_v1 = svc.release_edition(
            "M4", "v1",
            [{"page_id": "pg_m4_r1", "ordinal": 1, "label": "第一页"},
             {"page_id": "pg_m4_r2", "ordinal": 2, "label": "第二页"}],
            released_at=T_M4_SETUP)

        svc.create_borrow("M1", "研究员甲", "B-JIA-0001", at=T_JIA_BORROW)
        svc.create_borrow("M1", "研究员乙", "B-YI-0002", at=T_YI_BORROW)
        svc.create_borrow("M3", "研究员丙", "B-BING-0003", at=T_M3_BORROW)
        svc.create_borrow("M2", "研究员丁", "B-DING-0004", at=T_M2_SETUP)
        svc.create_borrow("M2", "研究员戊", "B-WU-0005", at=T_M2_SETUP)
        svc.create_borrow("M4", "研究员庚", "B-GENG-0006", at=T_M4_SETUP)

        # 甲实际收到第 3 页（有交接凭证）；乙只分配了借阅号（无 receipt）
        rc_jia = svc.record_receipt(
            "B-JIA-0001", "pg_m1_p3", edition_id=ed_m1_v1["edition_id"],
            ordinal=3, label="第三页", received_at=T_JIA_RECEIPT,
            evidence="阅点交接单 HD-20260901-M1-P3（甲本人签收）")
        svc.record_receipt(
            "B-DING-0004", "pg_m2_dup", edition_id=ed_m2_v1["edition_id"],
            ordinal=2, label="同内容叶（第二叶）", received_at=T_M2_SETUP,
            evidence="阅点交接单 HD-20260902-M2-DUP（丁签收）")
        svc.record_receipt(
            "B-BING-0003", "pg_m3_q2", edition_id=ed_m3_v1["edition_id"],
            ordinal=2, label="第二页", received_at=T_M3_RECEIPT,
            evidence="阅点交接单 HD-20260902-M3-Q2（丙签收）")
        svc.record_receipt(
            "B-GENG-0006", "pg_m4_r1", edition_id=ed_m4_v1["edition_id"],
            ordinal=1, label="第一页", received_at=T_M4_SETUP,
            evidence="阅点交接单 HD-20260904-M4-R1（庚签收）")
        c.check("甲的借阅名下存在第3页实际接收凭证",
                rc_jia["page_id"] == "pg_m1_p3" and rc_jia["ordinal_at_receipt"] == 3)
        c.check("乙只有借阅号、没有任何收页凭证",
                svc.get_borrow("B-YI-0002")["receipts"] == [])

        # ------------------------------------------------------------------
        c.section("3. 页序/命名修订：M1 发布 v2（原借阅快照保持不变）")
        m1_v2 = svc.release_edition(
            "M1", "v2-corrected",
            [{"page_id": "pg_m1_p3", "ordinal": 1,
              "label": "第一页（校订新序·原第三页）"},
             {"page_id": "pg_m1_p1", "ordinal": 2, "label": "第二页（校订）"},
             {"page_id": "pg_m1_p2", "ordinal": 3, "label": "第三页（校订）"}],
            released_at=T_M1_V2, note="纠正页序与页名")
        c.check("v2 中利害页 pg_m1_p3 改到第 1 位",
                m1_v2["pages"][0]["page_id"] == "pg_m1_p3"
                and m1_v2["pages"][0]["ordinal"] == 1)

        # ------------------------------------------------------------------
        c.section("4. 管理人撤回 M1：禁止新借阅；甲的有效借阅转入保全研修")
        wd = svc.withdraw_manuscript(
            "M1", "原稿撤回，停止一切新借阅与公开检索", at=T_WITHDRAW_M1)
        c.check("M1 状态变为 withdrawn", wd["status"] == "withdrawn")
        blocked = False
        try:
            svc.create_borrow("M1", "新来的研究员", "B-NEW-AFTER-WD", at=T_WITHDRAW_M1)
        except ManuscriptWithdrawn:
            blocked = True
        c.check("撤回后新借阅原稿被拒绝（管理人承诺）", blocked)

        svc.transfer_to_preservation(
            "B-JIA-0001", "甲的有效借阅转入保全研修，已收页长期核对",
            at=T_TRANSFER_JIA)
        c.check("甲的借阅已转入保全研修",
                svc.get_borrow("B-JIA-0001")["status"] == "transferred")

        # ------------------------------------------------------------------
        c.section("5. 撤稿前批注晚到：两份字节一致的离线批注分别经甲、乙交回")
        ann_bytes = _load_example("ann_page3.json")  # 同一份文件字节
        c.check("离线批注引用代号与甲收到的第3页代号一致",
                json.loads(ann_bytes.decode())["page"]["image_code"] == c3)

        res_jia = svc.ingest_annotation(
            "B-JIA-0001", ann_bytes, arrived_at=T_LATE,
            channel="offline-return")
        res_yi = svc.ingest_annotation(
            "B-YI-0002", ann_bytes, arrived_at=T_LATE,
            channel="offline-return")
        c.check("两份批注原始字节哈希一致（字节一致的离线包）",
                res_jia["raw_sha256"] == res_yi["raw_sha256"])
        c.check("两次入库是不同提交记录（不同 submission_id）",
                res_jia["submission_id"] != res_yi["submission_id"])

        dj, dy = res_jia["decision"], res_yi["decision"]
        c.check("甲的批注 -> attached / receipt_verified，挂到保全原页 pg_m1_p3",
                dj["outcome"] == OUTCOME_ATTACHED
                and dj["reason_code"] == REASON_RECEIPT_VERIFIED
                and dj["resolved_page_id"] == "pg_m1_p3"
                and dj["matched_receipt_id"] == rc_jia["receipt_id"],
                json.dumps(dj, ensure_ascii=False))
        c.check("判定标记为‘撤稿前创作、撤稿后晚到’",
                dj["late_after_withdrawal"] == 1
                and dj["detail"].get("late_arrival_after_withdrawal") is True)
        c.check("乙的批注 -> rejected / no_receipt_for_page（仅有借阅号不能挂接）",
                dy["outcome"] == OUTCOME_REJECTED
                and dy["reason_code"] == REASON_NO_RECEIPT
                and dy["resolved_page_id"] is None,
                json.dumps(dy, ensure_ascii=False))

        # 甲的批注挂在撤回原页上：尝试发布公共引用必须被拒绝
        publish_denied = False
        try:
            svc.publish_annotation(res_jia["annotation"]["annotation_id"], at=T_LATE)
        except PageNotPublic:
            publish_denied = True
        c.check("撤回页上的甲批注不能发布为公共批注", publish_denied)

        # ------------------------------------------------------------------
        c.section("6. 跨手稿同内容页：代号相同也不能跨借阅/跨手稿推断")
        cross_payload = {
            "annotation_id": "offline-cross-code-only-01",
            "format": "rp-offline-annotation/1",
            "page": {"image_code": c3},  # 不带页序线索
            "shape": {"kind": "point", "x": 0.1, "y": 0.1},
            "text": "同内容代号的跨稿匹配测试",
            "created_at": "2026-09-20T00:00:00Z",
        }
        cross_bytes = json.dumps(cross_payload, ensure_ascii=False).encode("utf-8")
        res_ding = svc.ingest_annotation(
            "B-DING-0004", cross_bytes, arrived_at="2026-09-22T12:00:00Z")
        res_wu = svc.ingest_annotation(
            "B-WU-0005", cross_bytes, arrived_at="2026-09-22T12:01:00Z")
        c.check("丁凭借阅 M2 同内容页的 receipt 挂到 M2 自己的页实例",
                res_ding["decision"]["outcome"] == OUTCOME_ATTACHED
                and res_ding["decision"]["resolved_page_id"] == "pg_m2_dup",
                json.dumps(res_ding["decision"], ensure_ascii=False))
        c.check("戊只有 M2 借阅号、无收页凭证 -> 同样拒绝（内容相同无用）",
                res_wu["decision"]["outcome"] == OUTCOME_REJECTED
                and res_wu["decision"]["reason_code"] == REASON_NO_RECEIPT)

        # ------------------------------------------------------------------
        c.section("7. 公开版发新：M3 v1 公共批注引用随 v2 同步改定位")
        m3_ann_bytes = _load_example("ann_m3_q2.json")
        res_bing = svc.ingest_annotation(
            "B-BING-0003", m3_ann_bytes, arrived_at=T_M3_ANN)
        pub_bing = svc.publish_annotation(
            res_bing["annotation"]["annotation_id"], at=T_M3_ANN)
        c.check("M3 丙的批注在 v1 发布时定位为第 2 页/第二页",
                pub_bing["ordinal"] == 2 and pub_bing["label"] == "第二页"
                and pub_bing["edition_id"] == ed_m3_v1["edition_id"])

        m3_v2 = svc.release_edition(
            "M3", "v2-reordered",
            [{"page_id": "pg_m3_q3", "ordinal": 1, "label": "第三页（修订序·新第一）"},
             {"page_id": "pg_m3_q1", "ordinal": 2, "label": "第一页（修订）"},
             {"page_id": "pg_m3_q2", "ordinal": 3,
              "label": "第二页（修订命名：水经注·卷二）"}],
            released_at=T_M3_V2, note="纠正页序并改名")
        sync_changes = m3_v2["reference_sync"]["changes"]
        c.check("发新事务内同步了 1 条公共引用：第2页/第二页 -> 第3页/修订名",
                m3_v2["reference_sync"]["updated"] == 1
                and sync_changes[0]["annotation_id"]
                == res_bing["annotation"]["annotation_id"]
                and sync_changes[0]["to"]["ordinal"] == 3
                and "修订命名" in sync_changes[0]["to"]["label"],
                json.dumps(m3_v2["reference_sync"], ensure_ascii=False))

        # M4：公共批注先发布，随后其目标页被单页撤回 -> 引用挂起
        m4_payload = {
            "annotation_id": "offline-ann-m4-r1-09",
            "format": "rp-offline-annotation/1",
            "page": {"image_code": svc.get_page("pg_m4_r1")["image_code"],
                     "ordinal": 1, "label": "第一页", "edition_version": "v1"},
            "shape": {"kind": "rect", "x": 0.05, "y": 0.05, "w": 0.2, "h": 0.04},
            "text": "M4 将被单页撤回的公共批注",
            "created_at": "2026-09-05T09:00:00Z",
        }
        res_geng = svc.ingest_annotation(
            "B-GENG-0006", json.dumps(m4_payload, ensure_ascii=False).encode(),
            arrived_at=T_M4_ANN)
        pub_geng = svc.publish_annotation(
            res_geng["annotation"]["annotation_id"], at=T_M4_ANN)
        svc.withdraw_page("pg_m4_r1", "某页撤回，仅保留同稿其他公开页",
                         at=T_WITHDRAW_M4_R1)
        c.check("M4 撤回页上的公共引用被挂起",
                svc._q1("SELECT state,suspend_reason FROM public_refs "
                        "WHERE annotation_id=?",
                        (pub_geng["annotation_id"],))["state"] == "suspended")

        # ------------------------------------------------------------------
        c.section("8. 访客视角：公开索引与公共批注的边界")
        index = svc.public_index()
        public_ms_ids = {m["ms_id"] for m in index["manuscripts"]}
        c.check("公开索引仍包含 M2、M3、M4", {"M2", "M3", "M4"} <= public_ms_ids,
                str(public_ms_ids))
        c.check("公开索引中查不到已撤回的 M1", "M1" not in public_ms_ids)
        m4_index = next(m for m in index["manuscripts"] if m["ms_id"] == "M4")
        c.check("M4 索引只显示未撤回的 pg_m4_r2，撤回页 pg_m4_r1 消失",
                [p["page_id"] for p in m4_index["pages"]] == ["pg_m4_r2"])
        m3_index = next(m for m in index["manuscripts"] if m["ms_id"] == "M3")
        q2_entry = next(p for p in m3_index["pages"] if p["page_id"] == "pg_m3_q2")
        c.check("M3 公开索引中 q2 的现行定位已是 v2 第 3 页/修订名",
                q2_entry["ordinal"] == 3 and "修订命名" in q2_entry["label"])

        for pid, label in [("pg_m1_p3", "M1 撤回原页"),
                           ("pg_m1_p1", "M1 其他页"),
                           ("pg_m4_r1", "M4 撤回页")]:
            denied = False
            try:
                svc.public_page(pid)
            except PageNotPublic:
                denied = True
            c.check(f"公开页查询 {pid}（{label}）返回不可见", denied)
        ok_public_q2 = False
        try:
            pp = svc.public_page("pg_m3_q2")
            ok_public_q2 = pp["ordinal"] == 3 and pp["edition_version"] == "v2-reordered"
        except PageNotPublic:
            pass
        c.check("公开页查询 pg_m3_q2 可按新版次定位", ok_public_q2)

        pubs = svc.public_annotations()
        pub_ids = {a["annotation_id"] for a in pubs}
        c.check("公共批注流包含 M3 丙的批注（且引用已同步到新序）",
                res_bing["annotation"]["annotation_id"] in pub_ids
                and next(a for a in pubs if a["annotation_id"]
                         == res_bing["annotation"]["annotation_id"])["page"]["ordinal"] == 3)
        c.check("公共批注流不含甲挂在撤回 M1 原页上的批注",
                res_jia["annotation"]["annotation_id"] not in pub_ids)
        c.check("公共批注流不含 M4 撤回页上的批注",
                res_geng["annotation"]["annotation_id"] not in pub_ids)
        leak = json.dumps(pubs, ensure_ascii=False)
        c.check("公共批注 DTO 不泄露 M1/M4 撤回页 ID 或借阅号/凭证",
                "pg_m1" not in leak and "pg_m4_r1" not in leak
                and "B-JIA" not in leak and "B-YI" not in leak
                and "rc_" not in leak)

        # ------------------------------------------------------------------
        c.section("9. 保全回查：原借阅快照、原判定、原页证据链")
        bj = svc.get_borrow("B-JIA-0001")
        rc_jia_view = bj["receipts"][0]
        cur_ref = rc_jia_view["current_reference"]
        c.check("甲的原借阅回查保留收页快照：v1 第3页/第三页 + 交接证据",
                rc_jia_view["snapshot"]["edition_version"] == "v1"
                and rc_jia_view["snapshot"]["ordinal"] == 3
                and rc_jia_view["snapshot"]["label"] == "第三页"
                and "HD-20260901" in rc_jia_view["snapshot"]["evidence"])
        c.check("同一稳定页在现行 v2 中映射为第1页（修订序）——原序与新序并存",
                cur_ref is not None and cur_ref["version"] == "v2-corrected"
                and cur_ref["ordinal"] == 1)
        c.check("甲的借阅记录中可查到 attached 原判定（含晚到标记）",
                bj["decision_counts"]["attached"] == 1
                and any(s["decision"]["reason_code"] == REASON_RECEIPT_VERIFIED
                        for s in bj["submissions"]))
        by = svc.get_borrow("B-YI-0002")
        c.check("乙的原借阅回查：零凭证、rejected 原判定仍在",
                by["receipts"] == []
                and by["decision_counts"]["rejected"] == 1
                and by["submissions"][0]["decision"]["reason_code"]
                == REASON_NO_RECEIPT)

        bundle = svc.preservation_page("pg_m1_p3")
        c.check("保全页档案聚合到甲的 receipt 与甲的 attached 批注/判定",
                len(bundle["receipts"]) == 1
                and bundle["receipts"][0]["borrow_id"] == "B-JIA-0001"
                and len(bundle["annotations"]) == 1
                and bundle["annotations"][0]["state"] == OUTCOME_ATTACHED
                and bundle["annotations"][0]["decision"]["outcome"]
                == OUTCOME_ATTACHED)
        c.check("保全视角可见该页当前不对公众公开（原因留痕）",
                bundle["visibility"]["public"] is False
                and "manuscript_withdrawn" in bundle["visibility"]["reasons"])

        integrity = svc.verify_integrity()
        c.check("重启前完整性校验无冲突", integrity["ok"],
                "; ".join(integrity["violations"]))

        report = {
            "ok": c.ok,
            "checks_total": len(c.items),
            "checks_failed": len(c.failures),
            "failures": c.failures,
            "db_path": str(db_path),
            "raw_sha_page3": res_jia["raw_sha256"],
            "jia": {
                "borrow_id": "B-JIA-0001",
                "submission_id": res_jia["submission_id"],
                "annotation_id": res_jia["annotation"]["annotation_id"],
                "decision": dj,
            },
            "yi": {
                "borrow_id": "B-YI-0002",
                "submission_id": res_yi["submission_id"],
                "annotation_id": res_yi["annotation"]["annotation_id"],
                "decision": dy,
            },
            "public_annotation_count": len(pubs),
            "integrity": integrity,
        }
    finally:
        svc.close()

    # ------------------------------------------------------------------
    c.section("10. 模拟重启：重新打开同一 SQLite 文件，原页与原判定可查")
    svc2 = LibraryService(db_path)
    try:
        dj2 = svc2.list_decisions(borrow_id="B-JIA-0001")
        dy2 = svc2.list_decisions(borrow_id="B-YI-0002")
        c.check("重启后甲的 attached 判定仍在且锚定 pg_m1_p3",
                len(dj2) == 1 and dj2[0]["outcome"] == OUTCOME_ATTACHED
                and dj2[0]["resolved_page_id"] == "pg_m1_p3",
                json.dumps(dj2, ensure_ascii=False))
        c.check("重启后乙的 rejected/no_receipt 判定仍在",
                len(dy2) == 1 and dy2[0]["outcome"] == OUTCOME_REJECTED
                and dy2[0]["reason_code"] == REASON_NO_RECEIPT)
        bj2 = svc2.get_borrow("B-JIA-0001")
        c.check("重启后甲的收页快照与 v2 新映射仍可回查",
                bj2["receipts"][0]["snapshot"]["ordinal"] == 3
                and bj2["receipts"][0]["current_reference"]["ordinal"] == 1)
        c.check("重启后公开边界依然成立（M1 不可见、M3 引用为新序）",
                "M1" not in {m["ms_id"] for m in svc2.public_index()["manuscripts"]}
                and any(a["page"]["page_id"] == "pg_m3_q2"
                        and a["page"]["ordinal"] == 3
                        for a in svc2.public_annotations()))
        raw_a = svc2.get_submission_raw(report["jia"]["submission_id"])
        raw_b = svc2.get_submission_raw(report["yi"]["submission_id"])
        c.check("重启后两份字节一致的原始批注包均可逐字节取回且相同",
                raw_a == raw_b == _load_example("ann_page3.json"))
        integrity2 = svc2.verify_integrity()
        c.check("重启后完整性校验仍通过", integrity2["ok"],
                "; ".join(integrity2["violations"]))
        report["restart_integrity"] = integrity2
    finally:
        svc2.close()

    report["ok"] = c.ok
    report["checks_total"] = len(c.items)
    report["checks_failed"] = len(c.failures)
    report["failures"] = c.failures
    if verbose:
        print("\n" + "=" * 64)
        if c.ok:
            print(f"演示全部通过：{len(c.items)} 项检查，数据库 {db_path}")
            print("结论：甲凭实际收页凭证挂接保全原页；乙仅有借阅号被拒；")
            print("      晚到批注、页序修订回查、公开版引用同步、公开边界均成立。")
        else:
            print(f"演示存在 {len(c.failures)} 项失败：{c.failures}")
        print("=" * 64)
    return report
