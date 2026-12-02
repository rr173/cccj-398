"""阅点命令行入口。

示例：
  python -m reading_point.cli demo
  python -m reading_point.cli verify --db data/demo.db
  python -m reading_point.cli serve --db data/rp.db --port 8000
  python -m reading_point.cli borrow show B-JIA-0001 --db data/demo.db
  python -m reading_point.cli public annotations --db data/demo.db
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .demo import run_demo
from .errors import RPError
from .service import LibraryService

DEFAULT_DB = os.environ.get("RP_DB", "data/rp.db")


def emit(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _svc(args: argparse.Namespace) -> LibraryService:
    return LibraryService(args.db)


def cmd_demo(args: argparse.Namespace) -> int:
    report = run_demo(args.db, verbose=not (args.quiet or args.json))
    if args.json:
        emit(report)
    return 0 if report["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit({"initialized": str(Path(args.db).resolve()), "stats": svc.stats()})
    svc.close()
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.stats())
    svc.close()
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    svc = _svc(args)
    report = svc.verify_integrity()
    emit(report)
    svc.close()
    return 0 if report["ok"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .api import serve

    svc = LibraryService(args.db)
    try:
        serve(svc, host=args.host, port=args.port)
    except KeyboardInterrupt:
        pass
    finally:
        svc.close()
    return 0


def cmd_ms_create(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.create_manuscript(args.ms_id, args.title))
    svc.close()
    return 0


def cmd_page_add(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.add_page(args.ms_id, args.page_id, seed=args.seed))
    svc.close()
    return 0


def cmd_edition_release(args: argparse.Namespace) -> int:
    svc = _svc(args)
    if args.mapping_file:
        pages = json.loads(Path(args.mapping_file).read_text(encoding="utf-8"))
    else:
        pages = json.loads(args.pages_json or "[]")
    emit(svc.release_edition(
        args.ms_id, args.version, pages, note=args.note,
        released_at=args.at))
    svc.close()
    return 0


def cmd_borrow_create(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.create_borrow(args.ms_id, args.borrower, args.borrow_id, at=args.at))
    svc.close()
    return 0


def cmd_receipt_add(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.record_receipt(
        args.borrow_id, args.page_id, edition_id=args.edition_id,
        ordinal=args.ordinal, label=args.label, received_at=args.at,
        evidence=args.evidence))
    svc.close()
    return 0


def cmd_borrow_show(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.get_borrow(args.borrow_id))
    svc.close()
    return 0


def cmd_borrow_transfer(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.transfer_to_preservation(args.borrow_id, args.note, at=args.at))
    svc.close()
    return 0


def cmd_withdraw_ms(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.withdraw_manuscript(args.ms_id, args.reason or "", at=args.at))
    svc.close()
    return 0


def cmd_withdraw_page(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.withdraw_page(args.page_id, args.reason or "", at=args.at))
    svc.close()
    return 0


def cmd_annotate_submit(args: argparse.Namespace) -> int:
    svc = _svc(args)
    raw = Path(args.file).read_bytes() if args.file else sys.stdin.buffer.read()
    result = svc.ingest_annotation(
        args.borrow_id, raw, arrived_at=args.at, channel=args.channel,
        publish=args.publish)
    emit(result)
    svc.close()
    return 0 if result["decision"]["outcome"] != "quarantined" else 2


def cmd_decision_list(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.list_decisions(borrow_id=args.borrow, outcome=args.outcome))
    svc.close()
    return 0


def cmd_public_index(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.public_index())
    svc.close()
    return 0


def cmd_public_manuscript(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.public_manuscript(args.ms_id))
    svc.close()
    return 0


def cmd_public_page(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.public_page(args.page_id))
    svc.close()
    return 0


def cmd_public_annotations(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.public_annotations(args.ms_id))
    svc.close()
    return 0


def cmd_preservation_borrow(args: argparse.Namespace) -> int:
    return cmd_borrow_show(args)


def cmd_preservation_page(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.preservation_page(args.page_id))
    svc.close()
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    svc = _svc(args)
    emit(svc.list_audit(limit=args.limit, kind=args.kind))
    svc.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rp", description="阅点：手稿借阅与离线批注证据服务")
    p.add_argument("--version", action="version", version=f"reading-point {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add_db(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--db", default=DEFAULT_DB, help=f"SQLite 库路径（默认 {DEFAULT_DB}）")

    sp = sub.add_parser("demo", help="运行甲/乙端到端情景并做重启复核")
    sp.add_argument("--db", default=None, help="演示库路径（默认仓库 data/demo.db）")
    sp.add_argument("--quiet", action="store_true")
    sp.add_argument("--json", action="store_true", help="只输出最终报告 JSON")
    sp.set_defaults(func=cmd_demo)

    sp = sub.add_parser("init", help="初始化空库")
    add_db(sp); sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("stats", help="统计各表行数")
    add_db(sp); sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("verify", help="重启后完整性/不变量校验")
    add_db(sp); sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("serve", help="启动本地 JSON/HTTP 服务")
    add_db(sp)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8000)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("ms-create", help="登记手稿")
    add_db(sp)
    sp.add_argument("ms_id")
    sp.add_argument("title")
    sp.set_defaults(func=cmd_ms_create)

    sp = sub.add_parser("page-add", help="登记扫描页并生成小图代号")
    add_db(sp)
    sp.add_argument("ms_id")
    sp.add_argument("page_id")
    sp.add_argument("--seed", default=None)
    sp.set_defaults(func=cmd_page_add)

    sp = sub.add_parser("edition-release", help="发布版次（页序/命名修订）并同步引用")
    add_db(sp)
    sp.add_argument("ms_id")
    sp.add_argument("version")
    sp.add_argument("--pages-json", help="页映射 JSON 数组")
    sp.add_argument("--mapping-file", help="页映射 JSON 文件")
    sp.add_argument("--note")
    sp.add_argument("--at")
    sp.set_defaults(func=cmd_edition_release)

    sp = sub.add_parser("borrow-create", help="分配借阅编号")
    add_db(sp)
    sp.add_argument("ms_id")
    sp.add_argument("borrower")
    sp.add_argument("borrow_id", nargs="?")
    sp.add_argument("--at")
    sp.set_defaults(func=cmd_borrow_create)

    sp = sub.add_parser("receipt-add", help="登记实际收页凭证")
    add_db(sp)
    sp.add_argument("borrow_id")
    sp.add_argument("page_id")
    sp.add_argument("--edition-id")
    sp.add_argument("--ordinal", type=int)
    sp.add_argument("--label")
    sp.add_argument("--at")
    sp.add_argument("--evidence")
    sp.set_defaults(func=cmd_receipt_add)

    sp = sub.add_parser("borrow-show", help="原借阅回查（快照+现行映射+判定）")
    add_db(sp)
    sp.add_argument("borrow_id")
    sp.set_defaults(func=cmd_borrow_show)

    sp = sub.add_parser("borrow-transfer", help="有效借阅转入保全研修")
    add_db(sp)
    sp.add_argument("borrow_id")
    sp.add_argument("--note")
    sp.add_argument("--at")
    sp.set_defaults(func=cmd_borrow_transfer)

    sp = sub.add_parser("withdraw-ms", help="撤回手稿（禁止新借阅、挂起公共引用）")
    add_db(sp)
    sp.add_argument("ms_id")
    sp.add_argument("--reason")
    sp.add_argument("--at")
    sp.set_defaults(func=cmd_withdraw_ms)

    sp = sub.add_parser("withdraw-page", help="撤回单个页")
    add_db(sp)
    sp.add_argument("page_id")
    sp.add_argument("--reason")
    sp.add_argument("--at")
    sp.set_defaults(func=cmd_withdraw_page)

    sp = sub.add_parser("annotate-submit", help="交回离线批注包（字节原样入库判定）")
    add_db(sp)
    sp.add_argument("borrow_id")
    sp.add_argument("--file", help="离线批注 JSON 文件；缺省读 stdin")
    sp.add_argument("--at")
    sp.add_argument("--channel", default="offline-return")
    sp.add_argument("--publish", action="store_true", help="挂接成功后立即发布公共引用")
    sp.set_defaults(func=cmd_annotate_submit)

    sp = sub.add_parser("decision-list", help="列出原判定")
    add_db(sp)
    sp.add_argument("--borrow")
    sp.add_argument("--outcome", choices=["attached", "rejected", "quarantined"])
    sp.set_defaults(func=cmd_decision_list)

    sp = sub.add_parser("public-index", help="访客：公开索引")
    add_db(sp); sp.set_defaults(func=cmd_public_index)

    sp = sub.add_parser("public-manuscript", help="访客：某手稿公开索引")
    add_db(sp); sp.add_argument("ms_id"); sp.set_defaults(func=cmd_public_manuscript)

    sp = sub.add_parser("public-page", help="访客：公开页定位（撤回页 404）")
    add_db(sp); sp.add_argument("page_id"); sp.set_defaults(func=cmd_public_page)

    sp = sub.add_parser("public-annotations", help="访客：公共批注流（不含撤回页）")
    add_db(sp); sp.add_argument("--ms-id"); sp.set_defaults(func=cmd_public_annotations)

    sp = sub.add_parser("preservation-borrow", help="保全：原借阅完整回查")
    add_db(sp); sp.add_argument("borrow_id"); sp.set_defaults(func=cmd_preservation_borrow)

    sp = sub.add_parser("preservation-page", help="保全：原页证据档案")
    add_db(sp); sp.add_argument("page_id"); sp.set_defaults(func=cmd_preservation_page)

    sp = sub.add_parser("audit", help="审计事件流")
    add_db(sp)
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--kind")
    sp.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RPError as exc:
        print(json.dumps({"error": exc.code, "message": exc.message,
                          "details": exc.details}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 2
    except BrokenPipeError:  # 管道到 head 时安静退出
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
