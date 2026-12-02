"""阅点领域服务：借阅凭证、离线批注入库判定、版次引用同步与公开边界。

设计要点（对应任务中的硬约束）：

1. ``receipts`` 是“事先实际接收某页”的唯一证据；借阅号本身不是证据。
2. 批注挂接只在**本借阅号名下的 receipt** 中按小图代号匹配稳定页；
   内容相同、页序较新、他人借阅均不构成证据。
3. 每次离线提交都原样留存字节并追加一条不可变 ``decision``。
4. 原借阅回查使用 receipt 内冻结的版次/原序/原名快照；公开引用
   ``public_refs`` 随现行公开版次发布事务性重映射。
5. 撤回/掉版只影响公开投影：公共 API 实时过滤，任何公共批注都不能
   沿引用回到撤回页；保全通道仍可凭 receipt 长久核对原页与原判定。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Database
from .errors import (
    AnnotationNotFound,
    BorrowNotFound,
    Conflict,
    InvalidPayload,
    ManuscriptNotFound,
    ManuscriptWithdrawn,
    NotFound,
    PageNotPublic,
    PageNotFound,
)
from .images import CODE_PREFIX, ImageStore
from .shapes import validate_shape

RULE_VERSION = "rp-evidence-rules/1.0"

OUTCOME_ATTACHED = "attached"
OUTCOME_REJECTED = "rejected"
OUTCOME_QUARANTINED = "quarantined"

REASON_PAYLOAD_INVALID = "payload_invalid"
REASON_BORROW_NOT_FOUND = "borrow_not_found"
REASON_NO_RECEIPT = "no_receipt_for_page"
REASON_POSITION_MISMATCH = "receipt_position_mismatch"
REASON_AMBIGUOUS = "receipt_match_ambiguous"
REASON_RECEIPT_VERIFIED = "receipt_verified"

REASON_TEXT = {
    REASON_PAYLOAD_INVALID: "离线批注包无法解析或形状数据非法",
    REASON_BORROW_NOT_FOUND: "借阅编号不存在",
    REASON_NO_RECEIPT: "该借阅号名下没有实际接收此页的交接凭证",
    REASON_POSITION_MISMATCH: "同代号页存在接收记录，但页位/名称快照与批注引用不一致",
    REASON_AMBIGUOUS: "同一借阅名下存在多个同代号接收页且位置线索无法唯一确定",
    REASON_RECEIPT_VERIFIED: "凭借阅名下的实际收页凭证挂接到保全原页",
}

BORROW_ISSUED = "issued"
BORROW_ACTIVE = "active"
BORROW_TRANSFERRED = "transferred"
BORROW_CLOSED = "closed"

MS_PUBLIC = "public"
MS_WITHDRAWN = "withdrawn"

REF_ACTIVE = "active"
REF_SUSPENDED = "suspended"


def now_iso(at: str | datetime | None = None) -> str:
    """统一 UTC ``YYYY-MM-DDTHH:MM:SSZ`` 格式（字符串可按时间排序）。"""
    if at is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(at, datetime):
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(at)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _loads_json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


class LibraryService:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        db: Database | None = None,
        image_dir: str | Path | None = None,
    ):
        if db is not None:
            self.db = db
        else:
            self.db = Database(db_path or Path("data/rp.db"))
        if image_dir is not None:
            img_root = Path(image_dir)
        elif str(self.db.path) == ":memory:":
            img_root = Path("images")
        else:
            img_root = self.db.path.parent / "images"
        self.images = ImageStore(img_root)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------
    # 基础查询 / 审计
    # ------------------------------------------------------------------
    def _q1(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self.db.lock:
            return self.db.conn.execute(sql, params).fetchone()

    def _qa(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.db.lock:
            return self.db.conn.execute(sql, params).fetchall()

    @staticmethod
    def _audit_conn(
        conn: sqlite3.Connection,
        kind: str,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        detail: dict | None = None,
        at: str | None = None,
        actor: str = "manager",
    ) -> None:
        conn.execute(
            "INSERT INTO audit_events(at, actor, kind, entity_type, entity_id, detail_json) "
            "VALUES (?,?,?,?,?,?)",
            (
                now_iso(at),
                actor,
                kind,
                entity_type,
                entity_id,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
            ),
        )

    def list_audit(self, limit: int = 100, kind: str | None = None) -> list[dict]:
        if kind:
            rows = self._qa(
                "SELECT * FROM audit_events WHERE kind=? ORDER BY event_id DESC LIMIT ?",
                (kind, limit),
            )
        else:
            rows = self._qa(
                "SELECT * FROM audit_events ORDER BY event_id DESC LIMIT ?", (limit,)
            )
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = _loads_json(d.pop("detail_json", "{}"), {})
            out.append(d)
        return out

    def stats(self) -> dict:
        def count(table: str) -> int:
            return self._q1(f"SELECT COUNT(*) AS n FROM {table}")["n"]

        return {
            "manuscripts": count("manuscripts"),
            "pages": count("pages"),
            "editions": count("editions"),
            "borrows": count("borrows"),
            "receipts": count("receipts"),
            "submissions": count("inbound_submissions"),
            "annotations": count("annotations"),
            "decisions": count("decisions"),
            "public_refs_active": self._q1(
                "SELECT COUNT(*) AS n FROM public_refs WHERE state='active'"
            )["n"],
        }

    # ------------------------------------------------------------------
    # 手稿 / 小图页
    # ------------------------------------------------------------------
    def create_manuscript(
        self,
        ms_id: str,
        title: str,
        *,
        at: str | datetime | None = None,
        actor: str = "manager",
    ) -> dict:
        if self._q1("SELECT 1 FROM manuscripts WHERE ms_id=?", (ms_id,)):
            raise Conflict(f"手稿 {ms_id} 已存在")
        created = now_iso(at)
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO manuscripts(ms_id,title,status,created_at) VALUES(?,?,?,?)",
                (ms_id, title, MS_PUBLIC, created),
            )
            self._audit_conn(
                conn,
                "manuscript.created",
                entity_type="manuscript",
                entity_id=ms_id,
                detail={"title": title},
                at=created,
                actor=actor,
            )
        return self.get_manuscript(ms_id)

    def get_manuscript(self, ms_id: str) -> dict:
        row = self._q1("SELECT * FROM manuscripts WHERE ms_id=?", (ms_id,))
        if row is None:
            raise ManuscriptNotFound(f"手稿 {ms_id} 不存在")
        return dict(row)

    def add_page(
        self,
        ms_id: str,
        page_id: str,
        *,
        seed: bytes | str | None = None,
        size: int = 16,
        at: str | datetime | None = None,
        actor: str = "scanner",
    ) -> dict:
        """登记一个扫描页实例并生成本地小图代号。

        ``seed`` 相同则小图字节/代号相同——用于表达“不同手稿存在扫描内容
        完全相同的页”；默认 seed 绑定 (ms_id, page_id)，保证页间不同。
        """
        self.get_manuscript(ms_id)
        if self._q1("SELECT 1 FROM pages WHERE page_id=?", (page_id,)):
            raise Conflict(f"页 {page_id} 已存在")
        if seed is None:
            seed = f"{ms_id}:{page_id}"
        code, png, path = self.images.put(seed, size=size)
        created = now_iso(at)
        sha = hashlib.sha256(png).hexdigest()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO pages(page_id,ms_id,image_code,image_file,width,height,"
                "content_sha256,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (page_id, ms_id, code, path.name, size, size, sha, created),
            )
            self._audit_conn(
                conn,
                "page.scanned",
                entity_type="page",
                entity_id=page_id,
                detail={"ms_id": ms_id, "image_code": code, "content_sha256": sha},
                at=created,
                actor=actor,
            )
        return self.get_page(page_id)

    def get_page(self, page_id: str) -> dict:
        row = self._q1("SELECT * FROM pages WHERE page_id=?", (page_id,))
        if row is None:
            raise PageNotFound(f"页 {page_id} 不存在")
        return dict(row)

    def get_image_bytes(self, image_code: str) -> bytes | None:
        path = self.images.path_for_code(image_code)
        return path.read_bytes() if path else None

    # ------------------------------------------------------------------
    # 版次（页序/命名修订、公开版发新）
    # ------------------------------------------------------------------
    def release_edition(
        self,
        ms_id: str,
        version: str,
        pages: list[dict[str, Any]],
        *,
        note: str | None = None,
        released_at: str | datetime | None = None,
        actor: str = "manager",
    ) -> dict:
        """发布（或登记）一个版次并同步所有公共批注引用。

        ``pages`` 为 ``[{"page_id": ..., "ordinal": 1?, "label": "...?"}]``，
        顺序即新页序；旧版次与旧映射保留。
        """
        ms = self.get_manuscript(ms_id)
        at = now_iso(released_at)
        if self._q1(
            "SELECT 1 FROM editions WHERE ms_id=? AND version=?", (ms_id, version)
        ):
            raise Conflict(f"手稿 {ms_id} 的版次 {version} 已存在")

        mapped: list[tuple[int, str, str]] = []
        ordinals: list[int] = []
        page_ids: list[str] = []
        for idx, item in enumerate(pages, start=1):
            pid = item.get("page_id")
            if not pid:
                raise InvalidPayload("edition.pages[].page_id 必填")
            pg = self._q1(
                "SELECT page_id FROM pages WHERE page_id=? AND ms_id=?", (pid, ms_id)
            )
            if pg is None:
                raise PageNotFound(f"页 {pid} 不属于手稿 {ms_id}")
            ordinal = int(item.get("ordinal") or idx)
            label = str(item.get("label") or f"第{ordinal}页")
            mapped.append((ordinal, pid, label))
            ordinals.append(ordinal)
            page_ids.append(pid)
        if len(set(ordinals)) != len(ordinals):
            raise InvalidPayload("版次内 ordinal 必须唯一")
        if len(set(page_ids)) != len(page_ids):
            raise InvalidPayload("同一版次内 page_id 不得重复")

        edition_id = new_id("ed")
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE editions SET status='superseded' "
                "WHERE ms_id=? AND status='current'",
                (ms_id,),
            )
            conn.execute(
                "INSERT INTO editions(edition_id,ms_id,version,status,note,released_at) "
                "VALUES(?,?,?,'current',?,?)",
                (edition_id, ms_id, version, note, at),
            )
            for ordinal, pid, label in mapped:
                conn.execute(
                    "INSERT INTO edition_pages(edition_id,ordinal,page_id,label) "
                    "VALUES(?,?,?,?)",
                    (edition_id, ordinal, pid, label),
                )
            sync = self._sync_public_refs_conn(conn, edition_id, ms_id, at)
            self._audit_conn(
                conn,
                "edition.released",
                entity_type="edition",
                entity_id=edition_id,
                detail={
                    "ms_id": ms_id,
                    "version": version,
                    "mapping": [
                        {"ordinal": o, "page_id": p, "label": l}
                        for o, p, l in mapped
                    ],
                    "reference_sync": sync,
                },
                at=at,
                actor=actor,
            )
        return {
            "edition_id": edition_id,
            "ms_id": ms_id,
            "ms_title": ms["title"],
            "version": version,
            "released_at": at,
            "note": note,
            "pages": [
                {"ordinal": o, "page_id": p, "label": l} for o, p, l in mapped
            ],
            "reference_sync": sync,
        }

    def _sync_public_refs_conn(
        self, conn: sqlite3.Connection, edition_id: str, ms_id: str, at: str
    ) -> dict:
        """把该手稿全部公共引用重映射到新版次；页不在新版则挂起。"""
        refs = conn.execute(
            """
            SELECT pr.annotation_id, pr.page_id, pr.ordinal AS old_ordinal,
                   pr.label AS old_label, pr.state AS old_state
            FROM public_refs pr
            JOIN annotations a ON a.annotation_id = pr.annotation_id
            WHERE a.ms_id = ?
            ORDER BY pr.annotation_id
            """,
            (ms_id,),
        ).fetchall()
        updated, suspended = [], []
        for r in refs:
            mp = conn.execute(
                "SELECT ordinal, label FROM edition_pages "
                "WHERE edition_id=? AND page_id=?",
                (edition_id, r["page_id"]),
            ).fetchone()
            if mp is not None:
                conn.execute(
                    "UPDATE public_refs SET edition_id=?, ordinal=?, label=?, "
                    "state='active', suspend_reason=NULL, synced_at=? "
                    "WHERE annotation_id=?",
                    (edition_id, mp["ordinal"], mp["label"], at, r["annotation_id"]),
                )
                updated.append(
                    {
                        "annotation_id": r["annotation_id"],
                        "page_id": r["page_id"],
                        "from": {"ordinal": r["old_ordinal"], "label": r["old_label"]},
                        "to": {"ordinal": mp["ordinal"], "label": mp["label"]},
                    }
                )
            else:
                conn.execute(
                    "UPDATE public_refs SET state='suspended', "
                    "suspend_reason='page_absent_from_new_edition', synced_at=? "
                    "WHERE annotation_id=?",
                    (at, r["annotation_id"]),
                )
                suspended.append(
                    {
                        "annotation_id": r["annotation_id"],
                        "page_id": r["page_id"],
                        "reason": "page_absent_from_new_edition",
                    }
                )
        return {"updated": len(updated), "suspended": len(suspended),
                "changes": updated, "suspended_refs": suspended}

    def current_edition(self, ms_id: str) -> dict | None:
        row = self._q1(
            "SELECT * FROM editions WHERE ms_id=? AND status='current'", (ms_id,)
        )
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # 借阅号与实际收页凭证
    # ------------------------------------------------------------------
    def create_borrow(
        self,
        ms_id: str,
        borrower: str,
        borrow_id: str | None = None,
        *,
        at: str | datetime | None = None,
        actor: str = "desk",
    ) -> dict:
        ms = self.get_manuscript(ms_id)
        if ms["status"] == MS_WITHDRAWN:
            raise ManuscriptWithdrawn(
                f"手稿 {ms_id} 已撤回（{ms.get('withdraw_reason') or '无原因'}）；"
                "管理人承诺撤回后不再允许新借阅原稿",
                details={"ms_id": ms_id, "withdrawn_at": ms["withdrawn_at"]},
            )
        if not borrow_id:
            borrow_id = f"B-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        if self._q1("SELECT 1 FROM borrows WHERE borrow_id=?", (borrow_id,)):
            raise Conflict(f"借阅号 {borrow_id} 已存在")
        created = now_iso(at)
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO borrows(borrow_id,ms_id,borrower,status,created_at) "
                "VALUES(?,?,?,?,?)",
                (borrow_id, ms_id, borrower, BORROW_ISSUED, created),
            )
            self._audit_conn(
                conn,
                "borrow.created",
                entity_type="borrow",
                entity_id=borrow_id,
                detail={"ms_id": ms_id, "borrower": borrower},
                at=created,
                actor=actor,
            )
        return self.get_borrow(borrow_id)

    def record_receipt(
        self,
        borrow_id: str,
        page_id: str,
        *,
        edition_id: str | None = None,
        ordinal: int | None = None,
        label: str | None = None,
        received_at: str | datetime | None = None,
        evidence: str | None = None,
        actor: str = "desk",
    ) -> dict:
        """登记一次“实际接收某页”的交接凭证（证据）。"""
        b = self._q1("SELECT * FROM borrows WHERE borrow_id=?", (borrow_id,))
        if b is None:
            raise BorrowNotFound(f"借阅号 {borrow_id} 不存在")
        p = self._q1("SELECT * FROM pages WHERE page_id=?", (page_id,))
        if p is None:
            raise PageNotFound(f"页 {page_id} 不存在")
        if p["ms_id"] != b["ms_id"]:
            raise Conflict(
                f"页 {page_id} 属于手稿 {p['ms_id']}，"
                f"与借阅 {borrow_id} 的手稿 {b['ms_id']} 不一致"
            )

        if edition_id is None:
            ed = self._q1(
                "SELECT * FROM editions WHERE ms_id=? AND status='current'",
                (b["ms_id"],),
            )
            if ed is None:
                raise Conflict(f"手稿 {b['ms_id']} 还没有版次，无法记录收页快照")
            edition_id = ed["edition_id"]
        else:
            ed = self._q1("SELECT * FROM editions WHERE edition_id=?", (edition_id,))
            if ed is None:
                raise NotFound(f"版次 {edition_id} 不存在")
            if ed["ms_id"] != b["ms_id"]:
                raise Conflict("版次与借阅手稿不一致")

        ep = self._q1(
            "SELECT * FROM edition_pages WHERE edition_id=? AND page_id=?",
            (edition_id, page_id),
        )
        if ep is None:
            raise Conflict(f"页 {page_id} 不在版次 {edition_id} 的页序映射中")

        final_ordinal = int(ordinal) if ordinal is not None else ep["ordinal"]
        final_label = label if label is not None else ep["label"]
        received = now_iso(received_at)
        receipt_id = new_id("rc")
        proof = evidence or f"阅点实际交接凭证 {receipt_id}（交接时间 {received}）"

        try:
            with self.db.tx() as conn:
                conn.execute(
                    "INSERT INTO receipts(receipt_id,borrow_id,ms_id,page_id,image_code,"
                    "edition_id,ordinal_at_receipt,label_at_receipt,received_at,evidence) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        receipt_id,
                        borrow_id,
                        b["ms_id"],
                        page_id,
                        p["image_code"],
                        edition_id,
                        final_ordinal,
                        final_label,
                        received,
                        proof,
                    ),
                )
                conn.execute(
                    "UPDATE borrows SET status='active' WHERE borrow_id=? AND status='issued'",
                    (borrow_id,),
                )
                self._audit_conn(
                    conn,
                    "receipt.recorded",
                    entity_type="receipt",
                    entity_id=receipt_id,
                    detail={
                        "borrow_id": borrow_id,
                        "page_id": page_id,
                        "image_code": p["image_code"],
                        "edition_id": edition_id,
                        "ordinal_at_receipt": final_ordinal,
                        "label_at_receipt": final_label,
                        "evidence": proof,
                    },
                    at=received,
                    actor=actor,
                )
        except sqlite3.IntegrityError as exc:
            raise Conflict(f"借阅 {borrow_id} 已记录过页 {page_id} 的接收凭证") from exc
        return self._get_receipt(receipt_id)

    def _get_receipt(self, receipt_id: str) -> dict:
        row = self._q1("SELECT * FROM receipts WHERE receipt_id=?", (receipt_id,))
        if row is None:
            raise NotFound(f"凭证 {receipt_id} 不存在")
        return dict(row)

    def transfer_to_preservation(
        self,
        borrow_id: str,
        note: str | None = None,
        *,
        at: str | datetime | None = None,
        actor: str = "manager",
    ) -> dict:
        """有效借阅转入保全研修；其 receipt 作为长久核对依据保留。"""
        b = self._q1("SELECT * FROM borrows WHERE borrow_id=?", (borrow_id,))
        if b is None:
            raise BorrowNotFound(f"借阅号 {borrow_id} 不存在")
        atnorm = now_iso(at)
        receipt_count = self._q1(
            "SELECT COUNT(*) AS n FROM receipts WHERE borrow_id=?", (borrow_id,)
        )["n"]
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE borrows SET status='transferred', transferred_at=?, "
                "transfer_note=? WHERE borrow_id=?",
                (atnorm, note, borrow_id),
            )
            self._audit_conn(
                conn,
                "borrow.transferred_to_preservation",
                entity_type="borrow",
                entity_id=borrow_id,
                detail={"note": note, "receipt_count": receipt_count},
                at=atnorm,
                actor=actor,
            )
        return self.get_borrow(borrow_id)

    # ------------------------------------------------------------------
    # 撤回
    # ------------------------------------------------------------------
    def withdraw_manuscript(
        self,
        ms_id: str,
        reason: str = "",
        *,
        at: str | datetime | None = None,
        actor: str = "manager",
    ) -> dict:
        ms = self.get_manuscript(ms_id)
        atnorm = now_iso(at)
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE manuscripts SET status='withdrawn', withdrawn_at=?, "
                "withdraw_reason=? WHERE ms_id=?",
                (atnorm, reason, ms_id),
            )
            cur = conn.execute(
                """
                UPDATE public_refs SET state='suspended',
                       suspend_reason='manuscript_withdrawn', synced_at=?
                WHERE state='active'
                  AND annotation_id IN (
                      SELECT annotation_id FROM annotations WHERE ms_id=?
                  )
                """,
                (atnorm, ms_id),
            )
            suspended = cur.rowcount
            self._audit_conn(
                conn,
                "manuscript.withdrawn",
                entity_type="manuscript",
                entity_id=ms_id,
                detail={"reason": reason, "suspended_public_refs": suspended,
                        "previous_status": ms["status"]},
                at=atnorm,
                actor=actor,
            )
        return {
            "ms_id": ms_id,
            "status": MS_WITHDRAWN,
            "withdrawn_at": atnorm,
            "reason": reason,
            "suspended_public_refs": suspended,
        }

    def withdraw_page(
        self,
        page_id: str,
        reason: str = "",
        *,
        at: str | datetime | None = None,
        actor: str = "manager",
    ) -> dict:
        page = self.get_page(page_id)
        atnorm = now_iso(at)
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE pages SET withdrawn_at=?, withdraw_reason=? WHERE page_id=?",
                (atnorm, reason, page_id),
            )
            cur = conn.execute(
                "UPDATE public_refs SET state='suspended', "
                "suspend_reason='page_withdrawn', synced_at=? "
                "WHERE page_id=? AND state='active'",
                (atnorm, page_id),
            )
            suspended = cur.rowcount
            self._audit_conn(
                conn,
                "page.withdrawn",
                entity_type="page",
                entity_id=page_id,
                detail={"ms_id": page["ms_id"], "reason": reason,
                        "suspended_public_refs": suspended},
                at=atnorm,
                actor=actor,
            )
        return {"page_id": page_id, "withdrawn_at": atnorm, "reason": reason,
                "suspended_public_refs": suspended}

    # ------------------------------------------------------------------
    # 离线批注入库与证据判定（核心）
    # ------------------------------------------------------------------
    def ingest_annotation(
        self,
        borrow_id: str,
        raw: bytes | str,
        *,
        arrived_at: str | datetime | None = None,
        channel: str = "offline-return",
        publish: bool = False,
        actor: str = "researcher",
    ) -> dict:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            raise InvalidPayload("批注原始包必须是 bytes/str")
        raw = bytes(raw)
        raw_sha = hashlib.sha256(raw).hexdigest()
        submission_id = new_id("sub")
        arrived = now_iso(arrived_at)

        payload: dict | None = None
        parse_error: str | None = None
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("批注包根节点必须是 JSON 对象")
            payload = parsed
        except Exception as exc:  # 留存字节并给出原判定
            parse_error = f"{type(exc).__name__}: {exc}"

        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO inbound_submissions(submission_id,borrow_id,raw_bytes,"
                "raw_sha256,arrived_at,channel,parse_ok,parse_error) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    submission_id,
                    borrow_id,
                    sqlite3.Binary(raw),
                    raw_sha,
                    arrived,
                    channel,
                    0 if parse_error else 1,
                    parse_error,
                ),
            )

            if parse_error is not None:
                ann_id = new_id("ann")
                conn.execute(
                    "INSERT INTO annotations(annotation_id,submission_id,"
                    "client_annotation_id,borrow_id,ms_id,claimed_image_code,"
                    "claimed_ordinal,claimed_label,claimed_edition_version,"
                    "shape_json,text,author_label,offline_created_at,payload_sha256,"
                    "state,attached_page_id,receipt_id,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ann_id, submission_id, None, borrow_id, None, None, None, None,
                     None, "{}", None, None, None, raw_sha, OUTCOME_REJECTED,
                     None, None, arrived),
                )
                self._insert_decision_conn(
                    conn, submission_id, ann_id, borrow_id, OUTCOME_REJECTED,
                    REASON_PAYLOAD_INVALID, {"error": parse_error}, None, None,
                    0, arrived,
                )
                self._audit_conn(
                    conn, "annotation.rejected",
                    entity_type="submission", entity_id=submission_id,
                    detail={"borrow_id": borrow_id, "reason": REASON_PAYLOAD_INVALID,
                            "error": parse_error},
                    at=arrived, actor=actor,
                )
            else:
                assert payload is not None
                self._ingest_parsed_conn(
                    conn, submission_id, borrow_id, payload, raw_sha, arrived, actor
                )

        decision = self.get_decision_by_submission(submission_id)
        annotation = self.get_annotation_by_submission(submission_id)
        public_ref = None
        if publish and annotation and annotation["state"] == OUTCOME_ATTACHED:
            public_ref = self.publish_annotation(annotation["annotation_id"])
        return {
            "submission_id": submission_id,
            "raw_sha256": raw_sha,
            "arrived_at": arrived,
            "channel": channel,
            "decision": decision,
            "annotation": annotation,
            "public_ref": public_ref,
        }

    def _ingest_parsed_conn(
        self,
        conn: sqlite3.Connection,
        submission_id: str,
        borrow_id: str,
        payload: dict,
        raw_sha: str,
        arrived: str,
        actor: str,
    ) -> None:
        ann_id = new_id("ann")
        claim = payload.get("page") if isinstance(payload.get("page"), dict) else {}
        code = claim.get("image_code")
        label = claim.get("label") if isinstance(claim.get("label"), str) else None
        edition_hint = claim.get("edition_version") or payload.get("edition_version")
        edition_hint = str(edition_hint) if edition_hint is not None else None

        ordinal = None
        shape = None
        shape_error = None
        try:
            ordinal = self._as_ordinal(claim.get("ordinal"))
            if not isinstance(code, str) or not code.startswith(CODE_PREFIX):
                raise InvalidPayload(
                    f"page.image_code 缺失或不是 {CODE_PREFIX} 代号"
                )
            shape = validate_shape(payload.get("shape"))
        except (InvalidPayload, ValueError, TypeError) as exc:
            shape_error = getattr(exc, "message", str(exc))

        brow = conn.execute(
            "SELECT * FROM borrows WHERE borrow_id=?", (borrow_id,)
        ).fetchone()

        # ---- 包本身非法：固定判 rejected/payload_invalid ----
        if shape_error is not None:
            conn.execute(
                "INSERT INTO annotations(annotation_id,submission_id,"
                "client_annotation_id,borrow_id,ms_id,claimed_image_code,"
                "claimed_ordinal,claimed_label,claimed_edition_version,shape_json,"
                "text,author_label,offline_created_at,payload_sha256,state,"
                "attached_page_id,receipt_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ann_id, submission_id, payload.get("annotation_id"), borrow_id,
                 payload.get("manuscript_id"), code if isinstance(code, str) else None,
                 ordinal, label, edition_hint, "{}", payload.get("text"),
                 payload.get("author_label"), payload.get("created_at"), raw_sha,
                 OUTCOME_REJECTED, None, None, arrived),
            )
            self._insert_decision_conn(
                conn, submission_id, ann_id, borrow_id, OUTCOME_REJECTED,
                REASON_PAYLOAD_INVALID, {"error": shape_error}, None, None, 0, arrived,
            )
            self._audit_conn(
                conn, "annotation.rejected", entity_type="submission",
                entity_id=submission_id,
                detail={"borrow_id": borrow_id, "reason": REASON_PAYLOAD_INVALID,
                        "error": shape_error}, at=arrived, actor=actor,
            )
            return

        assert code is not None and shape is not None
        shape_json = json.dumps(shape, ensure_ascii=False, sort_keys=True)

        # ---- 借阅号不存在 ----
        if brow is None:
            ms_id = payload.get("manuscript_id") if isinstance(
                payload.get("manuscript_id"), str
            ) else None
            conn.execute(
                "INSERT INTO annotations(annotation_id,submission_id,"
                "client_annotation_id,borrow_id,ms_id,claimed_image_code,"
                "claimed_ordinal,claimed_label,claimed_edition_version,"
                "shape_json,text,author_label,offline_created_at,payload_sha256,"
                "state,attached_page_id,receipt_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ann_id, submission_id, payload.get("annotation_id"), borrow_id, ms_id,
                 code, ordinal, label, edition_hint, shape_json, payload.get("text"),
                 payload.get("author_label"), payload.get("created_at"), raw_sha,
                 OUTCOME_REJECTED, None, None, arrived),
            )
            self._insert_decision_conn(
                conn, submission_id, ann_id, borrow_id, OUTCOME_REJECTED,
                REASON_BORROW_NOT_FOUND,
                {"claimed_image_code": code}, None, None, 0, arrived,
            )
            self._audit_conn(
                conn, "annotation.rejected", entity_type="submission",
                entity_id=submission_id,
                detail={"borrow_id": borrow_id, "reason": REASON_BORROW_NOT_FOUND},
                at=arrived, actor=actor,
            )
            return

        ms_id = brow["ms_id"]
        match = self._match_receipt_conn(
            conn, borrow_id, code, ordinal, label, edition_hint
        )
        outcome = match["outcome"]
        reason = match["reason"]
        detail = match["detail"]
        receipt = match["receipt"]

        late = 0
        if outcome == OUTCOME_ATTACHED:
            mrow = conn.execute(
                "SELECT withdrawn_at FROM manuscripts WHERE ms_id=?", (ms_id,)
            ).fetchone()
            offline_at = payload.get("created_at")
            if (
                mrow is not None
                and mrow["withdrawn_at"]
                and isinstance(offline_at, str)
                and now_iso(offline_at) < mrow["withdrawn_at"]
                and arrived >= mrow["withdrawn_at"]
            ):
                late = 1
            detail["late_arrival_after_withdrawal"] = bool(late)
            detail["withdrawn_at"] = mrow["withdrawn_at"] if mrow else None

        conn.execute(
            "INSERT INTO annotations(annotation_id,submission_id,"
            "client_annotation_id,borrow_id,ms_id,claimed_image_code,"
            "claimed_ordinal,claimed_label,claimed_edition_version,shape_json,"
            "text,author_label,offline_created_at,payload_sha256,state,"
            "attached_page_id,receipt_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ann_id, submission_id, payload.get("annotation_id"), borrow_id, ms_id,
             code, ordinal, label, edition_hint, shape_json, payload.get("text"),
             payload.get("author_label"), payload.get("created_at"), raw_sha, outcome,
             receipt["page_id"] if receipt else None,
             receipt["receipt_id"] if receipt else None, arrived),
        )
        self._insert_decision_conn(
            conn, submission_id, ann_id, borrow_id, outcome, reason, detail,
            receipt["receipt_id"] if receipt else None,
            receipt["page_id"] if receipt else None, late, arrived,
        )
        self._audit_conn(
            conn, f"annotation.{outcome}", entity_type="submission",
            entity_id=submission_id,
            detail={"borrow_id": borrow_id, "reason": reason,
                    "annotation_id": ann_id,
                    "resolved_page_id": receipt["page_id"] if receipt else None,
                    "matched_receipt_id": receipt["receipt_id"] if receipt else None,
                    "late_after_withdrawal": bool(late)},
            at=arrived, actor=actor,
        )

    @staticmethod
    def _as_ordinal(value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise InvalidPayload("page.ordinal 必须是正整数")
        if isinstance(value, int):
            iv = value
        elif isinstance(value, float) and value.is_integer():
            iv = int(value)
        else:
            raise InvalidPayload("page.ordinal 必须是正整数")
        if iv < 1:
            raise InvalidPayload("page.ordinal 必须 >= 1")
        return iv

    def _match_receipt_conn(
        self,
        conn: sqlite3.Connection,
        borrow_id: str,
        code: str,
        ordinal: int | None,
        label: str | None,
        edition_hint: str | None,
    ) -> dict:
        """证据匹配：只在本借阅的 receipt 中找，绝不跨借阅/跨手稿推断。"""
        cands = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.*, e.version AS edition_version
                FROM receipts r JOIN editions e ON e.edition_id = r.edition_id
                WHERE r.borrow_id=? AND r.image_code=?
                ORDER BY r.received_at, r.receipt_id
                """,
                (borrow_id, code),
            ).fetchall()
        ]
        if not cands:
            received_codes = [
                r["image_code"]
                for r in conn.execute(
                    "SELECT DISTINCT image_code FROM receipts WHERE borrow_id=?",
                    (borrow_id,),
                ).fetchall()
            ]
            return {
                "outcome": OUTCOME_REJECTED,
                "reason": REASON_NO_RECEIPT,
                "detail": {
                    "claimed_image_code": code,
                    "borrow_received_image_codes": received_codes,
                    "rule": "内容代号相同不等于实际收页；必须存在本借阅名下的 receipt",
                },
                "receipt": None,
            }

        pool = cands
        if ordinal is not None:
            narrowed = [r for r in pool if r["ordinal_at_receipt"] == ordinal]
            if not narrowed:
                return {
                    "outcome": OUTCOME_QUARANTINED,
                    "reason": REASON_POSITION_MISMATCH,
                    "detail": {
                        "claimed_ordinal": ordinal,
                        "candidate_receipts": [self._receipt_brief(r) for r in cands],
                    },
                    "receipt": None,
                }
            pool = narrowed
        if label:
            narrowed = [r for r in pool if r["label_at_receipt"] == label]
            if narrowed:
                pool = narrowed
        if edition_hint:
            narrowed = [r for r in pool if r["edition_version"] == edition_hint]
            if narrowed:
                pool = narrowed

        if len(pool) == 1:
            r = pool[0]
            return {
                "outcome": OUTCOME_ATTACHED,
                "reason": REASON_RECEIPT_VERIFIED,
                "detail": {
                    "matched_receipt_id": r["receipt_id"],
                    "page_id": r["page_id"],
                    "ordinal_at_receipt": r["ordinal_at_receipt"],
                    "label_at_receipt": r["label_at_receipt"],
                    "edition_version": r["edition_version"],
                    "candidate_count": len(cands),
                },
                "receipt": r,
            }
        return {
            "outcome": OUTCOME_QUARANTINED,
            "reason": REASON_AMBIGUOUS,
            "detail": {
                "candidate_receipts": [self._receipt_brief(r) for r in pool],
            },
            "receipt": None,
        }

    @staticmethod
    def _receipt_brief(r: dict) -> dict:
        return {
            "receipt_id": r["receipt_id"],
            "page_id": r["page_id"],
            "image_code": r["image_code"],
            "ordinal_at_receipt": r["ordinal_at_receipt"],
            "label_at_receipt": r["label_at_receipt"],
            "edition_version": r.get("edition_version"),
            "received_at": r["received_at"],
        }

    @staticmethod
    def _insert_decision_conn(
        conn: sqlite3.Connection,
        submission_id: str,
        annotation_id: str | None,
        borrow_id: str,
        outcome: str,
        reason_code: str,
        detail: dict,
        matched_receipt_id: str | None,
        resolved_page_id: str | None,
        late: int,
        decided_at: str,
    ) -> None:
        conn.execute(
            "INSERT INTO decisions(decision_id,submission_id,annotation_id,borrow_id,"
            "rule_version,outcome,reason_code,reason_detail,matched_receipt_id,"
            "resolved_page_id,late_after_withdrawal,decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id("dec"),
                submission_id,
                annotation_id,
                borrow_id,
                RULE_VERSION,
                outcome,
                reason_code,
                json.dumps(detail, ensure_ascii=False, sort_keys=True),
                matched_receipt_id,
                resolved_page_id,
                late,
                decided_at,
            ),
        )

    # ------------------------------------------------------------------
    # 公共发布 / 可见性
    # ------------------------------------------------------------------
    def _visibility_for_conn(
        self, conn: sqlite3.Connection, page_id: str
    ) -> dict:
        row = conn.execute(
            """
            SELECT p.*, m.status AS ms_status, m.withdrawn_at AS ms_withdrawn_at,
                   m.title AS ms_title
            FROM pages p JOIN manuscripts m ON m.ms_id = p.ms_id
            WHERE p.page_id=?
            """,
            (page_id,),
        ).fetchone()
        if row is None:
            return {"public": False, "reasons": ["page_missing"],
                    "page": None, "current": None}
        reasons: list[str] = []
        if row["ms_status"] != MS_PUBLIC:
            reasons.append("manuscript_withdrawn")
        if row["withdrawn_at"]:
            reasons.append("page_withdrawn")
        cur = conn.execute(
            """
            SELECT ep.edition_id, ep.ordinal, ep.label, e.version,
                   e.status AS edition_status, e.released_at
            FROM edition_pages ep JOIN editions e ON e.edition_id = ep.edition_id
            WHERE ep.page_id=? AND e.status='current'
            """,
            (page_id,),
        ).fetchone()
        if cur is None:
            reasons.append("not_in_current_edition")
        return {
            "public": not reasons,
            "reasons": reasons,
            "page": dict(row),
            "current": dict(cur) if cur else None,
        }

    def page_visibility(self, page_id: str) -> dict:
        with self.db.tx() as conn:
            return self._visibility_for_conn(conn, page_id)

    def publish_annotation(
        self, annotation_id: str, *, at: str | datetime | None = None,
        actor: str = "curator",
    ) -> dict:
        """把已挂接批注发布到公共投影；目标页不公开则拒绝并审计。"""
        atnorm = now_iso(at)
        with self.db.tx() as conn:
            a = conn.execute(
                "SELECT * FROM annotations WHERE annotation_id=?", (annotation_id,)
            ).fetchone()
            if a is None:
                raise AnnotationNotFound(f"批注 {annotation_id} 不存在")
            if a["state"] != OUTCOME_ATTACHED:
                raise Conflict("只有已凭证据挂接的批注才能发布")
            vis = self._visibility_for_conn(conn, a["attached_page_id"])
            if not vis["public"]:
                self._audit_conn(
                    conn, "annotation.publish_denied",
                    entity_type="annotation", entity_id=annotation_id,
                    detail={"page_id": a["attached_page_id"], "reasons": vis["reasons"]},
                    at=atnorm, actor=actor,
                )
                raise PageNotPublic(
                    f"批注所挂原页 {a['attached_page_id']} 当前不公开，不能发布公共引用",
                    details={"reasons": vis["reasons"]},
                )
            cur = vis["current"]
            conn.execute(
                """
                INSERT INTO public_refs(annotation_id,edition_id,page_id,ordinal,label,
                                        state,suspend_reason,synced_at)
                VALUES(?,?,?,?,?,'active',NULL,?)
                ON CONFLICT(annotation_id) DO UPDATE SET
                    edition_id=excluded.edition_id, page_id=excluded.page_id,
                    ordinal=excluded.ordinal, label=excluded.label,
                    state='active', suspend_reason=NULL,
                    synced_at=excluded.synced_at
                """,
                (annotation_id, cur["edition_id"], a["attached_page_id"],
                 cur["ordinal"], cur["label"], atnorm),
            )
            self._audit_conn(
                conn, "annotation.published",
                entity_type="annotation", entity_id=annotation_id,
                detail={"edition_id": cur["edition_id"], "ordinal": cur["ordinal"],
                        "label": cur["label"]},
                at=atnorm, actor=actor,
            )
            return {
                "annotation_id": annotation_id,
                "edition_id": cur["edition_id"],
                "page_id": a["attached_page_id"],
                "ordinal": cur["ordinal"],
                "label": cur["label"],
                "state": REF_ACTIVE,
                "synced_at": atnorm,
            }

    # ------------------------------------------------------------------
    # 公开读模型（访客边界）
    # ------------------------------------------------------------------
    def public_index(self) -> dict:
        ms_rows = self._qa(
            """
            SELECT m.ms_id, m.title, m.created_at, e.edition_id, e.version AS edition_version,
                   e.released_at
            FROM manuscripts m
            JOIN editions e ON e.ms_id = m.ms_id AND e.status='current'
            WHERE m.status='public'
            ORDER BY m.created_at, m.ms_id
            """
        )
        manuscripts = []
        for m in ms_rows:
            pages = self._qa(
                """
                SELECT ep.ordinal, ep.label, p.page_id, p.image_code, p.width, p.height
                FROM edition_pages ep
                JOIN pages p ON p.page_id = ep.page_id
                WHERE ep.edition_id=? AND p.withdrawn_at IS NULL
                ORDER BY ep.ordinal
                """,
                (m["edition_id"],),
            )
            manuscripts.append(
                {
                    "ms_id": m["ms_id"],
                    "title": m["title"],
                    "edition_id": m["edition_id"],
                    "edition_version": m["edition_version"],
                    "released_at": m["released_at"],
                    "pages": [self._public_page_dto(m, p) for p in pages],
                }
            )
        return {"generated_at": now_iso(), "manuscripts": manuscripts}

    def public_manuscript(self, ms_id: str) -> dict:
        data = self.public_index()
        for ms in data["manuscripts"]:
            if ms["ms_id"] == ms_id:
                return ms
        raise ManuscriptNotFound(f"手稿 {ms_id} 不在公开索引中（可能已撤回）")

    def public_page(self, page_id: str) -> dict:
        page = self.get_page(page_id)
        vis = self.page_visibility(page_id)
        if not vis["public"]:
            # 对外统一 404 语义：不确认撤回页存在，也不返回任何定位信息。
            raise PageNotPublic(
                "该页不在公开索引中", details={"reasons": vis["reasons"]}
            )
        m = self._q1("SELECT * FROM manuscripts WHERE ms_id=?", (page["ms_id"],))
        cur = vis["current"]
        return {
            "ms_id": page["ms_id"],
            "ms_title": m["title"],
            "page_id": page_id,
            "image_code": page["image_code"],
            "image_url": f"/img/{page['image_code']}.png",
            "width": page["width"],
            "height": page["height"],
            "edition_id": cur["edition_id"],
            "edition_version": cur["version"],
            "ordinal": cur["ordinal"],
            "label": cur["label"],
        }

    def public_annotations(self, ms_id: str | None = None) -> list[dict]:
        sql = """
            SELECT a.annotation_id, a.text, a.shape_json, a.offline_created_at,
                   pr.ordinal, pr.label, pr.synced_at, pr.edition_id,
                   e.version AS edition_version, m.ms_id, m.title AS ms_title,
                   p.page_id, p.image_code
            FROM public_refs pr
            JOIN annotations a ON a.annotation_id = pr.annotation_id
            JOIN pages p ON p.page_id = pr.page_id
            JOIN manuscripts m ON m.ms_id = p.ms_id
            JOIN editions e ON e.edition_id = pr.edition_id
            WHERE pr.state='active'
              AND e.status='current'
              AND m.status='public'
              AND p.withdrawn_at IS NULL
              AND EXISTS (
                  SELECT 1 FROM edition_pages ep
                  WHERE ep.edition_id = e.edition_id AND ep.page_id = p.page_id
              )
        """
        params: tuple = ()
        if ms_id is not None:
            sql += " AND m.ms_id=?"
            params = (ms_id,)
        sql += " ORDER BY m.ms_id, pr.ordinal, a.created_at"
        rows = self._qa(sql, params)
        return [self._public_annotation_dto(r) for r in rows]

    @staticmethod
    def _public_page_dto(ms_row: sqlite3.Row, p: sqlite3.Row) -> dict:
        return {
            "page_id": p["page_id"],
            "ordinal": p["ordinal"],
            "label": p["label"],
            "image_code": p["image_code"],
            "image_url": f"/img/{p['image_code']}.png",
            "width": p["width"],
            "height": p["height"],
        }

    @staticmethod
    def _public_annotation_dto(r: sqlite3.Row) -> dict:
        return {
            "annotation_id": r["annotation_id"],
            "text": r["text"],
            "shape": _loads_json(r["shape_json"], {}),
            "offline_created_at": r["offline_created_at"],
            "reference_synced_at": r["synced_at"],
            "page": {
                "ms_id": r["ms_id"],
                "ms_title": r["ms_title"],
                "page_id": r["page_id"],
                "ordinal": r["ordinal"],
                "label": r["label"],
                "edition_id": r["edition_id"],
                "edition_version": r["edition_version"],
                "image_code": r["image_code"],
                "image_url": f"/img/{r['image_code']}.png",
            },
        }

    # ------------------------------------------------------------------
    # 保全 / 内部回查（不经过公开边界）
    # ------------------------------------------------------------------
    def get_annotation(self, annotation_id: str) -> dict:
        row = self._q1(
            "SELECT * FROM annotations WHERE annotation_id=?", (annotation_id,)
        )
        if row is None:
            raise AnnotationNotFound(annotation_id)
        return self._annotation_dict(row)

    def get_annotation_by_submission(self, submission_id: str) -> dict | None:
        row = self._q1(
            "SELECT * FROM annotations WHERE submission_id=?", (submission_id,)
        )
        return self._annotation_dict(row) if row else None

    @staticmethod
    def _annotation_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["shape"] = _loads_json(d.pop("shape_json", "{}"), {})
        return d

    def get_decision_by_submission(self, submission_id: str) -> dict | None:
        row = self._q1(
            "SELECT * FROM decisions WHERE submission_id=?", (submission_id,)
        )
        return self._decision_dict(row) if row else None

    def list_decisions(
        self, borrow_id: str | None = None, outcome: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        sql = "SELECT * FROM decisions WHERE 1=1"
        params: list[Any] = []
        if borrow_id:
            sql += " AND borrow_id=?"
            params.append(borrow_id)
        if outcome:
            sql += " AND outcome=?"
            params.append(outcome)
        sql += " ORDER BY decided_at DESC, decision_id DESC LIMIT ?"
        params.append(limit)
        return [self._decision_dict(r) for r in self._qa(sql, tuple(params))]

    @staticmethod
    def _decision_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["detail"] = _loads_json(d.pop("reason_detail", "{}"), {})
        d["reason_text"] = REASON_TEXT.get(d["reason_code"], d["reason_code"])
        return d

    def get_submission_raw(self, submission_id: str) -> bytes | None:
        row = self._q1(
            "SELECT raw_bytes FROM inbound_submissions WHERE submission_id=?",
            (submission_id,),
        )
        return bytes(row["raw_bytes"]) if row else None

    def get_borrow(self, borrow_id: str) -> dict:
        """原借阅回查：冻结快照 + 现行映射 + 全部提交判定。"""
        b = self._q1("SELECT * FROM borrows WHERE borrow_id=?", (borrow_id,))
        if b is None:
            raise BorrowNotFound(f"借阅号 {borrow_id} 不存在")
        bd = dict(b)
        ms = self._q1("SELECT * FROM manuscripts WHERE ms_id=?", (b["ms_id"],))
        bd["manuscript"] = dict(ms) if ms else None

        receipts = []
        for r in self._qa(
            """
            SELECT r.*, e.version AS edition_version, e.released_at AS edition_released_at
            FROM receipts r JOIN editions e ON e.edition_id = r.edition_id
            WHERE r.borrow_id=? ORDER BY r.received_at, r.receipt_id
            """,
            (borrow_id,),
        ):
            rd = dict(r)
            cur = self._q1(
                """
                SELECT ep.edition_id, ep.ordinal, ep.label, e.version, e.status
                FROM edition_pages ep JOIN editions e ON e.edition_id=ep.edition_id
                WHERE ep.page_id=? AND e.status='current'
                """,
                (r["page_id"],),
            )
            rd["snapshot"] = {
                "edition_id": r["edition_id"],
                "edition_version": rd["edition_version"],
                "ordinal": r["ordinal_at_receipt"],
                "label": r["label_at_receipt"],
                "received_at": r["received_at"],
                "evidence": r["evidence"],
            }
            rd["current_reference"] = dict(cur) if cur else None
            receipts.append(rd)
        bd["receipts"] = receipts

        submissions = []
        for s in self._qa(
            "SELECT * FROM inbound_submissions WHERE borrow_id=? "
            "ORDER BY arrived_at, submission_id",
            (borrow_id,),
        ):
            ann = self.get_annotation_by_submission(s["submission_id"])
            dec = self.get_decision_by_submission(s["submission_id"])
            submissions.append(
                {
                    "submission_id": s["submission_id"],
                    "raw_sha256": s["raw_sha256"],
                    "arrived_at": s["arrived_at"],
                    "channel": s["channel"],
                    "parse_ok": bool(s["parse_ok"]),
                    "parse_error": s["parse_error"],
                    "annotation": ann,
                    "decision": dec,
                }
            )
        bd["submissions"] = submissions
        bd["decision_counts"] = self._decision_counts(borrow_id)
        return bd

    def _decision_counts(self, borrow_id: str) -> dict:
        rows = self._qa(
            "SELECT outcome, COUNT(*) AS n FROM decisions WHERE borrow_id=? "
            "GROUP BY outcome",
            (borrow_id,),
        )
        counts = {OUTCOME_ATTACHED: 0, OUTCOME_REJECTED: 0, OUTCOME_QUARANTINED: 0}
        for r in rows:
            counts[r["outcome"]] = r["n"]
        return counts

    def preservation_page(self, page_id: str) -> dict:
        """保全研修视角：原页 + 谁凭什么凭证收过 + 挂在它上面的批注判定。"""
        page = self.get_page(page_id)
        vis = self.page_visibility(page_id)
        receipt_rows = self._qa(
            """
            SELECT r.*, b.borrower, b.status AS borrow_status, e.version AS edition_version
            FROM receipts r
            JOIN borrows b ON b.borrow_id = r.borrow_id
            JOIN editions e ON e.edition_id = r.edition_id
            WHERE r.page_id=? ORDER BY r.received_at
            """,
            (page_id,),
        )
        receipts = []
        for r in receipt_rows:
            rd = dict(r)
            rd["snapshot"] = {
                "ordinal": r["ordinal_at_receipt"],
                "label": r["label_at_receipt"],
                "edition_version": r["edition_version"],
                "received_at": r["received_at"],
                "evidence": r["evidence"],
            }
            receipts.append(rd)
        ann_rows = self._qa(
            "SELECT * FROM annotations WHERE attached_page_id=? ORDER BY created_at",
            (page_id,),
        )
        annotations = []
        for a in ann_rows:
            ad = self._annotation_dict(a)
            dec = self.get_decision_by_submission(a["submission_id"])
            ad["decision"] = dec
            ref = self._q1(
                "SELECT * FROM public_refs WHERE annotation_id=?", (a["annotation_id"],)
            )
            ad["public_ref"] = dict(ref) if ref else None
            annotations.append(ad)
        return {"page": page, "visibility": vis, "receipts": receipts,
                "annotations": annotations}

    # ------------------------------------------------------------------
    # 重启后完整性复核
    # ------------------------------------------------------------------
    def verify_integrity(self) -> dict:
        violations: list[str] = []

        for d in self._qa("SELECT * FROM decisions"):
            sub = self._q1(
                "SELECT 1 FROM inbound_submissions WHERE submission_id=?",
                (d["submission_id"],),
            )
            if sub is None:
                violations.append(f"decision {d['decision_id']} 缺少提交记录")
                continue
            a = self._q1(
                "SELECT * FROM annotations WHERE submission_id=?",
                (d["submission_id"],),
            )
            if a is None:
                violations.append(f"decision {d['decision_id']} 缺少批注实体")
            if d["outcome"] == OUTCOME_ATTACHED:
                if not d["matched_receipt_id"] or not d["resolved_page_id"]:
                    violations.append(
                        f"attached decision {d['decision_id']} 缺少 receipt/page 锚点"
                    )
                r = self._q1(
                    "SELECT * FROM receipts WHERE receipt_id=?",
                    (d["matched_receipt_id"],),
                ) if d["matched_receipt_id"] else None
                if r is None:
                    violations.append(
                        f"decision {d['decision_id']} 指向的 receipt 不存在"
                    )
                else:
                    if r["borrow_id"] != d["borrow_id"]:
                        violations.append(
                            f"decision {d['decision_id']} 跨借阅匹配 receipt"
                        )
                    if r["page_id"] != d["resolved_page_id"]:
                        violations.append(
                            f"decision {d['decision_id']} 解析页与 receipt 页不一致"
                        )
                    if a is not None:
                        if a["attached_page_id"] != d["resolved_page_id"]:
                            violations.append(
                                f"annotation {a['annotation_id']} 挂接页与判定不一致"
                            )
                        if a["receipt_id"] != r["receipt_id"]:
                            violations.append(
                                f"annotation {a['annotation_id']} 未指向同一 receipt"
                            )

        for r in self._qa("SELECT * FROM receipts"):
            p = self._q1("SELECT ms_id FROM pages WHERE page_id=?", (r["page_id"],))
            if p is None or p["ms_id"] != r["ms_id"]:
                violations.append(f"receipt {r['receipt_id']} 的页与手稿范围不一致")

        for pr in self._qa("SELECT * FROM public_refs"):
            a = self._q1(
                "SELECT state FROM annotations WHERE annotation_id=?",
                (pr["annotation_id"],),
            )
            if a is None or a["state"] != OUTCOME_ATTACHED:
                violations.append(f"public_ref {pr['annotation_id']} 缺少已挂接批注")
                continue
            vis = self.page_visibility(pr["page_id"])
            if pr["state"] == REF_ACTIVE:
                if not vis["public"]:
                    violations.append(
                        f"active public_ref {pr['annotation_id']} 指向非公开页 "
                        f"{pr['page_id']}（{vis['reasons']}）"
                    )
                cur = vis["current"]
                if cur is None:
                    violations.append(
                        f"active public_ref {pr['annotation_id']} 找不到现行版次映射"
                    )
                elif (
                    cur["edition_id"] != pr["edition_id"]
                    or cur["ordinal"] != pr["ordinal"]
                    or cur["label"] != pr["label"]
                ):
                    violations.append(
                        f"public_ref {pr['annotation_id']} 引用定位未随版次同步"
                    )

        for b in self._qa("SELECT * FROM borrows"):
            m = self._q1("SELECT withdrawn_at FROM manuscripts WHERE ms_id=?",
                         (b["ms_id"],))
            if m is not None and m["withdrawn_at"] and b["created_at"] > m["withdrawn_at"]:
                violations.append(
                    f"借阅 {b['borrow_id']} 创建于手稿 {b['ms_id']} 撤回之后，"
                    "违反撤回后不得新借承诺"
                )

        return {
            "ok": not violations,
            "violations": violations,
            "checked_at": now_iso(),
            "rule_version": RULE_VERSION,
            "counts": self.stats(),
        }
