"""SQLite 持久化层。

所有“原页、原判定、原借阅”都落在这一个库文件里；重启进程后重新打开
同一文件即可完整回查。写操作通过 :meth:`Database.tx` 串行化并提交/回滚。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = "1"

DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 手稿（一层管理对象；撤回状态在手稿级）
CREATE TABLE IF NOT EXISTS manuscripts (
    ms_id          TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'public'
                   CHECK (status IN ('public','withdrawn')),
    created_at     TEXT NOT NULL,
    withdrawn_at   TEXT,
    withdraw_reason TEXT
);

-- 扫描页实例：稳定 page_id 不随页序/命名修订变化。
-- image_code 是本地小图片的内容代号：扫描字节完全相同的页（哪怕属于
-- 不同手稿）image_code 相同，但 page_id 与所属手稿各自独立。
CREATE TABLE IF NOT EXISTS pages (
    page_id        TEXT PRIMARY KEY,
    ms_id          TEXT NOT NULL REFERENCES manuscripts(ms_id),
    image_code     TEXT NOT NULL,
    image_file     TEXT,
    width          INTEGER NOT NULL DEFAULT 16,
    height         INTEGER NOT NULL DEFAULT 16,
    content_sha256 TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    withdrawn_at   TEXT,
    withdraw_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_pages_ms   ON pages(ms_id);
CREATE INDEX IF NOT EXISTS idx_pages_code ON pages(image_code);

-- 公开版次（固定版材料）。同一手稿至多一个 status='current'。
CREATE TABLE IF NOT EXISTS editions (
    edition_id  TEXT PRIMARY KEY,
    ms_id       TEXT NOT NULL REFERENCES manuscripts(ms_id),
    version     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'current'
                CHECK (status IN ('current','superseded')),
    note        TEXT,
    released_at TEXT NOT NULL,
    UNIQUE (ms_id, version)
);
CREATE INDEX IF NOT EXISTS idx_editions_ms ON editions(ms_id);

-- 版次内的页序与命名快照：修订页序/改名 = 新增 edition 并写入新映射，
-- 旧 edition 行与旧映射永久保留，供原借阅回查。
CREATE TABLE IF NOT EXISTS edition_pages (
    edition_id TEXT NOT NULL REFERENCES editions(edition_id),
    ordinal    INTEGER NOT NULL,
    page_id    TEXT NOT NULL REFERENCES pages(page_id),
    label      TEXT NOT NULL,
    PRIMARY KEY (edition_id, ordinal),
    UNIQUE (edition_id, page_id)
);
CREATE INDEX IF NOT EXISTS idx_ep_pages_page ON edition_pages(page_id);

-- 借阅编号本身。分配编号 != 实际收到页。
CREATE TABLE IF NOT EXISTS borrows (
    borrow_id       TEXT PRIMARY KEY,
    ms_id           TEXT NOT NULL REFERENCES manuscripts(ms_id),
    borrower        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'issued'
                    CHECK (status IN ('issued','active','transferred','closed')),
    created_at      TEXT NOT NULL,
    transferred_at  TEXT,
    transfer_note   TEXT
);
CREATE INDEX IF NOT EXISTS idx_borrows_ms ON borrows(ms_id);

-- 实际接收页凭证（交接记录）。这是“确实拿到过该页”的唯一证据来源。
-- 证据绑定 (借阅号, 手稿, 稳定页, 收页时版次/原序/原名快照)。
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id           TEXT PRIMARY KEY,
    borrow_id            TEXT NOT NULL REFERENCES borrows(borrow_id),
    ms_id                TEXT NOT NULL REFERENCES manuscripts(ms_id),
    page_id              TEXT NOT NULL REFERENCES pages(page_id),
    image_code           TEXT NOT NULL,
    edition_id           TEXT NOT NULL REFERENCES editions(edition_id),
    ordinal_at_receipt   INTEGER NOT NULL,
    label_at_receipt     TEXT NOT NULL,
    received_at          TEXT NOT NULL,
    evidence             TEXT NOT NULL,
    UNIQUE (borrow_id, page_id)
);
CREATE INDEX IF NOT EXISTS idx_receipts_borrow ON receipts(borrow_id);
CREATE INDEX IF NOT EXISTS idx_receipts_code   ON receipts(borrow_id, image_code);

-- 离线批注原始包逐字节留存（两份字节一致的包是两行、两个 submission_id）。
CREATE TABLE IF NOT EXISTS inbound_submissions (
    submission_id TEXT PRIMARY KEY,
    borrow_id     TEXT NOT NULL,
    raw_bytes     BLOB NOT NULL,
    raw_sha256    TEXT NOT NULL,
    arrived_at    TEXT NOT NULL,
    channel       TEXT NOT NULL DEFAULT 'offline-return',
    parse_ok      INTEGER NOT NULL DEFAULT 1,
    parse_error   TEXT
);
CREATE INDEX IF NOT EXISTS idx_sub_borrow ON inbound_submissions(borrow_id);

-- 批注实体（解析后的形状/文本/页引用）与挂接结果。
CREATE TABLE IF NOT EXISTS annotations (
    annotation_id          TEXT PRIMARY KEY,
    submission_id          TEXT NOT NULL UNIQUE
                           REFERENCES inbound_submissions(submission_id),
    client_annotation_id   TEXT,
    borrow_id              TEXT NOT NULL,
    ms_id                  TEXT,
    claimed_image_code     TEXT,
    claimed_ordinal        INTEGER,
    claimed_label          TEXT,
    claimed_edition_version TEXT,
    shape_json             TEXT NOT NULL DEFAULT '{}',
    text                   TEXT,
    author_label           TEXT,
    offline_created_at     TEXT,
    payload_sha256         TEXT NOT NULL,
    state                  TEXT NOT NULL
                           CHECK (state IN ('attached','rejected','quarantined')),
    attached_page_id       TEXT REFERENCES pages(page_id),
    receipt_id             TEXT REFERENCES receipts(receipt_id),
    created_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ann_borrow  ON annotations(borrow_id);
CREATE INDEX IF NOT EXISTS idx_ann_page    ON annotations(attached_page_id);
CREATE INDEX IF NOT EXISTS idx_ann_state   ON annotations(state);

-- 每次入库的原判定，只追加、不更新、不删除。
CREATE TABLE IF NOT EXISTS decisions (
    decision_id             TEXT PRIMARY KEY,
    submission_id           TEXT NOT NULL UNIQUE
                            REFERENCES inbound_submissions(submission_id),
    annotation_id           TEXT,
    borrow_id               TEXT NOT NULL,
    rule_version            TEXT NOT NULL,
    outcome                 TEXT NOT NULL
                            CHECK (outcome IN ('attached','rejected','quarantined')),
    reason_code             TEXT NOT NULL,
    reason_detail           TEXT NOT NULL DEFAULT '{}',
    matched_receipt_id      TEXT,
    resolved_page_id        TEXT,
    late_after_withdrawal   INTEGER NOT NULL DEFAULT 0,
    decided_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dec_borrow  ON decisions(borrow_id);
CREATE INDEX IF NOT EXISTS idx_dec_outcome ON decisions(outcome);

-- 公共引用投影：每条已发布公共批注一行，指向“当前公开版次”的定位。
-- 新版次发布时在事务内同步改引用；目标页撤回或从新版次消失则
-- state='suspended'，公开查询永远过滤。
CREATE TABLE IF NOT EXISTS public_refs (
    annotation_id  TEXT PRIMARY KEY REFERENCES annotations(annotation_id),
    edition_id     TEXT NOT NULL REFERENCES editions(edition_id),
    page_id        TEXT NOT NULL REFERENCES pages(page_id),
    ordinal        INTEGER NOT NULL,
    label          TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'active'
                   CHECK (state IN ('active','suspended')),
    suspend_reason TEXT,
    synced_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pubref_edition ON public_refs(edition_id);
CREATE INDEX IF NOT EXISTS idx_pubref_page    ON public_refs(page_id);

-- 审计事件（撤回、发版、收页、转保全、发布、判定等）。
CREATE TABLE IF NOT EXISTS audit_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'system',
    kind        TEXT NOT NULL,
    entity_type TEXT,
    entity_id   TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_events(entity_type, entity_id);
"""


class Database:
    """单连接 SQLite 包装；RLock 允许 HTTP 多线程共享同一服务实例。"""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = Path(path) if path != ":memory:" else Path(":memory:")
        if path != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.init_schema()

    def init_schema(self) -> None:
        with self._lock:
            self.conn.executescript(DDL)
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (SCHEMA_VERSION,),
            )

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """显式事务上下文：成功提交，异常回滚。

        同一线程嵌套调用时复用外层事务（由最外层负责提交/回滚）。
        """
        with self._lock:
            outer = not self.conn.in_transaction
            if outer:
                self.conn.execute("BEGIN")
            try:
                yield self.conn
                if outer:
                    self.conn.execute("COMMIT")
            except Exception:
                if outer:
                    self.conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self.conn.close()
