"""本地 HTTP/JSON 服务（标准库实现，无第三方依赖）。

公开路由只暴露 :class:`LibraryService` 的公开读模型；撤回页经服务层
统一按不可见处理（404）。``/api/internal/*`` 与 ``/api/preservation/*``
是阅点操作台/保全研修通道，部署时应只监听本机或加网关鉴权。
"""

from __future__ import annotations

import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .errors import RPError
from .service import LibraryService


def build_server(svc: LibraryService, host: str = "127.0.0.1", port: int = 8000):
    handler = make_handler(svc)

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return _Server((host, port), handler)


def serve(svc: LibraryService, host: str = "127.0.0.1", port: int = 8000) -> None:
    httpd = build_server(svc, host, port)
    actual = httpd.server_address
    print(f"[阅点] 服务已启动：http://{actual[0]}:{actual[1]} （Ctrl+C 停止）")
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def render_dashboard(svc: LibraryService) -> str:
    index = svc.public_index()
    annotations = svc.public_annotations()
    ms_blocks = []
    for ms in index["manuscripts"]:
        rows = []
        for p in ms["pages"]:
            rows.append(
                "<tr>"
                f'<td class="num">{p["ordinal"]}</td>'
                f'<td><img class="thumb" src="{_esc(p["image_url"])}" '
                f'alt="{_esc(p["image_code"])}"></td>'
                f'<td>{_esc(p["label"])}</td>'
                f'<td><code>{_esc(p["page_id"])}</code></td>'
                f'<td><a href="/page/{_esc(p["page_id"])}">查看定位</a> '
                f'<a href="{_esc(p["image_url"])}">小图代号图</a></td>'
                "</tr>"
            )
        if not rows:
            rows.append('<tr><td colspan="5" class="muted">该手稿当前没有可公开的页。</td></tr>')
        ms_blocks.append(
            f'<section><h2>{_esc(ms["title"])} '
            f'<span class="tag">{_esc(ms["ms_id"])} · 现行版次 {_esc(ms["edition_version"])}</span></h2>'
            '<table><thead><tr><th>序</th><th>代号图</th><th>页名</th><th>稳定页 ID</th><th>操作</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>'
        )

    ann_rows = []
    for a in annotations:
        pg = a["page"]
        shape = json.dumps(a["shape"], ensure_ascii=False)
        ann_rows.append(
            "<tr>"
            f'<td>{_esc(a["text"])}</td>'
            f'<td><code>{_esc(shape)}</code></td>'
            f'<td>{_esc(pg["ms_title"])} · 第{pg["ordinal"]}页「{_esc(pg["label"])}」'
            f'（{_esc(pg["edition_version"])}）<br>'
            f'<code>{_esc(pg["page_id"])}</code> · <code>{_esc(pg["image_code"])}</code></td>'
            f'<td><a href="/page/{_esc(pg["page_id"])}">沿引用查看公开页</a></td>'
            "</tr>"
        )
    if not ann_rows:
        ann_rows.append('<tr><td colspan="4" class="muted">当前没有可见的公共批注。</td></tr>')

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>阅点 · 公开索引</title>
<style>
body{{font-family:-apple-system,"Noto Sans CJK SC","Microsoft YaHei",sans-serif;
margin:0;background:#f6f4ef;color:#23211c;line-height:1.6}}
header{{background:#2f3b33;color:#f4efe2;padding:20px 28px}}
header h1{{margin:0 0 4px;font-size:22px}}
header p{{margin:0;opacity:.85;font-size:13px}}
main{{max-width:1080px;margin:24px auto;padding:0 20px}}
section{{background:#fffdf7;border:1px solid #e2dccb;border-radius:10px;
padding:16px 20px;margin:18px 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}}
h2{{font-size:17px;margin:0 0 12px}}
.tag{{font-size:12px;font-weight:400;color:#7a725f;margin-left:8px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border-bottom:1px solid #ece6d6;padding:8px 10px;text-align:left;vertical-align:top}}
th{{color:#6b6350;font-weight:600;background:#faf7ee}}
.num{{width:42px;text-align:center}}
.thumb{{width:28px;height:28px;image-rendering:pixelated;border:1px solid #d8d1bd;background:#eee}}
code{{background:#f1ecdd;padding:1px 5px;border-radius:4px;font-size:12px}}
a{{color:#2f6b4f;text-decoration:none}} a:hover{{text-decoration:underline}}
.muted{{color:#948b74}}
footer{{max-width:1080px;margin:24px auto;padding:0 20px 40px;color:#8a826d;font-size:12px}}
.banner{{background:#eef3ee;border-left:4px solid #2f6b4f;padding:10px 14px;border-radius:6px;font-size:13px;margin-bottom:18px}}
</style></head>
<body>
<header><h1>学校阅点 · 手稿公开索引</h1>
<p>扫描页以本地小图片代号与形状数据表示；撤回原稿不进入公开索引，也不能经公共批注回读。</p></header>
<main>
<div class="banner">本页只展示当前公开版次中未撤回的页与已同步引用的公共批注。
撤回页的原借阅、收页凭证与判定请走保全研修通道（<code>/api/preservation/*</code>）。</div>
{''.join(ms_blocks)}
<section><h2>公共批注（引用已随现行公开版次同步）</h2>
<table><thead><tr><th>批注内容</th><th>形状数据</th><th>当前页定位</th><th>公开页</th></tr></thead>
<tbody>{''.join(ann_rows)}</tbody></table></section>
</main>
<footer>Reading Point {_esc(__import__('reading_point').__version__)} ·
生成于 {_esc(index['generated_at'])} · API：<a href="/api/public/index">/api/public/index</a> ·
<a href="/api/public/annotations">/api/public/annotations</a></footer>
</body></html>"""


def render_public_page(svc: LibraryService, page_id: str) -> tuple[str, int]:
    try:
        p = svc.public_page(page_id)
    except RPError as exc:
        if exc.status == 404:
            body = (
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<title>页不存在或已撤回</title></head>"
                "<body style='font-family:sans-serif;padding:40px'>"
                f"<h1>404</h1><p>页 <code>{html.escape(page_id)}</code> 不在公开索引中"
                "（可能已撤回或不属于现行公开版次）。</p>"
                "<p><a href='/'>返回公开索引</a></p></body></html>"
            )
            return body, 404
        raise
    img = f"<img src='{_esc(p['image_url'])}' width='96' height='96' " \
          "style='image-rendering:pixelated;border:1px solid #ccc'>"
    body = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{_esc(p['ms_title'])} · 第{p['ordinal']}页</title></head>
<body style="font-family:sans-serif;padding:40px;line-height:1.7">
<p><a href="/">← 返回公开索引</a></p>
<h1>{_esc(p['ms_title'])} · 第 {p['ordinal']} 页「{_esc(p['label'])}」</h1>
<p>稳定页 ID：<code>{_esc(p['page_id'])}</code><br>
小图代号：<code>{_esc(p['image_code'])}</code>（版次 {_esc(p['edition_version'])}）</p>
{img}
</body></html>"""
    return body, 200


def make_handler(svc: LibraryService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ReadingPoint/1.0"

        def log_message(self, fmt, *args):  # 保持测试/演示输出干净
            return

        # ---- 响应工具 -------------------------------------------------
        def _send_json(self, obj, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_html(self, text: str, status: int = 200) -> None:
            data = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_bytes(self, data: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _read_json(self) -> dict:
            raw = self._read_body()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RPError(f"请求体不是合法 JSON：{exc}")
            if not isinstance(data, dict):
                raise RPError("请求体必须是 JSON 对象")
            return data

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, RPError):
                self._send_json(
                    {"error": exc.code, "message": exc.message, "details": exc.details},
                    status=exc.status,
                )
            else:  # 服务端意外错误不泄露堆栈
                self._send_json({"error": "internal_error", "message": str(exc)}, 500)

        # ---- 路由 -----------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                q = parse_qs(parsed.query)
                if path == "/":
                    self._send_html(render_dashboard(svc))
                elif path == "/api/health":
                    self._send_json({"ok": True, "stats": svc.stats()})
                elif path == "/api/public/index":
                    self._send_json(svc.public_index())
                elif path.startswith("/api/public/manuscripts/"):
                    ms_id = path.rsplit("/", 1)[-1]
                    self._send_json(svc.public_manuscript(ms_id))
                elif path.startswith("/api/public/pages/"):
                    pid = path.rsplit("/", 1)[-1]
                    self._send_json(svc.public_page(pid))
                elif path == "/api/public/annotations":
                    ms_id = q.get("ms_id", [None])[0]
                    self._send_json({"annotations": svc.public_annotations(ms_id)})
                elif path.startswith("/img/"):
                    code = path[len("/img/"):]
                    if code.endswith(".png"):
                        code = code[: -len(".png")]
                    data = svc.get_image_bytes(code)
                    if data is None:
                        self._send_json({"error": "image_code_not_found"}, 404)
                    else:
                        self._send_bytes(data, "image/png")
                elif path.startswith("/page/"):
                    pid = path[len("/page/"):]
                    body, status = render_public_page(svc, pid)
                    self._send_html(body, status)
                elif path.startswith("/api/preservation/borrows/"):
                    bid = path.rsplit("/", 1)[-1]
                    self._send_json(svc.get_borrow(bid))
                elif path.startswith("/api/preservation/pages/"):
                    pid = path.rsplit("/", 1)[-1]
                    self._send_json(svc.preservation_page(pid))
                elif path == "/api/preservation/decisions":
                    self._send_json({"decisions": svc.list_decisions(
                        borrow_id=q.get("borrow", [None])[0],
                        outcome=q.get("outcome", [None])[0])})
                elif path == "/api/audit":
                    self._send_json({"events": svc.list_audit(
                        limit=int(q.get("limit", ["100"])[0]),
                        kind=q.get("kind", [None])[0])})
                else:
                    self._send_json({"error": "not_found", "path": path}, 404)
            except Exception as exc:  # noqa: BLE001
                self._handle_error(exc)

        def do_POST(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/")
                q = parse_qs(parsed.query)
                if path == "/api/internal/ingest":
                    borrow_id = q.get("borrow_id", [""])[0]
                    if not borrow_id:
                        raise RPError("缺少 query 参数 borrow_id")
                    raw = self._read_body()
                    result = svc.ingest_annotation(
                        borrow_id, raw,
                        arrived_at=q.get("arrived_at", [None])[0],
                        channel=q.get("channel", ["http-return"])[0],
                        publish=q.get("publish", ["0"])[0] in ("1", "true", "yes"),
                    )
                    self._send_json(result, 201)
                elif path == "/api/internal/borrows":
                    d = self._read_json()
                    self._send_json(svc.create_borrow(
                        d["ms_id"], d["borrower"], d.get("borrow_id"),
                        at=d.get("at")), 201)
                elif path == "/api/internal/receipts":
                    d = self._read_json()
                    self._send_json(svc.record_receipt(
                        d["borrow_id"], d["page_id"],
                        edition_id=d.get("edition_id"),
                        ordinal=d.get("ordinal"), label=d.get("label"),
                        received_at=d.get("received_at"),
                        evidence=d.get("evidence")), 201)
                elif path == "/api/internal/editions":
                    d = self._read_json()
                    self._send_json(svc.release_edition(
                        d["ms_id"], d["version"], d.get("pages", []),
                        note=d.get("note"), released_at=d.get("released_at")), 201)
                elif path == "/api/internal/withdraw-manuscript":
                    d = self._read_json()
                    self._send_json(svc.withdraw_manuscript(
                        d["ms_id"], d.get("reason", ""), at=d.get("at")))
                elif path == "/api/internal/withdraw-page":
                    d = self._read_json()
                    self._send_json(svc.withdraw_page(
                        d["page_id"], d.get("reason", ""), at=d.get("at")))
                elif path == "/api/internal/publish":
                    d = self._read_json()
                    self._send_json(svc.publish_annotation(
                        d["annotation_id"], at=d.get("at")))
                else:
                    self._send_json({"error": "not_found", "path": path}, 404)
            except Exception as exc:  # noqa: BLE001
                self._handle_error(exc)

    return Handler
