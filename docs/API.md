# 接口约定（v0.12.3）

前后端之间唯一的约定。规则见 [AGENTS.md](../AGENTS.md)：**改接口的提交必须同时改这份文档**。

> 初稿由 `app.py` 的 `Handler._do_get` / `do_POST` 路由整理而来。请求参数已逐项对过代码；返回字段已按当前实现补全。

## 通用规则

### 地址与访问

- 服务地址 `http://127.0.0.1:<端口>/`，默认 8765，被占用时自动往后找，实际端口见 `GET /api/lan` 的 `port`
- 非本机访问要先开启「手机访问」，否则一律 403 `手机访问未开启`
- 标 **本机** 的接口只允许本机调用，其他设备返回 403 `该功能只允许在本机使用`（见 `app.py` 的 `LOCAL_ONLY_GET` / `LOCAL_ONLY_POST`）
- 校验 Host / Origin，不通过返回 403 `请求来源不受信任，已拒绝`

### 写请求（POST）

- 请求体 `Content-Type: application/json`，上限 2MB；否则 415 / 413
  - 例外：`/api/db/preview`、`/api/db/restore` 的请求体是 `.db` 文件原始字节，上限 100MB
  - 例外：`/api/ocr/recognize` 的请求体是截图原始字节，允许 `image/png`、`image/jpeg`、`image/bmp`、`application/octet-stream`，上限 20MB
- 请求头带 `X-CSRF-Token`，值取自 `GET /api/state` 的 `csrf_token`。每次服务重启都会变，失效返回 403，前端应提示刷新页面
  - 例外：`/api/page/*` 不校验 token
- 正在恢复数据库时，除 `/api/page/ping`、`/api/page/closed` 外都返回 503

### 返回格式

- 一律 JSON：成功 `{"ok": true, ...}`，失败 `{"ok": false, "error": "给用户看的中文说明"}`
- **业务失败多数仍是 HTTP 200**，前端必须看 `ok` 字段，不能只看状态码
- 参数校验失败时带 `"invalid": true`，HTTP 400
- 未知接口 404；服务内部异常 500，`error` 以「处理失败：」开头，详情写进 `data\error.log`
- 写成功后，这些接口会自动打快照：`/api/stock`、`/api/stock/take`、`/api/stock/move`、`/api/stock/update`、`/api/stock/delete`、`/api/undo`、`/api/alias`、`/api/alias/delete`、`/api/cost`、`/api/ocr/commit`、`/api/ocr/retainers`（返回 `unchanged: true` 或 `deduplicated: true` 时不打）

### 数量

- 数量一律是整数总数，组和格只在前端显示时换算
- 上限见后端 `MAX_ITEM_QTY`，超限或小数、负数返回 `invalid: true`

## GET 接口

查询参数都是字符串，缺省为空。

### 基础

| 接口 | 参数 | 返回要点 | 备注 |
|---|---|---|---|
| `/api/state` | — | 页面初始化状态；完整字段见下方「`/api/state` 返回字段」 | 页面加载时先调 |
| `/api/characters` | — | `characters: [...]` | |
| `/api/diag` | — | 物品表条数、名称解析样例、图标缓存数 | 排查用 |
| `/api/lan` | — | `enabled`、`addresses`、`listening`、`port` | **本机** |
| `/api/data-dir` | — | `dir`、`db`、`db_exists`、`db_size`、`sidecars` | **本机** |

#### `/api/state` 返回字段

| 字段 | 类型 / 说明 |
|---|---|
| `ok` | `true` |
| `local` | `bool`：请求来自本机为 `true`。**只给前端隐藏按钮用**，服务端权限仍以 `LOCAL_ONLY_GET/POST` 为准 |
| `version` | 当前版本号 |
| `csrf_token` | 写请求要带的 `X-CSRF-Token`；每次启动重新生成 |
| `character_count` | 角色数 |
| `stock_rows` | 正常库存行数（不含未确认） |
| `total_qty` | 正常库存总数量 |
| `has_demo` | 是否有示例数据 |
| `items_loaded` | 已加载物品数 |
| `items_error` | 物品表错误（无为空串） |
| `items_file` | 物品表路径 |
| `stale_days` | 超过多少天标黄 |
| `locations` | 默认位置列表 |
| `data_dir` | 数据目录路径 |
| `db_size` | 数据库文件字节数 |
| `snapshot_count` | 快照数量 |
| `recovered_hint` | 启动时库不存在但手上有快照 |
| `db_created_new` | 本次启动新建了空库 |
| `retainer_max` | `{character_id: 最大雇员编号}`，用于生成雇员下拉 |
| `pending_rows` | 未确认库存行数 |
| `pending_qty` | 未确认库存总数量 |

### 库存与搜索

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/search` | `q`、`account`、`character`、`location`、`hq`、`limit_items`（整数，0 用默认 40，最大 200） | 分层搜索结果；完整字段见下方「`/api/search` 返回字段」 |
| `/api/stock/lookup` | `character_id`、`location`（缺省「背包」）、`item_name`、`hq` | `found`、`stock_id`、`qty`、`hq`、`stack`、`updated_at`、`item{id, name, matched}`；`matched` 为 `exact` / `alias` / `unbound` |
| `/api/stock/export` | — | `count`、`csv`（表头 `material,item_id,character,world,account,location,hq,qty,groups,slots,updated_at`）、`text`（制表符分隔，可直接粘贴） |
| `/api/stock/safety-lines` | — | `scope`、`lines[]`、`low_count`、`unresolved`；每行含 `item_id`、`name`、`min_qty`、`current_qty`、`short_qty`、`status`（`ok` / `low` / `empty`）、`updated_at` |
| `/api/pending` | — | `summary{rows, qty}`、`items[]`；每项含 `item_name`、`item_id`、`hq`、`total`、`rows[]`；`rows` 每行含 `stock_id`、`character_id`、`character`、`world`、`qty`、`location`（固定「未确认」）、`origin`、`updated_at`、`age_text`、`pending_since`、`moved_text` |
| `/api/unmapped` | — | `items`：未收录的材料 |
| `/api/reconcile` | — | `checked`、`issues[]`；每条含 `type`（`ledger_only` 只有流水没有库存 / `stock_only` 只有库存没有流水 / `qty_diff` 两边都有但数量不一致）、`character`、`world`、`item_name`、`item_id`、`location`、`hq_any`、`stock_qty`、`ledger_qty`、`diff` |

#### `/api/search` 返回字段

| 字段 | 说明 |
|---|---|
| `ok` | `true` |
| `query` | 原搜索词 |
| `total_rows` | 命中库存行数（截断前） |
| `total_items` | 命中材料种数（截断前） |
| `truncated` | 材料种数是否被 `limit_items` 截断 |
| `items[]` | 材料，按匹配度、总量排序 |
| `characters[]` | 角色维度命中：`id`、`name`、`world`、`account`、`kinds`（材料种数）、`total`（总数量） |
| `suggestions[]` | 无库存时的联想：`id`、`name`、`icon`、`score`、`stack`、`can_be_hq`、`matched_alias`、`aliases[]` |
| `hint` | 空结果原因：`no_stock`（物品库有、库存没有）/ `no_item`（物品库也没有）/ 空串 |
| `stats` | 同 `/api/state` 的完整字段（**不含 `local`**） |

`items[]` 每项：

| 字段 | 说明 |
|---|---|
| `name`、`item_id`、`icon`、`stack`、`hq` | 材料基本信息；`hq` 为 0/1 |
| `total` | 该材料总量 |
| `holders[]` | 持有行，按数量降序 |
| `aliases` | 备注名，最多 4 个 |
| `purchase_count` | 采购批次数 |
| `avg_cost` | 加权均价 |
| `spent` | `total × avg_cost`，四舍五入 2 位 |
| `match_score` | 匹配分；无搜索词为 0，仅靠角色/位置命中为 300 |
| `matched_alias` | 命中的备注名，没有为空串 |

`holders[]` 每项：`stock_id`、`character_id`、`character`、`account`、`world`、`location`、`qty`、`hq`、`age_days`、`age_text`、`stale`。

### 物品与名字

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/item_search` | `q` | `items`：最多 8 条联想 |
| `/api/item_search_en` | `q` | `items`：XIVAPI 英文名结果 |
| `/api/item_by_id` | `id` | 物品信息；缺 `id` 返回 400 |
| `/api/icons` | `ids`（逗号分隔） | `icons` |
| `/api/aliases` | — | `aliases: [{alias, item_id, item_name, created_at}]` |

### 流水与审计

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/ledger` | `limit`（缺省 20） | `rows` |
| `/api/audit` | `from`、`to`、`check`、`character`、`account`；旧参数 `only_checked=1` 等于 `check=1` | `items[]`（`name`、`item_id`、`stack`、`added`、`took`、`adjusted`、`cleared`、`net`、`characters[]`）、`totals`（同五项 + `kinds`）、`ops`、`void_count`；日期格式错误返回 `ok:false` |
| `/api/audit/export` | 同 `/api/audit` | `text`（可直接复制）、`csv`（表头 `material,added,took,adjusted,cleared,net,characters`） |

### 部队

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/fc` | — | `fcs`、`orphan` |
| `/api/fc/stock` | `fc_id` | `items[]`（`item_name`、`item_id`、`hq`、`total`、`name`、`qty`、`rows[]`；`rows` 含 `stock_id`、`character`、`world`、`location`、`qty`、`updated_at`）、`rows`、`qty`、`total_qty` |
| `/api/fc/conflicts` | `fc_id` | `conflicts[]`（`item_name`、`item_id`、`hq`、`entries[]`/`rows[]`、`suggested_qty`/`suggested`、`suggested_from`）、`groups`（同 `conflicts`）、`count` |

### 成本

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/cost/overview` | — | 全量库存成本：`total_value`（库存数量 × 加权均价）、`items_total`、`items_with_cost`、`items_without_cost`、`basis`、`generated_at`。不受搜索 40/200 截断影响 |
| `/api/purchase` | `item_name`（必填）、`hq` | `item_name`、`hq`、`count`、`avg_cost`、`total_qty`、`total_cost`、`rows`。`purchases`、`batches` 与 `rows` 内容相同，是旧名，新代码用 `rows` |

### 配方、NPC、市场

| 接口 | 参数 | 返回要点 |
|---|---|---|
| `/api/recipe/meta` | — | `version`、`recipes`（配方条数）、`items`（有配方的物品数） |
| `/api/recipe/lists` | — | `lists[]`：`name`、`revision`、`updated_at`、`updated_by`；只返回元数据，含 `__working__` |
| `/api/recipe/list` | `name` | `name`、`revision`、`payload`；不存在返回 `{ok:false,error:"没有这个清单"}` |
| `/api/npc/meta` | — | `version`、`items`（NPC 商店物品数） |
| `/api/npc/shop` | `ids` 或 `id`（逗号分隔，最多 100） | `version`、`items`：`{item_id: {price, shops[], quest_required[], achievement_required[], state_required[]}}`；没有数据的物品不出现。数据未就绪返回 `ok:false` |
| `/api/market/regions` | — | `regions`：国服四个大区 |
| `/api/market/worlds` | `dc`（缺省「豆豆柴」） | `dc`、`worlds` |
| `/api/market/price` | `ids` 或 `id`（逗号分隔，最多 100）、`region`（缺省用默认服务器） | `prices`、`requested`、`returned`、`truncated`、`cached`；失败时 `ok:false`、`error`、`failed_items`。缓存 5 分钟 |

### 快照

| 接口 | 参数 | 返回要点 | 备注 |
|---|---|---|---|
| `/api/snapshots` | — | `snapshots`、`keep` | |
| `/api/snapshot/preview` | `name` | `name`、`items[]`（`name`、`item_id`、`hq`、`total`、`stack`、`holders[]`）、`ledger_count`；`holders` 含 `character`、`world`、`location`、`qty` | |
| `/api/snapshot/download` | `name` | **二进制文件**，不是 JSON；找不到 404 | **本机** |

### 截图录入（本地 OCR）

| 接口 | 参数 | 返回要点 | 备注 |
|---|---|---|---|
| `/api/ocr/status` | — | `ok:true`、`available`、`helper_found`、`zh_hans_ready`、`languages[]`、`version`、`message`（不可用时说明原因与排查步骤） | **本机** |
| `/api/ocr/retainers` | `character_id`（正整数，必填） | `character_id`、`character{id, account, name, world}`、`retainers[{game_name, location, sort_order, updated_at}]`、`slots`（`["雇员1", …, "雇员10"]`）；缺或非法 `character_id` 返回 HTTP 400 `invalid:true`，角色不存在返回 `{ok:false, error:"角色不存在"}` | **本机** |

## POST 接口

字段名后的 `?` 表示可选。返回要点只列前端常用的，标「快照」的接口写成功后自动打快照。

### 页面心跳（不校验 CSRF）

| 接口 | 请求体 | 返回 |
|---|---|---|
| `/api/page/open` | `sid` | `ok` |
| `/api/page/ping` | `sid`、`visible?`（缺省 true） | `live` |
| `/api/page/closed` | `sid` | `ok` |
| `/api/exit` | — | `ok`；**本机**，非本机、恢复中会拒绝 |

### 库存

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/stock` | `character_id`、`item_name`、`location?`（缺省「背包」）、`qty`、`hq?`、`mode?`（`set` 覆盖 / `add` 累加，缺省 `set`）、`unit_price?`、`allow_unbound?` | 记一笔。返回 `qty_after`、`total`、`unbound`、`unchanged` 等。快照 |
| `/api/stock/update` | `id`、`qty`、`character_id`、`location?`、`item_name`、`hq?` | 改一行（同时改位置即搬货）。快照 |
| `/api/stock/take` | `id`、`qty`、`note?` | 取出。快照 |
| `/api/stock/move` | `id`、`qty`、`character_id`、`location?` | 搬货，源和目标同时成功。快照 |
| `/api/stock/delete` | `id` | 删一行。快照 |
| `/api/stock/batch` | `character_id`、`text`、`location?`、`mode?` | 批量粘贴，最多 500 行 |
| `/api/stock/import/preview` | `text`（CSV 全文） | 只预览不写库：`total`、`will_add`、`will_update`、`skipped`、`new_characters`、`rows`；`ambiguous[]` 每项含 `line`、`character`、`world`、`candidates[]{account, character_id, qty}` |
| `/api/stock/import/apply` | `text`、`mode?`（`overwrite` / `append`，缺省 `overwrite`） | 导入前自动打快照。存在 `ambiguous` 时整批中止：`{ok:false, error, ambiguous}`，不写库 |
| `/api/stock/safety-line` | `item_id`、`min_qty` | 设安全线 |
| `/api/stock/safety-line/delete` | `item_id` | 删安全线 |
| `/api/location/delete` | `character_id`、`location` | 清空一个位置，库存转入未确认 |
| `/api/pending/move` | `stock_id`、`character_id`、`location?` | 未确认库存转移 |
| `/api/pending/drop` | `stock_id`、`note?` | 未确认库存丢弃 |
| `/api/undo` | — | 撤销最近一条库存操作。快照。失败时带 `code`：`none`（没有可撤销/已撤销）、`voided`（最新一条已标异常）、`unsupported_move`（搬移/改位置不能单条撤销）、`unsupported_op`（未确认/部队类操作挡在前面）、`crossed_ops`（该格已被后续操作改动） |

### 角色、部队、名字

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/character` | `account`、`name`、`world` | 新建角色 |
| `/api/clear_demo` | — | 删除示例数据，返回 `removed` |
| `/api/fc` | `name`、`world`、`id?`（有则修改） | 建或改部队 |
| `/api/fc/adopt` | — | 收编无主的部队柜记录 |
| `/api/character/fc` | `character_id`、`fc_id` | 角色加入部队 |
| `/api/fc/merge/apply` | `fc_id`、`items: [{item_name, hq, qty, keep_stock_id?}]` | 归并部队柜，`qty` 为用户确认后的总数，`keep_stock_id` 缺省保留第一行；返回 `merged`（成功条数）、`snapshot`。每行 `qty` 超过上限时跳过 |
| `/api/fc/delete` | `id`、`mode?`（`void` 库存作废并留流水 / `empty` 已搬空直接解散；缺省及其他值都按 `void`） | 解散部队 |
| `/api/alias` | `alias`、`item_id` | 加备注名。快照 |
| `/api/alias/delete` | `alias` | 删备注名。快照 |

### 流水

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/ledger/note` | `id`、`note` | 改流水备注 |
| `/api/ledger/void` | `id`、`void`、`note?` | 标记 / 取消异常 |
| `/api/ledger/check` | `id`、`checked` | 勾选已核对 |
| `/api/ledger/check_batch` | `ids: [...]`、`checked` | 批量勾选 |

### 成本

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/cost` | `item_name`、`hq`、`unit_price` | 给没有批次的旧库存设基线单价。快照 |
| `/api/purchase/delete` | `id` | 删一个采购批次 |

### 快照

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/snapshot/create` | `note?` | 手动打快照。手机也能调用；恢复、删除快照见下面「本机专用」 |

### 配方与市场

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/recipe/expand` | `targets: [{item_id, quantity}]`（旧写法：顶层 `item_id`、`quantity`）、`stock?`（使用库存）、`overrides?`、`with_alternatives?`、`target_stock?`（缺省 true，成品本身也抵扣库存） | 展开配方。数量非法（小数、字符串、≤0、>9,999,999）返回 HTTP 400：`{ok:false, invalid:true, error:"数量必须是 1–9999999 的整数"}`。`unresolvable_items[]` 每项含 `item_id`、`name`、`reason` |
| `/api/recipe/list/save` | `name`、`base_revision`、`payload`、`updated_by?` | 新建用 `base_revision:0`；成功返回 `{ok,name,revision}`。版本不符 HTTP 409 `{ok:false, conflict:true, error, name, revision, updated_at, payload}`，不静默覆盖 |
| `/api/recipe/list/delete` | `name`、`base_revision?` | 幂等；`__working__` 不可删除；传了且版本不符返回 HTTP 409（同上） |
| `/api/market/buy-plan` | `region?`、`hq?`、`items: [...]` | 按挂单逐档算买齐成本。返回 `status`（`ok` / `partial` / `failed`）、`failed_items`、`coverage`（`items`、`priced`、`short_items`、`failed_items`、`listings_truncated`、`truncated_items`）、`freshness`（`oldest_upload`、`newest_upload`）、`price_kind`、`tax_note`、`cached`、`error`。全部批次失败时 `ok:false, status:"failed"`；部分失败 `ok:true, status:"partial"`；`items`、`unresolved` 每行带 `name` |

#### `/api/recipe/expand` 请求与返回结构

请求：

- `targets: [{item_id, quantity, hq?}]`（旧写法：顶层 `item_id`、`quantity`）。`hq` 为布尔，缺省 `false`；请求 HQ 但物品没有 HQ 版本时按 NQ 计算，并在返回里保留 `hq_requested:true`。
- `stock?`：使用库存抵扣；`overrides?`：`{ "<item_id>": "buy" | "craft" }` 或 `{ "<item_id>": {source: "buy"|"craft"} }`；`with_alternatives?`：预留；`target_stock?`：缺省 `true`，目标成品本身也抵扣库存。
- 数量非法（小数、字符串、≤0、>9,999,999，或同一目标合并后超限）返回 HTTP 400：`{ok:false, invalid:true, error:"数量必须是 1–9999999 的整数"}`。

成功返回：

```json
{
  "ok": true,
  "data_version": "…",
  "targets": [],
  "intermediate": [],
  "base": [],
  "summary": {},
  "unresolvable_items": []
}
```

`targets[]` 每项：

| 字段 | 说明 |
|---|---|
| `item_id`、`name`、`quantity` | 目标物品与请求数量 |
| `hq` | 实际按 HQ 计算为 `true`；物品不能 HQ 时为 `false` |
| `hq_requested` | 请求里是否要过 HQ |
| `can_be_hq` | `1` 有 HQ / `0` 无 / `-1` 物品表未知 |
| `need` | 合并后的总需求 |
| `from_stock`、`from_stock_nq` | 库存抵扣数；`from_stock_nq` 是 HQ 目标额外提示的 NQ 可用量 |
| `to_craft`、`craft_count`、`per_batch`、`produced`、`surplus` | 需自制数、批数、每批产量、总产出、结余；无配方时为 `0` / `null` |
| `where` | 实际抵扣的库存明细：`character`、`world`、`location`、`qty`、`hq` |

`intermediate[]` 与 `base[]` 每项：

| 字段 | 说明 |
|---|---|
| `item_id`、`name`、`depth` | 物品、层级 |
| `need`、`from_stock` | 总需求、库存抵扣 |
| `source` | `craft` 自制 / `buy` 购买 / `gather` 采集 |
| `to_craft`、`craft_count`、`per_batch`、`produced`、`surplus` | 自制节点字段；非自制为 `0` / `null` |
| `to_buy` | `source=buy` 时需购买数 |
| `to_get` | `base[]` 采集节点还差的数量 |
| `where` | 库存抵扣明细，字段同 `targets[].where` |
| `used_by` | 被哪些父节点使用：`[{item_id, name, qty}]` |
| `alternative` | 当前为 `null`（预留） |

`summary`：`base_kinds`、`intermediate_kinds`、`unknown_cost`（当前 `0`）、`unresolvable`、`max_depth`。

`unresolvable_items[]`：`item_id`、`name`、`reason`（如配方成环、超过递归深度）。

#### 清单同步（S2）

存储表 `recipe_list(owner, name, payload, revision, updated_at, updated_by)`，在 `stock.db` 内，随备份/快照/恢复一起走。`name=__working__` 为保留的工作清单。

`payload` 结构：

```json
{
  "schema": 1,
  "targets": [{"item_id": 0, "name": "", "quantity": 0, "hq": false, "can_hq": true}],
  "overrides": {"<item_id>": "buy"},
  "stockOn": true,
  "targetStock": true,
  "priceOn": false
}
```

- `targets` ≤200 条；`item_id` 正整数；`quantity` 1–9,999,999 整数；`hq/can_hq` 布尔。
- `overrides` 键为数字串，值为 `buy` / `craft`；`stockOn/targetStock/priceOn` 必须布尔。
- JSON 序列化后 ≤256KB；清单名 1–60 字符。
- `base_revision` 是非负整数；每次成功 save 后 `revision` 自增 1。
- 冲突时 HTTP 409 返回 `{ok:false, conflict:true, error, name, revision, updated_at, payload}`，`error` 为“服务器上已有更新版本”等说明，`payload` 是服务器当前值；由前端三选一。恢复快照后 revision 可能回退，同样按冲突处理。
- `updated_by` 可选，最多 64 字符；不传存空。
- 清单不是危险操作，手机可读写，不加入 `LOCAL_ONLY`。

### 本机专用

以下接口其他设备调用一律 403。

| 接口 | 请求体 | 说明 |
|---|---|---|
| `/api/lan` | `enabled` | 开关手机访问 |
| `/api/open-data-dir` | — | 在资源管理器里打开数据目录 |
| `/api/data/backup` | — | 立即备份 |
| `/api/snapshot/restore` | `name` | 恢复快照，恢复前先打「恢复前」快照。返回 `replaced`（是否已替换）、`rolled_back`（失败后是否回滚成功）、`backup`（备份文件名）、`stage`（`not_replaced` / `replaced` / `rolled_back` / `rollback_failed`） |
| `/api/snapshot/delete` | `name` | 删一份快照 |
| `/api/snapshot/cleanup` | — | 清理早期没有摘要的自动快照 |
| `/api/db/preview` | `.db` 文件字节 | 预览要导入的数据库 |
| `/api/db/restore` | `.db` 文件字节 | 整份覆盖。先校验结构，原库自动备份，失败回滚。返回字段同 `/api/snapshot/restore`：`replaced`、`rolled_back`、`backup`、`stage` |
| `/api/recipe/rebuild` | — | 重新下载并构建配方表 |
| `/api/npc/rebuild` | — | 重新下载并构建 NPC 商店表 |
| `/api/ocr/retainers` | `character_id`、`mappings: [{game_name, location}]`、`replace?`（缺省 `true`） | 保存/更新角色的雇员游戏名绑定表；详见下方「截图辅助录入」。快照 |
| `/api/ocr/recognize` | 查询参数 `character_id?`；请求体为 PNG / JPEG / BMP 截图原始字节（≤20MB） | 只识别不写库，临时文件即用即删；返回结构化待核对表，详见下方「截图辅助录入」 |
| `/api/ocr/commit` | `request_id`、`character_id`、`item_id?`、`item_name`、`allow_unbound?`、`retainer_mappings?`、`items: [...]` | 原子提交整张截图勾选行与雇员绑定，幂等防重放。快照 |

#### 截图辅助录入（`/api/ocr/*`）请求与返回结构

全部 `/api/ocr/*` 接口均为 **本机** 专用（`LOCAL_ONLY_GET` / `LOCAL_ONLY_POST`），开启手机访问时非本机客户端调用一律返回 HTTP 403 `该功能只允许在本机使用`。存储表 `retainer_map` 与幂等日志表 `ocr_commit_log` 均在 `stock.db` 内，随快照/备份一起走并兼容旧库升级与恢复。

1. `GET /api/ocr/status`（**本机**）：
   - 返回：`{ok: true, available: bool, helper_found: bool, zh_hans_ready: bool, languages: string[], version: string, message: string}`。
   - 组件缺失、被系统拦截或未安装简体中文 OCR 语言包时仍返回 `ok: true, available: false`，由 `message` 给出中文可操作说明。

2. `POST /api/ocr/retainers`（**本机**，快照）：
   - 请求：`character_id`（正整数，≤ 64 位有符号整数上限且字符串形式不超过 19 位，否则 HTTP 400）、`mappings: [{game_name, location}]`（也兼容旧别名字段 `retainers`）、`replace?`（布尔，缺省 `true` 全量替换该角色映射；传 `false` 时按增量合并更新，`location` 传空串可解绑该 `game_name`；传字符串等其他类型返回 HTTP 400，避免 `"false"` 被误当全量替换）。
   - 校验：`location` 仅允许 `雇员1`–`雇员10`；`game_name` 长度 1–40 且不能是 6 个系统固定行名；同一请求内禁止重复 `game_name` 或把两个不同 `game_name` 绑到同一 `雇员N`（否则 HTTP 400 `{ok:false, invalid:true, error}`）。换绑占用已有槽位时自动优雅解绑原雇员名并在 `unbound_previous[]` 返回。
   - 成功返回：`{ok: true, character_id, retainers: [{game_name, location, sort_order, updated_at}], slots: ["雇员1", …, "雇员10"], unbound_previous: string[]}`。

3. `POST /api/ocr/recognize?character_id=<id>`（**本机**）：
   - 请求头：`Content-Type` 为 `image/png`、`image/jpeg`、`image/bmp` 或 `application/octet-stream`（不符返回 HTTP 415），带 `X-CSRF-Token`；请求体为图片原始字节，上限 20MB（超限返回 HTTP 413；空体或非 PNG/JPEG/BMP 文件头返回 HTTP 400 `invalid:true`）。
   - `character_id` 查询参数可选（缺省 `0`）：传入有效角色 ID 时自动套用已存 `retainer_map` 并附带各仓位当前库存 `current_nq` / `current_hq`；角色不存在返回 `{ok:false, error:"角色不存在"}`。
   - 非「查看持有情况」截图或组件不可用时返回 HTTP 200 `{ok: false, code?, error}`（不抛 500）。
   - 成功返回：
     - 顶层：`ok:true`、`character_id`、`ocr_name`、`item`、`total{raw, ok, nq, hq, plus}`、`total_check`（`ok` / `mismatch` / `lower_bound_ok` / `lower_bound_fail` / `unknown`）、`known_nq`、`known_hq`、`plus_rows`、`fixed_rows_complete`、`has_hq_col`、`rows[]`、`hover_tooltips[]`、`warnings[]`、`retainer_slots[]`、`saved_retainers[]`、`image_size:[w,h]`、`duration_ms`。
     - `item`：`matched`（布尔）、`match_type`（`exact` / `alias` / `unmatched`）、`item_id`、`item_name`、`ocr_name`、`icon`、`can_hq`（`1` / `0` / `-1`）、`stack`、`candidates[]`（同 `/api/item_search` 联想项结构）。
     - `rows[]` 每项：`index`、`label`、`raw_label`、`row_kind`（`fixed` / `fixed_skip` / `retainer`）、`supported`、`skip_reason`（不支持行固定为 `"unsupported_location"`，其余空串）、`location`（`背包` / `鞍囊` / `雇员1`..`雇员10` / 未映射或跳过为空串）、`mapping_source`（`fixed` / `skip` / `saved` / `auto_order` / `unmapped`）、`needs_mapping`、`status`（`fresh` / `stale` / `unknown`）、`status_detail`（`fresh_diamond` / `fresh_check` / `stale_question` / `unknown`）、`has_block`、`raw_qty`、`qty_ok`、`nq`、`hq`、`has_hq_col`、`plus`、`plus_nq`、`plus_hq`、`tooltip_nq`（悬停提示框候选数，未命中为 `null`，不自动填入 `nq`）、`current_nq`、`current_hq`、`flags[]`、`default_checked`、`default_checked_nq`、`default_checked_hq`。
     - `hover_tooltips[]` 每项：`raw`、`nq`、`box`、`dark_ratio`、`for_row`、`for_row_index`。

4. `POST /api/ocr/commit`（**本机**，快照）：
   - 请求：`request_id`（必填非空字符串，1–128 字符，幂等键）、`character_id`（正整数）、`item_id?`、`item_name`、`allow_unbound?`（缺省 `false`）、`retainer_mappings?: [{game_name, location}]`（可选，随同一事务持久化本次确认的雇员绑定）、`items: [{location, hq?, mode?, qty, confirm_zero?}]`（1–64 条）。
   - 严格校验（任一条不合法整批回滚并返回 HTTP 400 `invalid:true`）：
     - `location` 仅允许 `背包`、`鞍囊`、`雇员1`–`雇员10`；
     - 同一请求内禁止对同一 `(location, hq)` 重复提交多条；
     - `mode` 仅允许 `set`（缺省）或 `add`；
     - `qty` 必须是 `0`–`MAX_ITEM_QTY` 的 JSON 整数（拒绝空值、布尔、小数、负数、超限或 `"999+"` 字符串，`mode="add"` 累加后超上限同样拒绝）；
     - 当 `mode == "set"` 且 `qty == 0` 时，**必须传 `confirm_zero: true`**，否则拒绝；确认清零时若该格原有正数库存则删除该库存行并写入 `action="clear"`、`delta=-原数量`、`qty_after=0` 流水（与 `/api/reconcile` 100% 账实一致）；当 `mode == "add"` 且 `qty == 0` 时视为无改动跳过。
   - 幂等与快照：遇到已提交过的 `request_id` 直接返回首次响应并附 `"deduplicated": true`，绝不重复累加记账、不重复打快照；正常提交整批仅生成 1 份自动快照（摘要 `截图录入 <物品名>（<applied> 处）`，只改雇员绑定时附 `+ 雇员绑定 N 条`；库存与雇员绑定都没变化时返回 `unchanged: true` 不打空快照）。幂等窗口为最近 200 次提交，超出窗口的老 `request_id` 会按新请求处理。
   - `unchanged` 语义：库存没有任何实际改动**且**雇员绑定没有变化时为 `true`（`applied == 0` 但雇员绑定有新变化时为 `false`，并照常打快照）。
   - 成功返回：`{ok: true, request_id, deduplicated: bool, character_id, character, item_id, item_name, unbound, applied, cleared, unchanged_count, unchanged, total, results: [{location, hq, mode, action, qty_before, qty_after, unchanged}], retainers_saved, unbound_previous}`。

## 变更记录

| 日期 | 版本 | 改了什么 |
|---|---|---|
| 2026-11-15 | 0.12.3 | 初稿，从 `app.py` 路由整理 |
| 2026-11-15 | 0.12.3 | 补齐前端在用字段：买齐报价状态/覆盖/新鲜度、导入歧义、撤销 `code`、恢复四字段与 `stage`、对账 `type`、成本总览字段、配方 `invalid`/`unresolvable_items`、`/api/exit` 标本机 |
| 2026-11-15 | 0.12.3 | `/api/state` 新增 `local`（仅用于前端隐藏本机按钮），补全 `/api/state`、`/api/search` 返回字段 |
| 2026-11-15 | 0.12.4（准备中） | 补完全部剩余「待补」接口：库存预览/导出/安全线/未确认、审计、部队库存与冲突、配方/NPC 元数据、快照预览、部队归并 items；数据源改为固定 commit |
| 2026-11-24 | 0.12.5 | 补 `/api/recipe/expand` 的 `targets[].hq` 请求字段与 `targets/intermediate/base/summary` 返回结构 |
| 2026-11-24 | 0.12.5 | 新增清单同步：`recipe_list` 表与 `GET /api/recipe/lists`、`GET /api/recipe/list`、`POST /api/recipe/list/save`、`POST /api/recipe/list/delete`；`base_revision` 冲突 HTTP 409 |
| 2026-11-24 | 0.12.5 | S2 409 响应补 `error/name/updated_at`，save/delete 共用 |
| 2026-12-05 | 0.13.0（准备中） | 新增本机专用截图辅助录入接口：`GET /api/ocr/status`、`GET /api/ocr/retainers`、`POST /api/ocr/retainers`、`POST /api/ocr/recognize`、`POST /api/ocr/commit`，以及 `retainer_map` / `ocr_commit_log` 表说明 |
| 2026-12-05 | 0.13.0（准备中） | 审查补：`POST /api/ocr/retainers` 也打快照；`replace` 必须布尔、非法 `character_id` 返回 400；`commit` 的 `unchanged` 含雇员绑定变化、幂等窗口 200 次 |
