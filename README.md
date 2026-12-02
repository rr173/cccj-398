# 阅点 · 手稿借阅与离线批注证据服务

学校阅点把手稿逐页扫描，供多位研究员临时借阅。本仓库实现一套**可重启、可复核**的
借阅/批注证据服务，把题目中的承诺落成数据库约束与服务端判定：

- 借阅编号可以读取**固定版次**材料、对某页固定位置提交批注；页序/命名未来可纠正。
- 手稿撤回后**不再允许新借阅原稿**；已有有效借阅可转入**保全研修**，事先实际接收的页
  凭交接凭证长久核对。
- 不同手稿可能有扫描内容完全相同的页（小图代号相同）。
- 只有离线批注、却拿不出“确实收到过那一页”的证据时，**不能**凭相同内容、较新页序或
  他人借阅推断它可以公开。
- 服务只使用**本地小图片代号**（内容寻址 PNG 代号）与**归一化形状数据**，不依赖真实大图。
- 支持：撤稿前批注晚到、页序修订后的原借阅回查、公开版发新时同步改引用；
  但公开读者无法沿公共批注回读撤回页。

零第三方依赖，仅需 Python ≥ 3.10（开发环境 3.11.2 + SQLite 3.40）。

## 一分钟验证

```bash
# 端到端情景：甲（实际收到第3页）vs 乙（只有借阅号），45 项断言 + 重启复核
python3 -m reading_point.cli demo

# 单元/集成测试（12 个用例，含 HTTP 边界与子进程 CLI）
python3 -m unittest discover -s tests -v

# 对演示库做不变量完整性校验（重启后同样可跑）
python3 -m reading_point.cli verify --db data/demo.db

# 启动本地 HTTP 服务（默认 127.0.0.1:8000，含公开索引页面）
python3 -m reading_point.cli serve --db data/demo.db --port 8000
```

也可以用 `scripts/run_demo.sh`、`scripts/run_tests.sh`。

演示会重建 `data/demo.db`（每次运行先删库），并在结尾**关闭连接后重新打开同一文件**
模拟进程重启，复核原页、凭证、原判定与公开边界。

## 题目 A/B 场景的实际结果（演示输出摘要）

甲、乙借阅同一本 M1：甲有第 3 页的实际交接凭证（`receipts`），乙只被分配借阅号。
M1 撤回、甲的借阅转入保全研修之后，两份**字节完全一致**的离线批注
（`examples/ann_page3.json`，`raw_sha256` 相同、`submission_id` 不同）分别交回：

| 交回通道 | 证据匹配 | 判定 | 落点 |
| --- | --- | --- | --- |
| `B-JIA-0001`（甲，有 pg_m1_p3 凭证） | 本借阅 receipt + 代号 + v1 原序 3/原名「第三页」一致 | `attached / receipt_verified`，`late_after_withdrawal=1` | 保全原页 `pg_m1_p3`（M1 现行 v2 中为第 1 页） |
| `B-YI-0002`（乙，零 receipt） | 本借阅名下无该代号接收凭证 | `rejected / no_receipt_for_page` | 不挂页，原判定永久留痕 |

随后：

- 撤回后新建 M1 借阅 → `ManuscriptWithdrawn`（HTTP 409）。
- 甲的批注尝试发布公共引用 → `PageNotPublic`（HTTP 404 语义），审计
  `annotation.publish_denied`。
- 公开索引 `/` 与 `/api/public/index` 只出现 M2/M3/M4；`GET /api/public/pages/pg_m1_p3`
  返回 **404**；公共批注流只剩 M3 丙那条（引用已同步到 v2 新序第 3 页）。
- 跨手稿同内容页：M2 的 `pg_m2_dup` 与 M1 的 `pg_m1_p3` 小图代号完全相同；
  丁凭 M2 自己的 receipt 挂到 `pg_m2_dup`，只有 M2 借阅号的戊仍被拒绝——
  内容代号从不跨借阅、跨手稿授权。
- 重启后甲的 `attached`、乙的 `rejected` 判定、原始批注字节、快照与新映射全部可查，
  `verify_integrity()` 无冲突。

## 领域模型与关键不变量

```
manuscripts 手稿（status: public/withdrawn）
├─ pages 扫描页实例
│   ├─ page_id      稳定身份，页序/改名/发新版都不变
│   ├─ image_code   本地小图内容代号 img_<sha256(png)[:16]>
│   │               （扫描字节相同 → 代号相同，可跨手稿碰撞）
│   └─ withdrawn_at 可选的单页撤回
├─ editions 版次（v1 固定版 / v2 校订…，同一手稿至多一个 current）
│   └─ edition_pages(edition_id, ordinal, page_id, label)  页序+命名快照
├─ borrows 借阅编号（issued/active/transferred/closed）   ← 编号本身不是收页证据
│   └─ receipts 实际收页凭证（borrow_id, page_id, image_code,
│                 edition_id, ordinal_at_receipt, label_at_receipt,
│                 received_at, evidence）                  ← 唯一证据
├─ inbound_submissions 离线批注原始字节（BLOB + sha256，逐字节留存）
├─ annotations 解析后的形状/文本/页引用 + state
├─ decisions 每次入库的原判定（只追加：attached/rejected/quarantined + reason）
├─ public_refs 公共引用投影（annotation_id → 现行版次定位，active/suspended）
└─ audit_events 撤回/发版/收页/转保全/发布/判定审计
```

**四条判定铁律（代码集中在 `reading_point/service.py`）：**

1. **凭证优先**：批注挂接只在 `receipts WHERE borrow_id=? AND image_code=?` 中匹配；
   借阅号存在、批注内容相同、别的手稿/别人有同代号页，都不进入证据链。
2. **稳定页身份 + 快照定位**：receipt 同时冻结收页时的版次、原序、原名；
   修订只新增 edition 映射，不改旧快照。位置线索冲突或同码多页无法唯一确定时，
   判 `quarantined` 转人工保全复核，绝不猜测挂接。
3. **判定不可变、原始包可取证**：每份提交保存原始字节与 sha256，
   并追加一条带规则版本 `rp-evidence-rules/1.0` 的 decision；重启即可回查。
4. **公开/保全双域隔离**：挂接只意味着进入保全证据链；公共引用是独立投影。
   发布时实时校验页可见性；撤回手稿/单页或新版次漏掉某页时，引用在事务内
   `suspended`；所有公开读查询再做一次实时过滤（纵深防御），公共 DTO 不含
   借阅号、receipt、内部判定。

## 四项需求如何落地

### 1. 撤稿前批注晚到

入库不看“到达时间是否在撤回后”来决定能否挂接，只看 receipt 证据是否存在；
判定中计算 `late_after_withdrawal`（批注 `created_at < withdrawn_at ≤ arrived_at`）。
演示中甲的批注创作于 2026-09-18、M1 于 2026-09-20 撤回、批注 2026-09-22 才交回，
仍正确挂到保全原页并留下晚到标记。

### 2. 页序修订后的原借阅回查

`LibraryService.get_borrow(borrow_id)` 返回：

- 每条 receipt 的 `snapshot`（旧版次版本号、原 ordinal、原 label、交接证据、时间）；
- 同一稳定 `page_id` 在现行版次中的 `current_reference`（新 ordinal/label/version）；
- 该借阅全部提交、批注与判定计数。

演示中甲收的是 v1 第 3 页「第三页」；M1 v2 校订后该页成为第 1 页
「第一页（校订新序·原第三页）」，两个定位并存且都可查。

### 3. 公开版发新时同步改引用

`release_edition(...)` 在一个事务内：旧 current 置 `superseded` → 写入新版次与映射 →
调用 `_sync_public_refs_conn` 把该手稿所有 `public_refs` 重映射到新 ordinal/label
（更新同一引用行并记录 `from/to` 变更），新版不再包含的页引用置 `suspended`。
演示中 M3 v1 的公共批注位于第 2 页「第二页」，发布 v2（`[q3, q1, q2]` 且改名）后
同一批注的公共定位事务性变为第 3 页「第二页（修订命名：水经注·卷二）」。

### 4. 公开读者不能沿公共批注回读撤回页

- 公开索引只列 `manuscripts.status='public'` 且页未 `withdrawn_at` 且属于现行版次的页；
- `public_page()` 对不可见页抛 `PageNotPublic`，HTTP 统一映射 **404**（不确认存在性）；
- `public_annotations()` 的 SQL 同时要求 `public_refs.state='active'`、
  版次 `current`、手稿公开、页未撤回、且映射存在；
- 撤回操作与发版同步会主动挂起引用；`verify_integrity()` 还会检查
  “active 引用是否指向非公开页 / 定位是否与现行映射一致 / 撤回后是否产生新借阅”等。

保全通道（`preservation_borrow`、`preservation_page`、`/api/preservation/*`）
不受公开边界限制，供保全研修凭证据核对。

## HTTP API（`python3 -m reading_point.cli serve`）

公开（访客）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 中文公开索引页面（索引 + 公共批注 + 小图缩略图） |
| GET | `/api/health` | 健康与计数 |
| GET | `/api/public/index` | 公开手稿/版次/页索引 |
| GET | `/api/public/manuscripts/{ms_id}` | 单手稿公开索引（撤回 → 404） |
| GET | `/api/public/pages/{page_id}` | 公开页定位（撤回 → 404） |
| GET | `/api/public/annotations?ms_id=` | 公共批注流（引用为现行定位） |
| GET | `/img/{image_code}.png` | 本地小图片代号图 |
| GET | `/page/{page_id}` | 公开页 HTML（撤回显示 404 页） |

操作台 / 保全（建议仅本机或加网关鉴权）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/internal/ingest?borrow_id=...` | 原始批注字节入库判定（body 即离线文件字节） |
| POST | `/api/internal/borrows` | 分配借阅号（撤回手稿 → 409） |
| POST | `/api/internal/receipts` | 登记实际收页凭证 |
| POST | `/api/internal/editions` | 发布新版次并同步引用 |
| POST | `/api/internal/withdraw-manuscript` / `withdraw-page` | 撤回并挂起公共引用 |
| POST | `/api/internal/publish` | 发布已挂接批注（目标不公开 → 404/审计拒绝） |
| GET | `/api/preservation/borrows/{borrow_id}` | 原借阅完整回查 |
| GET | `/api/preservation/pages/{page_id}` | 原页证据档案 |
| GET | `/api/preservation/decisions?borrow=&outcome=` | 原判定查询 |
| GET | `/api/audit?kind=&limit=` | 审计事件 |

### 用 curl 复现 A/B 交回

```bash
python3 -m reading_point.cli serve --db data/demo.db --port 8000 &
# 同一份字节一致的离线包，分别走甲、乙的借阅通道
curl -s -X POST 'http://127.0.0.1:8000/api/internal/ingest?borrow_id=B-JIA-0001' \
  --data-binary @examples/ann_page3.json | python3 -m json.tool | grep -E 'outcome|reason_code|resolved_page'
curl -s -X POST 'http://127.0.0.1:8000/api/internal/ingest?borrow_id=B-YI-0002' \
  --data-binary @examples/ann_page3.json | python3 -m json.tool | grep -E 'outcome|reason_code'
```

## 命令行速查

```bash
# 手工搭建一个库（也可直接用 demo 生成的 data/demo.db）
python3 -m reading_point.cli init --db data/rp.db
python3 -m reading_point.cli ms-create M1 '某手稿' --db data/rp.db
python3 -m reading_point.cli page-add M1 pg-1 --seed my-scan-1 --db data/rp.db
python3 -m reading_point.cli edition-release M1 v1 \
  --pages-json '[{"page_id":"pg-1","ordinal":1,"label":"第一页"}]' --db data/rp.db
python3 -m reading_point.cli borrow-create M1 甲 B-JIA --db data/rp.db
python3 -m reading_point.cli receipt-add B-JIA pg-1 --edition-id <ed-id> \
  --ordinal 1 --label 第一页 --evidence 交接单-001 --db data/rp.db
python3 -m reading_point.cli annotate-submit B-JIA --file examples/ann_page3.json --db data/rp.db
python3 -m reading_point.cli borrow-show B-JIA --db data/rp.db
python3 -m reading_point.cli public-annotations --db data/rp.db
python3 -m reading_point.cli verify --db data/rp.db
```

## 代码结构

```
reading_point/
├── db.py        # SQLite schema、连接与事务（重启即事实来源）
├── images.py    # 确定性 16x16 小 PNG 与内容代号 ImageStore
├── shapes.py    # 批注形状（point/rect/line/polygon）归一化校验
├── errors.py    # 领域错误与 HTTP 状态映射
├── service.py   # 全部领域规则：凭证匹配/判定/版次同步/公开边界/完整性校验
├── api.py       # 标准库 ThreadingHTTPServer JSON + 公开 HTML
├── cli.py       # argparse 命令行
└── demo.py      # 甲/乙全情景 + 45 项检查 + 重启复核
tests/test_reading_point.py  # 12 个 unittest（含 HTTP 与子进程 CLI）
examples/        # 两份离线批注样例（ann_page3.json 即甲乙字节一致的那份）
scripts/         # run_demo.sh / run_tests.sh
data/            # 运行生成的 demo.db 与 images/（已 gitignore）
```

## 存储与重启

- 不要求特定存储；本实现选择 SQLite 单文件（`data/demo.db` 或 `--db` 指定路径），
  原始批注字节存 BLOB，小图存 `data/images/<code>.png`（内容寻址，可随时由 seed 重建）。
- 所有判定、凭证、映射、审计均已提交落盘；重启进程后用同一路径构造
  `LibraryService(path)` 即可完整回查。`cli verify` / `svc.verify_integrity()`
  会交叉校验证据链与公开引用一致性。
- 若要换存储（Postgres/事件日志/对象存储），只需保持 `service.py` 中
  表结构对应的仓储语义：**receipt 不可被批注内容替代、decision 只追加、
  edition 映射保留历史、public_refs 随版次事务同步**，领域判定函数可原样复用。

## 设计取舍说明

- **为什么内容代号相同不能直接挂接？** 代号只证明“批注针对的图像字节”，
  不证明“该借阅号的持有人实际拿到过这一页”；且代号可跨手稿碰撞。
  挂接授权来自借阅名下的交接凭证，匹配域严格限定在 `borrow_id`。
- **为什么撤回页对公开 API 返回 404 而不是 403？** 避免通过状态码/差异
  探测撤回页 ID 的存在性；保全通道另有鉴权/内网边界。
- **为什么甲的批注不默认公开？** 挂接是证据归属判定，公开是独立的发布动作；
  撤回页上的批注发布直接被拒。即使已发布，撤回/掉版也会立即挂起引用并被
  公开查询过滤，保证“沿公共批注回读撤回页”在数据与查询两层都不成立。
