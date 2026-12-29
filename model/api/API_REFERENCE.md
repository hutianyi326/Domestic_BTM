# 光储一体优化定容 API — 接口手册

> **版本**: 0.2.0 · **架构**: FastAPI (uvicorn) + sqlite (jobs.db) + asyncio subprocess worker
> **本机**: `http://127.0.0.1:8900` · **公网**: `https://api.yazishen0536.blog`
> **交互式 Swagger**: <http://127.0.0.1:8900/docs> · **ReDoc**: <http://127.0.0.1:8900/redoc>

> **2026-10-27 起本手册仅内部使用**（`/reference*` 需主 token，不再公开）。
> 外部用户不再看手册自己拼请求：到网页顶部「API 接入」选功能（风电配储定容含免考核 / 独立储能单点 / 绿电直连），
> 下载内置**个人 token** 的 notebook + 参考输入 zip，从上到下运行即可。个人 token 的权限见 §2。
> 本手册其余章节仍是 06-27 的版本，部分字段/默认值已漂移，以 `/openapi.json` 和源码为准。

---

## 1. 快速上手 (60 秒)

```bash
# 0. 读 token
TOKEN=$(grep '^API_TOKEN=' .env | cut -d= -f2)

# 1. 健康检查 (免鉴权)
curl http://127.0.0.1:8900/health

# 2. 列已有标准数据
curl http://127.0.0.1:8900/datasets -H "X-API-Token: $TOKEN"

# 3. 提交 LP+经评任务
curl -X POST http://127.0.0.1:8900/jobs \
  -H "X-API-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"dataset":"标准数据_和田_带机制.xlsx","sizing":{"cap_grid":[60,120,240],"lp_solver":"highs"}}'

# 4. 查 job
curl http://127.0.0.1:8900/jobs/<job_id> -H "X-API-Token: $TOKEN"

# 5. 取结果 JSON
curl http://127.0.0.1:8900/jobs/<job_id>/result -H "X-API-Token: $TOKEN" > result.json

# 6. 下载 xlsx
curl -OJ http://127.0.0.1:8900/jobs/<job_id>/files/<filename> -H "X-API-Token: $TOKEN"
```

---

## 2. 鉴权

| Mode | 触发条件 | 行为 |
|---|---|---|
| **A** (本机) | `API_MODE=A` (默认) | 无鉴权，全部端点放行 |
| **B** (公网/局域网) | `API_MODE=B` + `API_TOKEN=<64hex>` | 除 `/health` 外都要 `X-API-Token` header |

公网部署默认 **B 模式**。`X-API-Token` 有两种：

| token | 谁用 | 能做什么 |
|---|---|---|
| **主 token**（服务器 `.env` 的 `API_TOKEN`，**不对外、不写进任何文档**） | Streamlit 后台、运维脚本 | 全部端点 |
| **个人 token**（`yzs_` 开头，网页「API 接入」签发） | 外部用户的 notebook | 绑定邮箱、默认 90 天有效、可吊销；只开放 `/me`、`/me/files`、`POST /jobs`、`POST /kaohe/sizing`、`POST /green-direct/standard-size-reverse`、`/jobs/*` 查询/下载/取消；`X-Client-Id` 被服务端改写为本人，数据路径只许落在本人用户空间，任务只看本人的 |

个人 token 的签发/列出/吊销：`POST /admin/tokens`、`GET /admin/tokens?email=`、`DELETE /admin/tokens/{token_id}`（只认主 token）。实现见 `api/tokens.py`、`api/auth.py`。

错误响应：
```json
{ "detail": "invalid X-API-Token" }   // 401 (个人 token 过期/吊销时给出原因)
{ "detail": "个人 token 不能调用 ..." } // 403
```

### 2.1 多用户结果隔离 (`X-Client-Id`, 可选)

公网/B 模式下同一个 `API_TOKEN` 可能被多人共用 (例如 GUI 用户 + 程式调用方),
为避免 `GET /jobs` 列出别人的 job、或 `GET /jobs/{id}/result` 拿到别人结果，
**所有 jobs/* 类端点都额外接受 `X-Client-Id` header**:

| 调用方式 | 行为 |
|---|---|
| 提交 job 时带 `X-Client-Id: <你的 ID>` | server 把这个 ID 记进 `jobs.created_by` |
| 查询/列表/下载时带相同 `X-Client-Id` | 仅看得到自己提交的 job; 别人的一律 `404` |
| 不带 `X-Client-Id` (老脚本) | 兼容: 看得到所有 job (历史行为) |
| 列表过滤: `GET /jobs?client_id=<X>` | 等价于 header 写法，给浏览器场景用 |

ID 可以是任何字符串，推荐 UUIDv4。**Streamlit GUI 已自动给每个 session 生成一个并塞进 header**，
所以浏览器互不串台。SDK / 直调 API 的程式如果不在意串台，可以完全不传。

---

## 3. 端点清单

| Method | Path | 鉴权 | 用途 |
|---|---|---|---|
| GET | `/health` | 否 | 探活，CF Tunnel/监控用 |
| GET | `/datasets` | 是 | 列 `data/*.xlsx` 标准数据 |
| GET | `/datasets/{name}/columns` | 是 | 列某 xlsx 的电价列 (给独储上下网列选择用) |
| POST | `/datasets` | 是 | 上传 xlsx (base64) |
| **GET** | **`/green-direct/cities`** | 是 | **21 个省市坐标表 (绿电直连 GUI 下拉用)** |
| **POST** | **`/green-direct/jobs`** | 是 | **绿电直连 · 定容任务 (异步, ~5-10 分钟首跑)** |
| **POST** | **`/green-direct/quote-back`** | 是 | **绿电直连 · 一口价反求 (二分搜索 P_sell)** |
| **POST** | **`/green-direct/standard-sizing`** | 是 | **绿电直连 · 标准输入正向定容 (单 xlsx, 给价反求容量)** |
| **POST** | **`/green-direct/standard-price`** | 是 | **绿电直连 · 标准输入反向反价 (给容量反求绿电直供价, 卡 IRR/回收期)** |
| **POST** | **`/green-direct/standard-joint`** | 是 | **绿电直连 · 标准输入联合求解 (容量自由+卡目标 → 同时出配比+价)** |
| **POST** | **`/green-direct/standard-self-invest`** | 是 | **绿电直连 · 业主自投·自发自用降本 (取代联合求解, 无绿电结算, 出等效电价+新建电源经济性)** |
| **POST** | **`/green-direct/standard-size-reverse`** | 是 | **绿电直供 · 最优容量→反求三档直供电价流水线 (定容+反价+现金流)** |
| DELETE | `/datasets/{name}` | 是 | 删除一个 xlsx |
| POST | `/jobs` | 是 | 提交 LP+经评任务 (异步) |
| GET | `/jobs` | 是 | 列 job (filter by status) |
| GET | `/jobs/{job_id}` | 是 | 查 job 状态 |
| GET | `/jobs/{job_id}/result` | 是 | 获完整 result.json |
| GET | `/jobs/{job_id}/log` | 是 | 一次性拉日志 |
| GET | `/jobs/{job_id}/stream` | 是 | SSE 流式日志 |
| GET | `/jobs/{job_id}/files` | 是 | 列 job 产物文件 |
| GET | `/jobs/{job_id}/files/{name}` | 是 | 下载 xlsx 产物 |
| DELETE | `/jobs/{job_id}?hard=false` | 是 | 取消/删除 job |
| POST | `/finance/quick` | 是 | **同步**纯经评 (跳过 LP, < 100ms) |

---

## 4. 端点详解

### 4.1 `GET /health`

无鉴权。监控/CF Tunnel 探活用。

**Response 200**:
```json
{
  "mode":       "B",
  "queue_size": 0,
  "running":    null,
  "excel_ok":   true
}
```

---

### 4.2 `GET /datasets`

列出 `data/` 目录下所有非模板 xlsx。

**Response 200**:
```json
[
  {"name": "标准数据_和田_带机制.xlsx", "size_kb": 281, "mtime": "2026-05-11T14:07:52"},
  {"name": "山东康庄_标准数据_2025.xlsx", "size_kb": 438, "mtime": "2026-05-12T16:47:04"}
]
```

> 文件名带 `经评` 或 `模板` 的会被过滤掉。

---

### 4.3 `POST /datasets`

上传 xlsx (JSON body，无需 multipart)。

**Body**:
```json
{
  "name":        "我的数据.xlsx",
  "content_b64": "UEsDBBQAAAAIA..."
}
```

**Response 200**: 同 `GET /datasets` 单个对象。

**错误**: 400 if name 不以 `.xlsx` 结尾 / b64 解码失败。

---

### 4.3a `GET /datasets/{name}/columns`

查 xlsx 的列名。给前端做"上下网电价列下拉选择"用。

**Query**: `all=false` (默认, 只返回含"价"字的列) / `all=true` (全部列)

**Response 200**:
```json
{
  "price_columns": [
    "负荷电价(元/kWh)",
    "购电价(元/kWh)",
    "售电价(元/kWh)",
    "储能售电价(元/kWh)"
  ]
}
```

`all=true` 时多一个 `all_columns` 字段（含日期/时/负荷/弃电量 等非电价列）。

**用途**: 提交 `/jobs` 时若想自定义 `chg_price_col` / `dis_price_col`，先调本端点拿到该数据集的可选电价列。

---

### 4.4 `DELETE /datasets/{name}`

**Response 200**: `{"ok": true}`
**错误**: 404 if 文件不存在。

---

### 4.5 `POST /jobs` — 核心任务提交

**请求体** (pydantic 类 `JobSubmit`):

```jsonc
{
  "dataset":  "标准数据_和田_带机制.xlsx",   // 必填, data/ 下文件名
  "project":  "和田示例",                  // 可选, 输出文件名前缀
  "sizing":   { ... },                     // SizingCfg, 见下
  "scenarios": [ { ... } ],                // ScenarioCfg 列表, 留空 = 默认 A+B
  "finance":  { ... }                      // FinanceCfg, 见下
}
```

#### 4.5.1 `SizingCfg` (定容参数)

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `dur` | float | 2.0 | 时长 (h)，cap/p = dur |
| `DOD` | float | 0.90 | 放电深度 (生产 B 模式用 0.95) |
| `K26` | float | 0.70 | 总造价 (元/Wh) |
| `chg_eff` | float | 0.92 | 充电效率 |
| `dis_eff` | float | 0.92 | 放电效率 |
| `capture` | float | 0.90 | 捕获率 (0–1)。储能实际能捕获多少节点电价价差。独储 GUI 默认 0.90 可调；风储一体 GUI 也可调 |
| `share` | float | 0.90 | 分成比例 (0–1)。业主拿走的比例。**独储固定 1.00 (业主独占)**；风储一体可调 |
| `cap_grid` | list[int] | [60, 80, 100, 120, 150, 180, 200, 240, 300, 360] | 一阶段 MWh 扫描点 |
| `phase2_range` | int | 5 | 二阶段精扫 ± MWh |
| `lp_solver` | "cbc" \| "highs" | "cbc" | **建议 highs，快 1.5-2×** |
| `misc_fee` | float | 0.0 | 杂费 (元/kWh, 单一数值)。**风储一体**: 按放电量在 F 端扣 / **真独储** (`standalone_mode=true`): 按充电量在 LP 内部扣。**4 分量构造见下** |
| `capacity_revenue_yr` | float | 0.0 | 年化容量电价 (元/年)。独储用，加项 |
| `standalone_mode` | bool | false | **真独储开关**。`true` 触发 3 件事变换：① 弃电=0 ② 风光实发=p_rated ③ block 控制弃电时段放电。**2026-05-29 起杂费不再入 LP**, 改在 F 端按充电量扣, LP 门槛恢复纯价差语义 (详见 CLAUDE.md §5) |
| `chg_price_dataset` | str? | null | 独储**充电价数据集**: 另一个 xlsx 文件名 (必须在 `data/` 下)。后端会读这个 xlsx 的 `储能售电价(元/kWh)` 列, 覆盖主数据集的充电价。`null` = 用主数据集自己的。⚠️ 行数必须与主数据集一致 |
| `dis_price_dataset` | str? | null | 独储**放电价数据集**: 同上, 但覆盖放电价。`null` = 用主数据集自己的 |
| `chg_price_col` | str?     | null  | (高级) 直接指定主数据集中作为充电价的列名。和 `chg_price_dataset` 二选一, 通常用前者 |
| `dis_price_col` | str?     | null  | (高级) 直接指定主数据集中作为放电价的列名 |
| **`allow_chg_curt`** | bool | **true** | 允许"充弃电" (chg_c 通道). false = LP 该通道恒 0 |
| **`allow_chg_nonc`** | bool | **true** | 允许"充转移电" (chg_n 通道, 从风光出力中扣). false = LP 该通道恒 0 |
| **`allowed_charge_hours`** | list[int]? | null | 允许充电的小时 (0-23 子集). null/空=不限制. 实现: 不允许时段的充电价改 +999 让 LP 自动避开 |
| **`allowed_discharge_hours`** | list[int]? | null | 允许放电的小时. 实现: 不允许时段的放电价改 -1 |
| **`min_chg_dis_gap_h`** | int | **0** | 充放动作最小间隔 (小时). 0=不约束 (纯 LP). >0 触发 **MILP**: binary z/w + 窗口互斥, 求解约慢 5-10× |

**F 公式 (在 LP 内计算, 与捕获率/分成/杂费/容量电价四个参数相关)**：
```
F首年 = (annual_pl − misc_yr_for_F) × capture × share × conversion + cap_rev × conversion
```
- 真独储 (2026-05-29 起): `share=1, conversion=1, misc_yr_for_F = misc × annual_chg` (按充电量) → `F = (PL − misc × annual_chg) × capture + cap_rev`
- 风储一体: `share<1, conversion=<1−弃电率>, cap_rev=0` → `F = (PL − misc×dis) × capture × share × conv`

**真独储 `misc_fee` 的 4 分量推荐构造**

API 接收的 `misc_fee` 是单一标量 (元/kWh, 按充电量扣)。实际业务上由 4 项构成，建议**在客户端**合成后再传：

| 分量 | 单位 | 计费基数 | 典型新疆值 |
|---|---|---|---|
| 输配电费 | 元/kWh | **损耗** (按 `chg − dis`) | 0.070 |
| 上网线损 | 元/kWh | **全额** (按 chg) | 0.020 |
| 系统运行费 | 元/kWh | **全额** (按 chg) | 0.015 |
| 政府基金附加 | 元/kWh | **全额** (按 chg) | 0.030 |

合成公式（`loss_ratio ≈ 1 − chg_eff × dis_eff`）：

```python
loss_ratio = 1 - chg_eff * dis_eff   # 默认 0.92² → 0.1536
misc_fee = (上网线损 + 系统运行费 + 政府基金附加) * 1.0 + 输配电费 * loss_ratio
# 默认 = (0.020 + 0.015 + 0.030) + 0.070 × 0.1536
#      = 0.0650 + 0.01075 = 0.0758 元/kWh
```

`misc_fee` 是 LP 求解时用到的等效单价（按充电量）。LP 完成后:
```python
年化杂费(元) = misc_fee × annual_chg(kWh)   # 真独储口径, 见 core_lp.py:420
```

GUI 独储 tab 已把这 4 项作为独立输入框，前端自动合成 `misc_fee` 传给 API。外部调用方如果只关心总数可以直接传 `misc_fee=0.05` 这种估算值。

#### 4.5.2 `ScenarioCfg` (情景)

每个情景一组 LP 参数。留空 = 用默认 A + B 两个情景。

| 字段 | 类型 | 说明 |
|---|---|---|
| `key` | str | "A" / "B" / 自定义 |
| `name` | str | 情景名 (出现在文件名/日志) |
| `threshold` | float | 价差门槛 (元/kWh)。A=0; B=0.20 |
| `block_curt` | bool | 弃电时段禁放电。生产 A/B 都 true |
| `daily_lp_mode` | bool | true=日 LP，false=全年 LP |
| `daily_one_cycle` | bool | true=每天 ≤ 1 等效循环。B 用 |
| `forbid_simul` | bool | MILP 互斥充放电 |

#### 4.5.3 `FinanceCfg` (经评)

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `engine` | "excel" \| "python" | **"python"** | Mac 必须 python; Excel 引擎要 Office for Mac + xlwings |
| `mode` | "10y" \| "15y-NO" \| "15y-YES" \| "20y-YES" | "15y-NO" | NO/YES = 中途是否换电池 |
| `curt_rate` | float | 0.20 | 弃电率 (折算用) |
| `capex_targets` | list[int] | [8, 10, 15] | 反求回收期目标 (年) |

后 14 个字段是**经评边界条件**，**`None` = 用 finance_py 默认值**（与 Excel 模板对齐）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `income_tax_rate` | 0.25 | 所得税率 |
| `surcharge_rate` | 0.10 | 税金及附加 (VAT × 10%) |
| `vat_main` | 0.13 | 主设备/电池增值税 |
| `vat_opex` | 0.06 | 运维增值税 |
| `discount_rate` | 0.06 | 折现率 |
| `annual_operating_days` | 330 | 年运营天数 |
| `loan_ratio` | 0.80 | 融资比例 |
| `loan_years` | 10 | 贷款年限 |
| `loan_rate` | 0.05 | 贷款利率 |
| `construction_years` | 0.25 | 建设期 (年) |
| `opex_total_per_wh` | 0.01 | 总运维 (元/Wh) |
| `opex_labor_per_wh` | 0.014 | 人工 (元/Wh) |
| `opex_growth` | 0.01 | 运维年增长 |
| `opex_insurance_rate` | 0.0015 | 保险费率 |

#### 4.5.4 完整示例 — 和田 真独储

```bash
curl -X POST http://127.0.0.1:8900/jobs \
  -H "X-API-Token: $TOKEN" -H "Content-Type: application/json" \
  -d @- <<'JSON'
{
  "dataset": "标准数据_和田_带机制.xlsx",
  "project": "和田_独储_测算",
  "sizing": {
    "dur": 4.0, "DOD": 0.95, "K26": 0.7,
    "capture": 0.85, "share": 1.0,
    "cap_grid": [600, 900, 1200, 1500],
    "lp_solver": "highs",
    "misc_fee": 0.107,
    "capacity_revenue_yr": 16200000,
    "chg_price_dataset": "标准数据_其他场景_2025.xlsx",
    "dis_price_dataset": null,
    "standalone_mode": true
  },
  "scenarios": [
    {
      "key": "B", "name": "1充1放_0.2门槛_独储",
      "threshold": 0.20, "block_curt": false,
      "daily_lp_mode": false, "daily_one_cycle": true,
      "forbid_simul": false
    }
  ],
  "finance": {
    "engine": "python",
    "mode": "15y-NO",
    "discount_rate": 0.06,
    "annual_operating_days": 330,
    "income_tax_rate": 0.25,
    "loan_ratio": 0.80
  }
}
JSON
```

**Response 201**:
```json
{
  "job_id":     "9c1ab46c690c",
  "status":     "queued",
  "progress":   {},
  "created_at": "2026-05-14T08:30:00",
  "started_at": null,
  "ended_at":   null,
  "error":      null,
  "files":      [],
  "result_json": null
}
```

---

### 4.6 `GET /jobs` — 列 job

**Query**: `status_=running|queued|done|error|cancelled` (可选, 单选), `limit=50`

**Response 200**: list of `JobStatus`.

---

### 4.7 `GET /jobs/{job_id}` — 查单个 job

**Response 200** (`JobStatus`):
```jsonc
{
  "job_id":     "9c1ab46c690c",
  "status":     "running",            // queued | running | done | error | cancelled
  "progress":   {                     // 解析自最新 [PROGRESS] 行
    "stage":     "lp_scan",           // boot | data_loaded | scenario_start | lp_scan
                                       // | npv_batch | phase2_round | capex_back | done
    "scenario":  "B",
    "total":     10,
    "engine":    "python",
    "finance_mode": "15y-NO"
  },
  "created_at": "2026-05-14T08:30:00",
  "started_at": "2026-05-14T08:30:02",
  "ended_at":   null,
  "error":      null,
  "files":      [],                   // 完成后会列 xlsx 文件名
  "result_json": null                  // 完成后会是 "result_xxxx_xxxx.json"
}
```

---

### 4.8 `GET /jobs/{job_id}/result` — 获完整结果

仅当 `status=done` 时返回。否则 409。

**Response 200**: JSON 内容 = `output/<result_json>` 文件内容。结构按情景分组：

```jsonc
{
  "project":   "和田_独储_测算",
  "dataset":   "标准数据_和田_带机制.xlsx",
  "scenarios": {
    "B": {
      "df_scan":   [ { /* 定容扫描每个点 */ } ],
      "best_quan": { "cap_mwh": 1200, "全投资NPV(万元)": 12345, ... },
      "best_zibj": { ... },
      "capex_back": {
        "8":  0.65,                  // 目标 8 年回收期对应的 K26
        "10": 0.72,
        "15": 0.85
      },
      "warnings": [
        { "level": "info",     "msg": "NPV 最优在边界 1500 MWh, 已扩大网格扫描" },
        { "level": "critical", "msg": "..." }
      ]
    }
  }
}
```

---

### 4.9 `GET /jobs/{job_id}/log` — 一次性拉日志

**Response 200**:
```json
{ "log": "  PROJECT = ...\n  情景 = ['A','B']\n[PROGRESS] {...}\n  cap= 60MWh ..." }
```

---

### 4.10 `GET /jobs/{job_id}/stream` — SSE 流式日志

`Content-Type: text/event-stream`. 每行一个 `data:` 事件。完成发 `event: done`.

**curl 用法**:
```bash
curl -N http://127.0.0.1:8900/jobs/9c1ab46c690c/stream -H "X-API-Token: $TOKEN"
```

**JavaScript**:
```js
const es = new EventSource(`/jobs/${jid}/stream`,
                            {headers: {'X-API-Token': token}});
es.onmessage = e => console.log(e.data);
es.addEventListener('done', () => es.close());
```

---

### 4.11 `GET /jobs/{job_id}/files` & `/files/{name}`

```jsonc
GET /jobs/{job_id}/files
→ { "files": ["和田_独储_4h_情景B_0514_0830.xlsx"] }

GET /jobs/{job_id}/files/和田_独储_4h_情景B_0514_0830.xlsx
→ binary xlsx (Content-Type: vnd.openxmlformats-officedocument.spreadsheetml.sheet)
```

---

### 4.12 `DELETE /jobs/{job_id}`

| Query | 默认 | 行为 |
|---|---|---|
| `hard=false` | 默认 | 仅取消 (running/queued)，保留记录 |
| `hard=true` | — | 取消 + 从 sqlite 删除整条记录 |

**Response 200**: `{"ok": true}`

---

### 4.13 `POST /finance/quick` — 纯经评 (跳过 LP)

**同步**返回，~100ms。给"已经知道 F 首年、想试试不同边界条件下经评指标"的场景用。

**Body**:
```jsonc
{
  // 必填 5 (LP 通常提供)
  "F_yr0":         50000000,    // 首年 F 折算收益 (元)
  "cycles_per_yr": 330,
  "cap_kwh":       240000000,   // 240 MWh → 240e6 kWh
  "p_kw":          60000,       // 60 MW → 60e3 kW
  "K26":           0.7,         // 总造价 (元/Wh)

  // 模式 (可选, 默认 "15y-NO")
  "mode":          "15y-NO",

  // 14 个边界条件 (全可选, null/不传 = finance_py 默认)
  "discount_rate":         0.06,
  "income_tax_rate":       0.25,
  "annual_operating_days": 330,
  "loan_ratio":            0.80
  // ... 其它见 §4.5.3
}
```

**Response 200**:
```json
{
  "mode":            "15y-NO",
  "NPV_quan_pre":    -18882068.24,
  "NPV_quan_after":  -18882068.24,
  "NPV_zibj_pre":    -18043428.81,
  "NPV_zibj_after":  -18043428.81,
  "IRR_quan_pre":    null,
  "IRR_quan_after":  null,
  "IRR_zibj_pre":    null,
  "IRR_zibj_after":  null,
  "PB_quan_pre":     15.25,
  "PB_quan_after":   15.25,
  "PB_zibj_pre":     15.25,
  "PB_zibj_after":   15.25
}
```

- `quan_*` = 全投资视角 / `zibj_*` = 资本金视角
- `*_pre` = 税前 / `*_after` = 税后
- 单位：NPV 元，IRR 小数 (0.10 = 10%)，PB 年
- IRR `null` = 现金流不收敛 (项目亏损)

---

### 4.14 `POST /kaohe/mpc_sizing` — 考核定容 MPC 闭环版（2026-11-24）

采用乳山 MPC 新规版口径，与高唐三自 11-06 交付相同。储能每 15 分钟滚动做一次 MILP，计划曲线考核和预测偏差考核（第三十四条）都进入目标函数。

- 异步重任务：6 个容量、一年数据，约 10～20 分钟。
- 结果：`GET /jobs/{id}/result`，即 `mpc_result.json`。

**请求体**：只有 `data_file` 必填，其余参数可选，不给就用高唐交付的默认值。

```json
{"data_file": "kaohe/高唐三自_100MW风电_15min_gapadj_引擎原生表.parquet",
 "rule": "new", "station_cap_mw": 100, "sizes_mw": [5,10,15,20,30,40], "hours": 2,
 "ledger_fc_mwh": {"2026-01": 1692.2, "2026-02": 1546.5}, "subsidy_yuan_per_mwh": 205.1}
```

字段说明见 `/docs` 里的 KaoheMpcSizingReq，详细口径见 `src/kaohe/README.md` 的「MPC 闭环版定容」一节。

**发电能力优化方案（2026-11-25 新增）**：按《山东电网新能源发电能力优化试运行方案》（2026-10-10）及附件 1《调整原则（试行）》，场站连续两个出清周期欠发超过阈值 θ 时，出清用的超短期预测按 欠发比例均值 × β 下调，持续 α 个周期，执行到位后分 γ 批恢复。MPC 闭环逐周期模拟这一机制，储能可以补欠发、避免触发。

| 字段 | 取值 | 说明 |
|---|---|---|
| `compress_scenario` | `不压降`（默认）/`场景一`～`场景七` | `不压降` = 不计入，结果与 11-25 之前相同；场景参数见下表 |
| `compress_theta` / `compress_alpha` / `compress_beta` / `compress_gamma` | 数值，可选 | 在所选场景上覆写 θ / α / β / γ；只能配合 `场景一`～`场景七` 使用 |

| 场景 | θ | α | β | γ |
|---|---|---|---|---|
| 场景一 | 0.10 | 3 | 1.0 | 2 |
| 场景二 | 0.10 | 3 | 1.2 | 2 |
| 场景三 | 0.10 | 4 | 1.0 | 2 |
| 场景四 | 0.10 | 4 | 1.3 | 1 |
| 场景五 | 0.10 | 4 | 1.5 | 2 |
| 场景六 | 0.15 | 4 | 1.5 | 2 |
| 场景七 | 0.15 | 5 | 1.5 | 2 |

- 只影响调度和考核计算（下调后的计划、出力上限、计划曲线考核、预测偏差考核），收益公式不变，不另加收益项。
- 结果里 `compress` 写明所用情景；选了场景时 `rule` 末尾也会注明，`params_used` 里有 `compress_scenario` 和 `compress_params`。
- 例：`{"data_file": "...", "rule": "new", "compress_scenario": "场景五"}`。

**结果字段**：

| 字段 | 内容 |
|---|---|
| `recommendation.mpc` | P_mw / E_mwh / NPV万 / IRR% / F首年万 / 平台（NPV ≥ 峰值 95%）_MW |
| `table` | 每个容量一行：电能量万、计划曲线减免万、预测偏差减免万、其中无预测月外推万、F首年万、NPV万、IRR%、回收期、年循环 |
| `monthly_baseline` | 无储能时的月度考核，以及与台账的对比 |
| `calibration` | 预测偏差的逐月校准系数 k，以及无预测月份的外推方法 |
| `input` | 数据格式、计划曲线来源、无预测月份、提示 |

## 5. 关键约定

### 5.1 单位

| 量 | API 单位 | GUI 显示单位 |
|---|---|---|
| F (收益) | 元 | 万元 |
| cap (容量) | kWh (`/jobs` 用 MWh) | MWh |
| p (功率) | kW (`/jobs` 用 MW) | MW |
| K26 | 元/Wh | 元/Wh |
| NPV | 元 (`/finance/quick`) / 万元 (`/jobs` result) | 万元 |

**注意 `/jobs` 和 `/finance/quick` 单位不同**：`/jobs` 的 `cap_grid` 是 **MWh**（LP 内部换算），`/finance/quick` 的 `cap_kwh` 是 **kWh**（直接喂 finance_py）。

### 5.2 异步 job 生命周期

```
[queued] ──> [running] ──┬─> [done]      // 正常完成, files + result_json 就绪
                          ├─> [error]     // error 字段含 traceback
                          └─> [cancelled] // 主动 DELETE / SIGTERM
```

队列容量无限（asyncio.Queue），同时只跑 **1 个** subprocess。`worker.get_running()` 返回当前正在跑的 job_id。

### 5.3 进度 stage 取值

```
boot           → 子进程刚启动
data_loaded    → 标准数据 xlsx 已读, 弃电量算完
scenario_start → 一个情景开始
lp_scan        → LP 网格扫描 (phase 1)
npv_batch      → finance_py 算 NPV/IRR
phase2_round   → 精扫第 N 轮
capex_back     → 造价反求 (二分)
done           → 该情景完成
```

`progress` 是**最新一行** `[PROGRESS] {...}` 的解析结果，并不保留历史。要历史用 `/log` 或 `/stream`。

### 5.4 标准数据 sheet 列规范

`data/*.xlsx` 标准数据 sheet (优先 `'标准数据'` sheet, 否则首个 sheet):

**必填列** (按列名, 顺序无所谓):
| 列名 | 单位 | 说明 |
|---|---|---|
| `日期` | datetime | 当天日期 |
| `时` | int 0..23 (1h 粒度) | 时刻; 30min/15min 粒度时为 0..47 / 0..95 |
| `风光实发功率(kW)` | kW | 场站实发. 别名兼容: `出力(kW)`, `光伏出力(kW)`, `风光出力(kW)`, `光伏实发功率(kW)` |
| `弃电量(kW)` | kW | 弃电瞬时功率. 缺失/0 时, 若有理论列会自动 = 理论-实发 |
| `购电价(元/kWh)` | 元/kWh | 上网电价 (充电时付的钱) |
| `售电价(元/kWh)` | 元/kWh | 现货节点价; 储能不另外指定时也走这列 |

**可选列**:
| 列名 | 用途 |
|---|---|
| `风光理论功率(kW)` | 一致性校验; 缺则 theo = actual + curt |
| `储能售电价(元/kWh)` | 储能放电时收的钱; 缺则用 `售电价` |
| `负荷(kW)` | 给绿电直连/MPC 用 |
| **`超短期预测功率(kW)`** ⭐ | **新增 (2026-06-04, 可选)**. 别名: `超短期预测(kW)`, `超短期出力(kW)`, `超短期预测出力(kW)`. 列在时调用方可在后续 LP 中加入"超发免费充储 / 欠发放电额外考核收益"等策略 (当前**仅读入不参与 LP**, 占位). `load_standard_data` 检出时会打印 `[数据] 检测到可选列 …`. |

**别名归一**: 函数 `core_lp.load_standard_data` 会把所有别名 rename 成上述标准列名再返回, 下游统一引用. 缺数据按 NaN/0 处理.

### 5.5 文件命名规则

输出落在 `output/` 下：
- `<project>_<dur>h_情景<key>_<推导名>_<MMDD>_<HHMM>.xlsx`
- `result_<MMDD>_<HHMM>.json`

`推导名` 自动从 scenarios 派生，例如 `1充1放_0.2门槛_独储`.

---

## 6. Python SDK 范例

```python
import requests, time, os

API  = 'http://127.0.0.1:8900'
TOKEN = os.environ.get('API_TOKEN') or open('.env').read().split('=',1)[1].strip()
H    = {'X-API-Token': TOKEN, 'Content-Type': 'application/json'}

# 1. 提交
r = requests.post(f'{API}/jobs', headers=H, json={
    'dataset': '标准数据_和田_带机制.xlsx',
    'sizing':  {'cap_grid': [60, 120, 240], 'lp_solver': 'highs'},
})
r.raise_for_status()
jid = r.json()['job_id']
print(f'submitted {jid}')

# 2. 轮询直到 done
while True:
    rec = requests.get(f'{API}/jobs/{jid}', headers=H).json()
    print(f"  status={rec['status']}  stage={rec['progress'].get('stage')}")
    if rec['status'] in ('done', 'error', 'cancelled'): break
    time.sleep(2)

# 3. 取结果
if rec['status'] == 'done':
    result = requests.get(f'{API}/jobs/{jid}/result', headers=H).json()
    for sc, sv in result['scenarios'].items():
        print(f"情景 {sc}: best 容量 = {sv['best_quan']['cap_mwh']} MWh")
        print(f"          NPV = {sv['best_quan']['全投资NPV(万元)']} 万")

# 4. 下载 xlsx (可选)
for fname in rec['files']:
    r = requests.get(f'{API}/jobs/{jid}/files/{fname}', headers=H, stream=True)
    with open(fname, 'wb') as f:
        for chunk in r.iter_content(8192): f.write(chunk)
    print(f'  saved {fname}')

# 5. 纯经评 (秒回, 跳过 LP)
r = requests.post(f'{API}/finance/quick', headers=H, json={
    'F_yr0':         92_490_000,           # 9249 万
    'cycles_per_yr': 300,
    'cap_kwh':       1_200_000_000,        # 1200 MWh
    'p_kw':          300_000,              # 300 MW
    'K26':           0.7,
    'mode':          '15y-NO',
    'discount_rate': 0.06,
})
d = r.json()
print(f"NPV 全投后={d['NPV_quan_after']/1e4:.0f}万  "
      f"IRR={d['IRR_quan_after']*100:.2f}%  "
      f"PB={d['PB_quan_after']:.2f}年")
```

---

## 7. 错误码

| Code | 场景 |
|---|---|
| 400 | 请求体校验失败 (pydantic) / dataset 不存在 / xlsx 解码失败 |
| 401 | B 模式但 X-API-Token 缺失/错误 |
| 404 | job_id/dataset/文件 不存在 |
| 409 | job 状态不允许该操作 (例如未完成时取 result) |
| 422 | pydantic 类型校验失败 (常见: enum 不在范围内) |
| 500 | 服务端异常 (查 api.log 看 traceback) |

---

## 8. 调试

```bash
# 看 API 日志
tail -f ~/Library/Logs/yzs-storage/api.log

# 看 worker 子进程的实时输出
curl -N $API/jobs/$JID/stream -H "X-API-Token: $TOKEN"

# 直跑 run_dual_scenario.py 绕过 API
cd src
LP_SOLVER=highs DUR=4 K26=0.7 CAP_GRID="60,120" \
  DATA_FILE=../data/标准数据_和田_带机制.xlsx \
  FINANCE_ENGINE=python python3.12 run_dual_scenario.py
```

---

## 9. 绿电直连 (1192/650 号文) — 业务专题

绿电直连工具包独立子项目, 接进 `/green-direct/*` 命名空间.

### 9.1 业务模型

| 模式 | 含义 | 绿电成本计量 |
|---|---|---|
| **业主自投** | 业主自建光储, 自发自用 | 平准化度电成本 (LCOE) |
| **售电合同** | 第三方场站向用户供绿电 | 合同电价 (4 种公式) |

**售电合同 4 种公式**: `合同电价 = (1−λ)·固定 + λ·[(1−ω)·中长期 + ω·现货]`

| 合同 | λ | ω | 特点 |
|---|---|---|---|
| ①固定一口价 | 0 | 0 | 价格不随市场波动 |
| ②中长期传导 | 1 | 0 | 完全跟随中长期均价 |
| ③现货传导 | 1 | 1 | 完全跟随现货价 |
| ④综合传导 | 1 | 0.08 | 92% 中长期 + 8% 现货 |

**1192 号文政策约束**:
- 绿电消纳率 ≥ 60% (绿电直供 / 总发电)
- 绿电电量比例 ≥ 30% (绿电 / 总用电)
- 余电上网比例 ≤ 20% (上网 / 总发电)

### 9.2 `POST /green-direct/jobs` — 定容任务

**Body** (`GreenDirectCfg`, 40+ 字段):

```jsonc
{
  // ── 必填 ──
  "project_name": "我的厂区",
  "province": "河北",
  "city": "沧州",
  "monthly_kwh": [4600558, 3974866, 5445128, 4267573,
                  3255357, 2552720, 2916027, 2679840,
                  3067386, 2933047, 3155631, 3403975],
  "peak_load_kw":   8000,
  "transformer_kva": 8000,
  "pv_max_kw":     70000,
  "wind_max_kw":       0,        // 默认 0 不上风电; >0 解锁 (需配 wind_data_file)
  "batt_max_kwh":   null,        // null = 不限

  // ── 数据源 (选填, 不给走 ninja API + 默认均值) ──
  "pv_data_file":     null,      // CSV/xlsx 文件名 (data/ 下)
  "wind_data_file":   null,
  "lt_price_file":    null,      // 12×24 中长期价格矩阵
  "spot_price_file":  null,      // 现货逐时
  "ninja_api_token":  "...",     // PV 数据未上传时 ninja API 拉

  // ── 经济参数 (有默认) ──
  "pv_cost_per_kw":       2800,
  "storage_cost_per_kwh":  700,
  "wind_cost_per_kw":     6000,
  "discount_rate":        0.06,
  "project_years":          15,
  "om_rate":              0.02,

  // ── 1192 号文费率 ──
  "td_volumetric":   0.15,
  "line_loss_rate":  0.0164,
  "cap_demand_rate": 21.6,
  "sys_op_fee":      0.035,
  "gov_surcharge":   0.028,
  "avg_load_factor": 0.5,

  // ── 政策约束 ──
  "absorption_ratio": 0.60,
  "green_ratio":      0.30,
  "export_limit":     0.20,

  // ── 模式开关 ──
  "optimize_cap_demand": true,   // 申报需量进 LP 目标 (主动削峰优化)

  // ── 仿真模式 · 锁装机 (跟外部模拟器对标用) ──
  // 任意一个给值就触发"仿真模式":
  //   • LP 退化成定容仿真 (跟绿电供应+/3060 等小程序同口径)
  //   • 自动强制放宽 1192 政策约束 (消纳/绿电比/上网比 → 0/0/1.0), 否则锁满装机必然 Infeasible
  //   • 想保留政策约束就别开仿真 (走 LP 优化模式)
  "pv_fixed_kw":    15000000,    // 锁光伏装机 (kW). null = LP 自由优化
  "batt_fixed_kwh": 7000000,     // 锁储能容量 (kWh)
  "wind_fixed_kw":  0            // 锁风电装机 (kW). 0 = 强制无风电, null = LP 自由优化
}
```

**Response 201**: `JobStatus` (同 §4.5)

**任务跑完产物** (`output/<job_id>/` 子目录):
- `{project}_业主自投.xlsx` (2 行: 纯光伏 / 光储)
- `{project}_售电合同.xlsx` (8 行: 4 合同 × 2 方案)
- `{project}_报告.html` (综合报告, 浏览器打开)
- `green_direct_result_<MMDD_HHMM>.json` (含 `mode_a/mode_b/_finance_4mode`)

`result.json` 里每个方案带 `_finance_4mode` 字段: finance_py 给的 4 模式 NPV/IRR/PB (税后, 全投+资本金), 跟 Excel 模板 0 误差对齐.

### 9.3 `POST /green-direct/quote-back` — 一口价反求

继承 `GreenDirectCfg` 全部字段, 加 5 个反求专属:

```jsonc
{
  // ... GreenDirectCfg 全部字段 ...
  "target_irr_pct":  8.0,        // 目标售电方 IRR (%)
  "user_price_cap":  null,       // 双约束: 用户综合电价上限 (元/kWh). null = 单约束
  "p_sell_lo":       0.20,       // 二分下界 (元/kWh)
  "p_sell_hi":       0.80,
  "max_iter":         15,
  "tol_irr_pct":     0.05        // 收敛容差 ±%
}
```

**收敛逻辑**:

| 约束类型 | 收敛条件 |
|---|---|
| 单约束 | `\|IRR − target\| < tol` |
| 双约束 | `IRR ≥ target AND 用户综合电价 ≤ user_price_cap`, 再尽量降低 P_sell |

每轮 LP ~30s (HiGHS), 默认 15 轮 → 首跑 ~7 分钟, 缓存命中后秒级.

**产物**:
- `quote_back_result_<MMDD_HHMM>.json` — 最优结果 + 所有迭代过程
- `quote_back_iters_<MMDD_HHMM>.xlsx` — 迭代明细表

**`[PROGRESS]` 行**:
```
[PROGRESS] {"stage":"quote_back_iter", "iter":3, "p_sell":0.425, "irr_pct":8.02,
            "user_price":0.5612, "pv_mwp":42.5, "batt_mwh":95.3, "secs":28.4}
```

GUI 可订阅 `/jobs/{id}/stream` 实时画折线图.

### 9.4 `GET /green-direct/cities`

```json
{
  "provinces": {
    "河北": ["保定","唐山","廊坊","张家口","承德","沧州","石家庄","秦皇岛","衡水","邢台","邯郸"],
    "新疆": ["乌鲁木齐","哈密","和田","木垒",...],
    ...
  },
  "detail": {
    "河北": {"沧州": [38.30, 116.84], ...},
    ...
  }
}
```

### 9.5 标准输入 (单 xlsx 自包含) — 正向定容 / 反向反价 (2026-06)

新一代绿电直连入口: **一个 xlsx 同时含时序数据 + 参数表**, 不再拆十几个字段/文件。
内核走 `core/optimizer.py` case 5 (纯绿电直供), 含 **1192 两部制容量费** + **650 三刚性约束**。

**标准输入 xlsx 结构**:
- 时序 8760 行: `时间 | 负荷(kW) | 风电出力(CF) | 光伏出力(CF) | 绿电直供价 | 节点电价(=储能卖电价) | 负荷下网电价(=到户综合价)`
- 参数表 (右侧键值): 风/光/储 上下界 + 造价 + **储能C值**(P/E比, 0.5=2h) + 系统运行费/政府基金/线损/输配/容量电价 + 自发自用率/绿电渗透/上网比例下限 + 折现率/年限/固定成本

**储能C值**: `P_储 = C值 × E_储` (0.5→2h, 0.25→4h)。注意这**不是往返效率**(往返用默认 0.92)。
**到户综合价 (负荷下网电价)**: 只用于算"用户省电费", 不拆分、不进项目 LP 目标。
**电网铁律**: `下网量 ≤ 负荷` 全时段 (电网只补负荷缺口, 不可转卖上网/给储能充电)。

#### `POST /green-direct/standard-sizing` — 正向定容

给逐时绿电直供价 → 反求最优 风/光/储 容量配比。

```json
{
  "standard_input_file": "绿电直连标准.xlsx",
  "project_name": "示范项目",
  "target_green_ratio": 0.30,    // 可选, 覆盖 xlsx 里的 650 渗透下限
  "absorption_ratio":   0.60,    // 可选
  "export_limit_ratio": 0.20     // 可选
}
```
异步, 单 LP ~10-20s。结果 `standard_result.json` (容量 + 税前 NPV/IRR + **`经评后税`** 全投资/资本金 IRR/NPV/PB + revenue_breakdown 含绿电收入/用户省费) + `standard_hourly.csv` (8760 逐时调度)。

> 💰 **后税经评** (`gd_finance`): result 里 `经评后税 = {全投资IRR%, 全投资NPV万, 全投资PB年, 资本金IRR%, 资本金NPV万, 资本金PB年}`。考虑所得税(25%)/直线折旧/等额本金贷款/残值/中途换电池, 与储能项目 finance_py 同款财务机理但按绿电口径 (PV+风+储) 重写。税/折旧/贷款参数从 xlsx 参数表读 (所得税率/运维率/贷款比例/贷款利率/贷款年限/折旧年限/残值率/电池更换年), 缺省兜底。

> ⚖️ **1192 费用归属口径** (山西可研 §9.2 为准, xlsx 参数表两开关):
> 可研"用户购电价格对比表"铁证: **绿电直供 系统运行费=0、线损=0** (全豁免), 只压在网购下网头上由用户承担; 输配+政府基金是用户过网费(收用户、缴电网/政府, 项目不留); 容量费是用户的需量电费。→ **项目侧每 kWh 1192 费 = 0**, 项目只留电源价。
> - `容量费归项目` (默认 0): 0 = 容量费归用户(可研口径), 不压项目利润, 仅极小 pin 让申报需量落到 max(Xg); 1 = 旧口径, 容量费进项目成本。
> - `过网费基数` (默认 0): 0 = `none` 可研豁免(项目 0 元/kWh); 1 = `grid_import` 旧口径(系统运行费按下网电量 Xg 压项目); 2 = `storage_charge`(系统运行费+政府基金按储能充电 Σinj 压项目)。
> - `光伏运行期`/`风电运行期`/`储能运行期`: 各资产年化造价寿命(可研 25/20/12, 默认 15/15/12)。
>
> 影响巨大: 旧默认口径(grid_import)下容量费~800万 + 下网系统运行费~640万/年压项目利润, 把 IRR8% 绿电价推高 ~0.05-0.06/kWh。可研口径(none)后这两项全移出项目, 价回落到电源价量级 (可研: 电源价 0.2745, 到户绿电 0.3469 = 电源价+输配0.029+政府基金0.0434)。

> ⚠ 若 650 渗透约束在给定上限下达不到 → 返回 `状态: Infeasible` (真实结论: 该配置满足不了政策, 需放大装机/加风电)。

#### `POST /green-direct/standard-price` — 反向反价

给容量配比 → 二分反求 flat 绿电直供价, 卡**全投资后税** IRR 或**动态回收期**。

```json
{
  "standard_input_file": "绿电直连标准.xlsx",
  "fixed_caps": {"wind": 0, "pv": 100000, "batt": 100000},  // kW/kW/kWh; 缺省=用xlsx上限
  "targets": [["irr", 8.0], ["irr", 10.0], ["pb", 10.0]]    // irr(%) | pb(年); 缺省=这三档
}
```
异步, 三档约 100-120s (锁定容量 LP 只做调度 + 价格缓存)。结果 `standard_price_result.json`:
```jsonc
{
  "fixed_caps": {"wind":0,"pv":100000,"batt":100000},
  "results": {
    // irr/pb/npv = 全投资【后税】口径 (二分目标); 另带税前对照与资本金
    // 示例 (可行示例.xlsx, 光100MW/储100MWh): 后税8% 需价0.4878 (税前同价 IRR 9.81%)
    "irr_8.0":  {"price":0.4878,"irr":8.00,"pb":15.04,"npv":5846,
                 "irr_pretax":9.81,"irr_equity":13.05,
                 "finance":{"全投资IRR%":8.00,"资本金IRR%":13.05}},
    "irr_10.0": {"price":0.5566,"irr":10.00,"pb":12.15,"npv":12059,"irr_equity":17.82},
    "pb_10.0":  {"price":0.6328,"pb":9.97,"irr":12.19,"npv":19223,"irr_equity":23.36}
  }
}
```
单调性: 绿电直供价↑ → 后税 IRR↑ / 动态回收期↓ (税是利润的单调变换, 不破坏二分收敛)。
> ⚠ 含税后, 命中同一 IRR 目标所需的绿电直供价 **高于**税前口径 (税吃掉利润)。

#### `POST /green-direct/standard-joint` — 联合求解 (容量自由 + 卡目标)

★ **同时反求最优容量配比 + 绿电直供价**。

理论: 无目标时"容量+价格联合优化"**无界**(价可无限抬高利润无限大, LP 无最优)。
卡 IRR/回收期后, 价被锁成容量的函数, 问题 **well-posed** → 二分搜价, 每价下 LP 自由
优化容量, 命中目标的价 = **达到该目标的最低绿电直供价**, 对应容量是该价位最优配比。
(实测 IRR 随价单调↑, 容量也随价增长, 二分必收敛。)

业务含义: **"我能给客户报的最低绿电价 + 该怎么配容量, 同时还赚 IRR 8%"** — 最有竞争力的报价。

```json
{
  "standard_input_file": "绿电直连标准.xlsx",
  "caps_bounds": {"wind":{"min":0,"max":0},"pv":{"min":0,"max":100000},"batt":{"min":0,"max":100000}},
  "targets": [["irr", 8.0], ["irr", 10.0], ["pb", 10.0]]   // 缺省=这三档
}
```
异步, 三档约 100-150s (容量自由, LP 每价做完整定容, 比锁容量慢)。结果 `standard_joint_result.json`:
```jsonc
{
  "results": {
    "irr_8.0": {"price":0.xxxx, "irr":8.0, "pb":..., "npv":...,   // irr/pb/npv = 全投资后税
                 "irr_pretax":..,"irr_equity":..,"finance":{..},
                 "caps": {"wind_kw":0,"pv_kw":...,"batt_kwh":...}}   // ← 该价位最优配比
  }
}
```
> IRR 目标同样是**全投资后税**口径 (与 standard-price / 正向定容一致)。

> 三个标准输入端点的关系:
> - `standard-sizing`: 给价 → 求容量 (单 LP)
> - `standard-price`:  给容量 → 求价 (锁容量, 二分)
> - `standard-joint`:  **都不给, 卡目标 → 同时求容量+价** (容量自由, 二分)

#### `POST /green-direct/standard-self-invest` — 业主自投·自发自用降本

★ **取代 `standard-joint`（IRR 联合反求）的定位**。业主自投场景**没有绿电售价/结算**，模型完全不考虑绿电结算，只算用户降本。

**目标函数（最小化）：**
```
min  Σ 下网电量 × 到户综合价  +  申报需量 × 需量电价 × 12  +  新建电源 CRF 年化造价  −  Σ 余电上网 × 节点价
```
- 下网电价 = 标准输入「负荷下网电价」= 到户综合价（含全栈），**直接用不叠费**。
- 余电上网（节点价）**算降本**；固定容量费（按变压器、不可压）默认计入等效电价、可用 xlsx `容量费含固定` 开关关。
- **其余政策约束（消纳/上网上限/渗透/电网铁律）全与绿电直供模式共用、不变** —— 只改了目标函数和经评逻辑。

```json
{
  "standard_input_file": "绿电直连标准.xlsx",
  "project_name": "业主自投降本",
  "target_green_ratio": 0.30,   // 可选, 同 sizing
  "absorption_ratio":   0.60,   // 可选
  "export_limit_ratio": 0.20,   // 可选
  "target_payback":     10      // 可选! 给定→二分储能配比使【全投资后税回收期=此值】(精到0.1MWh)
}
```
**`target_payback`(年)**: 不给 → 按后税成本最优定容(单 LP); 给定(如 10) → **卡回收期定容**:
- **内生(默认, 一次 LP)**: 在 LP 里加线性约束 `[年降本×(1−税) − 运维×(1−税) + 折旧×税] × 年金系数(r,N) ≥ 总造价` (= 后税动态回收期 ≤ N), 目标改为 **min 总投资**——"按期回本花最少钱"逼 LP 用最优调度、容量顶到刚好 PB=N。N<折旧年限且项目盈利时精确。
- **二分兜底**: 若内生 PB 偏离目标(N≥折旧年限/封顶/亏损), 自动回退二分储能配比(收敛 0.1MWh)。
- qinhuai 实测: 卡 10 年 → 储能 **196.5 MWh**(PB 10.0), 一次 LP ~57s。

异步。结果 `standard_selfinvest_result.json`(+ `_hourly.csv` 8760逐时调度+流分解列 + `_cashflow.csv` 逐年现金流拆分):
```jsonc
{
  "状态": "Optimal", "总投资(万元)": 30441,
  "风电容量(kW)":0, "光伏容量(kW)":100000, "储能容量(kWh)":34900,
  "等效电价": {
    "基线等效电价(元/kWh)": 0.38,      // = 全下网(到户综合价)+固定容量费 / 总负荷
    "自投后等效电价(元/kWh)": 0.3048,  // = 下网电费+固定容量费−余电上网+【新建电源后税年化】/ 总负荷
    "降幅(元/kWh)": 0.0752, "降幅(%)": 19.79,
    "新建电源后税年化(万元/年)": 2661.1,
    // 绿电成本价 = 全投资后税 IRR 恰好=折现率 时的盈亏平衡度电价 (比 IRR 不误导)
    "绿电成本价(元/kWh)": 0.2882, "成本价折现率口径": "6.0%",
    "到户电量均价(元/kWh)": 0.2804, "度电净省(到户−成本价)": -0.0078
  },
  "经评后税": {  // 新建电源经济性: 投资 vs 年降本额, gd_finance 后税
    "全投资IRR%": 9.75, "全投资NPV万": 9794, "全投资PB年": 12.46,
    "资本金IRR%": 17.21, ...
  },
  "revenue_breakdown": { "年降本额(万元/年)":4687, "自用避免电费(万元/年)":3662,
                         "容量费节省(万元/年)":0, "余电上网收入(万元/年)":1025, ... }
}
```
+ `standard_selfinvest_hourly.csv`（8760 逐时调度）。

> **税与年化分工**（重要）：**定容**用 CRF 简单年化（税近似均匀作用于目标各项、不改 argmin）；**经济性报告**走 `gd_finance` 后税（投资 vs 年降本额，含所得税/折旧抵税/贷款/残值）。等效电价里的「新建电源后税年化」= 后税等额年化成本 = `CRF×[capex − PV(折旧抵税) − PV(残值)] + capex×om率×(1−税)`。
> **降本税务口径**：用户为应税企业 → 省下的电费要交所得税（降本×(1−税)）、折旧抵税（折旧×税），`gd_finance` 把「年降本额」当毛收益正好算这套。
> **绿电成本价**（解 IRR 误导性）：`gd_finance.breakeven_unit_price` = 全投资后税 IRR 恰好 = 折现率 时的盈亏平衡度电价 = `[净投资现值×CRF/(1−税)+capex×om率]/年绿电发电量`。不受杠杆/卖价影响，直接对比到户电量均价就知道每度净省多少。要按 8% 口径就把 xlsx `折现率` 设 0.08。
>
> **三个开关**（xlsx 参数表，默认值即下方）：
> - `允许储能购网充电`（默认 0=禁止）：0 时储能只充新能源（`Xg≤负荷`，实测 0 小时电网充储）；1 时放开储能买谷电套利（会显著多配储能）。
> - `计入削峰容量费`（默认 0=不考虑）：申报需量削峰省的容量费默认不计入降本/等效电价；1 时计入。
> - `容量费含固定`（默认 1=含）：变压器固定容量费是否计入等效电价（常数、在降幅里抵消）。

### 9.6 LP 模型注意点 (Phase 1 修复)

| 修复 | 位置 | 影响 |
|---|---|---|
| **SOC 闭环** | `core/optimizer.py` 第 446 行 | 最后一小时的 inj/rel 正确进闭环式 (修前可凭空充放), 装机微调 <0.5% |
| **申报需量进 objective** | case_id=6 + `optimize_cap_demand` 开关 (默认 False 保旧基线; GUI 默认 True) | LP 会主动削峰, C_grid 申报需量↓, 年现金流↑ |
| **`make_assets_config` 默认** | `core/lp.py` `batt_max_kwh=None → 1e9` (旧版静默变 0) | 直接调底层不再踩坑 |

---

## 10. 日内 MPC (15min 滚动优化, 2026-05-29 上线)

`intraday_mpc` 子项目独立于主项目, 给储能日内套利场景:
- 业务: 每 15min 用最新预测重解充放计划, 比 D-1 日前规划提高达成率 (沧州/金昌口径 +2~3 pp)
- 数据契约: 客户端 (SCADA/BMS) 持久化 `soc + committed_queue + daily_dis_so_far`, 服务端无状态
- LP 内核: 复用主项目 `core_lp._solve_block_lp` (PR-1 已加 `dt_hours` + `daily_cycle_anchors`)

### 10.1 数据粒度

主项目 LP 现已支持任意时间步长 (PR-2):

| 数据粒度 | 行数/年 | dt_hours | SizingCfg.dt_hours |
|---|---|---|---|
| 1h  | 8760  | 1.0  | null (自动) 或 1.0 |
| 30min | 17520 | 0.5  | null 或 0.5 |
| 15min | 35040 | 0.25 | null 或 0.25 |

**用户上传 15min xlsx (同样列名 `日期/时/出力/...`, 35040 行) → API 自动检测**。无需任何参数。

### 10.2 `POST /mpc/step` — 单步同步

每 15min 调一次, 客户端持久化 `soc + committed_queue + daily_dis_so_far_kwh`.

**Request body**:

```jsonc
{
  "soc_now_kwh":          100000,        // 当前 SOC
  "t_now_in_day":         40,            // 0..95 (96 slot/天)
  "committed_queue": [                    // 长度必须 = decision_lag, slot t..t+lag-1 已锁定动作
    {"chg_kw": 0, "dis_kw": 30000},
    {"chg_kw": 0, "dis_kw": 30000},
    {"chg_kw": 0, "dis_kw": 30000}
  ],
  "daily_dis_so_far_kwh": 50000,         // slots 0..t-1 已实际放电 (kWh)
  "price_forecast":       [0.55, 0.62, ...],   // 长度 H, 起点 = t+lag, 元/kWh
  "storage_params": {
    "cap_kwh":     200000,
    "p_rated_kw":  50000,
    "DOD":         0.95,         // 默认值, 可省
    "CHG_EFF":     0.92,
    "DIS_EFF":     0.92,
    "dt_hours":    0.25
  },
  "decision_lag": 3                       // 决策滞后, 默认 3 (= 45 min)
}
```

**Response 200**:

```jsonc
{
  "next_action":       {"chg_kw": 0, "dis_kw": 25000},   // slot (t+lag) 新动作
  "projected_soc_kwh": 91848,                              // 执行 committed[0] 后 SOC
  "tentative_plan": {                                       // 完整 LP 窗口规划 (tentative, 下次 step 会改)
    "slots":   [43, 44, ..., 95],
    "chg_kw":  [0.0, ...],
    "dis_kw":  [25000.0, ...],
    "soc_kwh": [91848.0, ...]
  },
  "expected_revenue": 58070.0,             // 元
  "lp_status":        "Optimal",
  "solve_ms":         6
}
```

**实测性能**: 单 LP 求解 < 20ms (HiGHS IPM, 96 slot 套利场景). API 总往返 < 100ms.

**字段约束** (违反返回 422):
| 字段 | 约束 |
|---|---|
| soc_now_kwh | [soc_min, soc_max] = [(1-DOD)/2·cap, (1+DOD)/2·cap] |
| t_now_in_day | [0, 95] |
| committed_queue 长度 | 必须 = decision_lag |
| price_forecast 长度 | ≥ 1, 推荐 = (96 - t_now - decision_lag) (当日剩余) |

### 10.3 `POST /mpc/backtest` — 多日回测 (异步)

**2026-06 大改**: 新增 v2 跨天连续回测 (3 种模式) + 光储一体 Mode A 语义。
**老调用方零改动** — `mode` 默认 `legacy_daily`, 行为完全不变。

#### 10.3.0 模式总览

| `mode` | 数据 | 语义 | SoC 跨天 |
|---|---|---|---|
| `legacy_daily` (默认) | 单 CSV `predictions_csv` | 老版, 每天独立 96 slot LP | ❌ 每天回 soc_min |
| `pure_da` | 3 CSV (无需 intraday) | 纯日前: D 看 D+1+D+2, 192 slot LP, commit D+1 | ✅ 严格继承 |
| `da_intraday` | 3 CSV (含 intraday) | 日前骨架 + 日内 8 slot 预出清滚动 | ✅ 严格继承 |
| `all_v2` | 3 CSV | 跑全部 5 个策略含 Oracle-Global | ✅ |

v2 模式**自动附带 3 条对照基准** (无需配置): `oracle_da` (假设日前 100% 准) /
`oracle_intraday` (假设日内 8 slot 100% 准) / `oracle_global` (全期真实价 LP, **绝对上限**).
报告里每个策略带 `upper_bound_pct` = 相对 oracle_global 的达成率.

> **SoC 守恒**: 每策略每天自动断言 `soc[t] = soc[0] + Σ(chg·η_chg − dis/η_dis)·dt`,
> 误差 > 1 kWh 直接报错。跨天 SoC 从前一天末值继承, **绝不凭空生成电量**。

> **40 分钟硬约束**: `decision_lag=3` slot = 45min, T 时点只能改 T+3 之后, T..T+2 已锁。
> 要精确 40min 可设 `decision_lag=2` (=30min, 更保守)。

#### 10.3.1 `mode = legacy_daily` (老版, 兼容)

**Body**:

```json
{
  "predictions_csv": "sample_15min_l0l1.csv",
  "price_unit":      "yuan_per_kwh",
  "start_date":      null,
  "end_date":        null,
  "storage_params":  {"cap_kwh":200000, "p_rated_kw":50000},
  "decision_lag":    3,
  "strategies":      ["oracle","day_ahead","mpc"]
}
```

CSV 列: `date,slot,price_pred,price_real,used_real_da,price_l1`
(L0=日前预测 / price_real=真实价 / L1=日内预测). 返回 `realization_report`:

```jsonc
{
  "period": {"start": "2026-01-01", "end": "2026-01-10", "n_days": 10},
  "totals": {
    "oracle":    {"revenue_yuan": 1043176, "realization_pct": 100.0},
    "day_ahead": {"revenue_yuan":  993535, "realization_pct":  95.24},
    "mpc":       {"revenue_yuan": 1024390, "realization_pct":  98.20}
  },
  "mpc_uplift_vs_dayahead": {"revenue_yuan": 30855, "pct_points": 2.96, ...},
  "constraints": {"mpc_max_cycle_excess_kwh": 0.0},
  "elapsed_seconds": 15.6
}
```

#### 10.3.2 `mode = pure_da | da_intraday | all_v2` (v2 跨天连续)

**Body**:

```jsonc
{
  "mode": "da_intraday",                  // pure_da | da_intraday | all_v2
  "real_prices_csv":        "real_prices.csv",        // 必填
  "da_forecasts_csv":       "da_forecasts.csv",       // 必填
  "intraday_forecasts_csv": "intraday_forecasts.csv", // da_intraday 必填, 其它可选
  "intraday_horizon_slots": 8,            // 日内预出清前瞻 slot 数 (8 = 2h)
  "pv_storage_integrated":  false,        // ★ 光储一体 Mode A, 见 10.3.4
  "price_unit":   "yuan_per_kwh",
  "start_date":   "2026-02-02",           // 执行日范围 (= D+1 视角)
  "end_date":     "2026-02-28",
  "decision_lag": 3,
  "storage_params": {
    "cap_kwh": 60000, "p_rated_kw": 30000,
    "DOD": 0.95, "CHG_EFF": 0.92, "DIS_EFF": 0.92, "dt_hours": 0.25,
    "threshold": 0.0                      // ★ 价差门槛, 见下
  }
}
```

> `cap_kwh` / `p_rated_kw` 是 **float (kWh / kW)**, 支持任意小数。
> 6.25 MWh 标准柜 → `cap_kwh: 6250` (或 N 柜 → `6250 × N`), 不存在整数截断。

> **`storage_params.threshold` — 价差门槛 (元/kWh, 默认 0)**:
> LP 选 chg_n > 0 ⇔ `η_rt × 放电价 − 节点价 > threshold`。主项目 **A 情景 = 0, B 情景 = 0.20**。
> 关键: **chg_n (付费充) 付门槛, 弃电免费充 chg_c 不付** (光储一体下免费通道不受门槛约束)。
> 门槛同时作用于全部 v2 策略 + 全部 oracle + `/mpc/step`。设 0.2 即复刻 B 情景门槛, 可做门槛敏感性扫描。

返回报告 (`GET /jobs/{id}/result`):

```jsonc
{
  "mode": "da_intraday",
  "pv_storage_integrated": false,
  "has_curt_data": false, "has_pv_data": false,
  "n_days": 27,
  "summary": {
    "pure_da":         {"total_revenue": 5908497, "upper_bound_pct": 92.4,
                         "total_dis_kwh": ..., "total_chg_nonc_kwh": ...,
                         "total_chg_curt_kwh": 0, "soc_end_final": ...},
    "da_intraday":     {"total_revenue": ..., "upper_bound_pct": 89.5, ...},
    "oracle_intraday": {"total_revenue": ..., "upper_bound_pct": 96.8, ...},
    "oracle_global":   {"total_revenue": ..., "upper_bound_pct": 100.0, ...}
  },
  "date_range": ["2026-02-02", "2026-02-28"]
}
```

附产物:
- `backtest_detail.csv` — 每天每策略收益 / 放电 / 末日 SoC
- `backtest_traces.npz` — 每策略全期逐 slot trace, key = `{mode}_{字段}`:
  `chg_kw`(总充) / `chg_nonc_kw`(付费充) / `chg_curt_kw`(弃电免费充) / `dis_kw` / `soc_kwh`.
  `numpy.load(...)` 读, shape = (n_days, 96).

#### 10.3.3 v2 三个 CSV schema

**① `real_prices.csv`** — 真实出清价
```
date, slot, price, [dis_price], [curt_kw], [pv_actual_kw]
```
| 列 | 必填 | 含义 |
|---|---|---|
| `date` | ✅ | YYYY-MM-DD |
| `slot` | ✅ | 0..95 (15min) 或 0..23 (1h) |
| `price` | ✅ | 节点价 / 充电价 (元/kWh) |
| `dis_price` | 光储一体需要 | 放电价, **可含 -1 标记禁放时段**; 缺则放电用 `price` |
| `curt_kw` | 光储一体需要 | 弃电量 (kW), chg_c 通道上限 |
| `pv_actual_kw` | 光储一体需要 | 风光实发 (kW), chg_n 通道上限 |

> 真实价要多准 **测试期前 1 天 + 后 1 天** (日前要看 D+1+D+2, oracle 要看 D+2 真实价)。

**② `da_forecasts.csv`** — 日前预测 (D 看 D+1+D+2)
```
forecast_date, target_date, slot, price
```
每个 `forecast_date` 出 192 行 (D+1 整天 96 + D+2 整天 96)。**D+2 允许猜得不准**。
`forecast_date` = 执行日 D+1 的前一天 (`start_date − 1` 必须有记录)。

**③ `intraday_forecasts.csv`** — 日内预出清 (仅 `da_intraday` 需要)
```
date, slot_now, target_date, target_slot, price
```
每个 `(date, slot_now)` 出 8 行 (后 8 slot 前瞻)。`target_date` 可跨天 (slot_now ≥ 89 时
自然延入次日)。`date` = 执行日。

样例 CSV 在 GUI「日内 MPC」tab 选 v2 模式后有 3 个下载按钮 (5 天合成数据), 或
`src/intraday_mpc/samples/sample_{real_prices,da_forecasts,intraday_forecasts}.csv`.

#### 10.3.4 ★ `pv_storage_integrated` — 光储一体 Mode A

默认 `false` (纯储能套利, LP 只看 price)。设 `true` 后 LP 复刻主项目 **Mode A** 约束:

| 约束 | 行为 |
|---|---|
| `chg_c` 弃电免费充 | 弃电时段从弃电里充电, 成本 0 (用 `curt_kw` 列) |
| `block_during_curt` | 弃电时段禁止放电 (`dis_price = -1` 标记) |
| `daily_one_cycle = False` | 取消每日 1 循环限制 (Mode A 上限语义) |
| 并网上限 `1.1 × max(实发)` | 风光实发 + dis ≤ 上限 (用 `pv_actual_kw` 列) |

收益口径: `revenue = Σ(dis × 放电价) − Σ(chg_nonc × 充电价)`,
**`chg_curt`(弃电免费充) 不计成本**。报告 summary 的 `total_chg_curt_kwh` 直接看通道用了多少。

> 要生效, `real_prices.csv` 必须含 `curt_kw` + `pv_actual_kw` (+ 建议 `dis_price`)。
> 缺列时该能力自动关闭, 报告 `has_curt_data`/`has_pv_data` = false。
> **建议**: 第一次用真实数据时, 对一份你已有主项目 Mode A 结果的数据集跑一遍,
> 核对 `oracle_global` 全年 PL 与主项目 Mode A 是否一致 (LP 求解器容差内), 再放心用。

**校验失败 (400)**:
- `mode != legacy_daily` 缺 `real_prices_csv` 或 `da_forecasts_csv`
- `mode = da_intraday` 缺 `intraday_forecasts_csv`
- 任一 CSV 文件不在 `data/` 目录

### 10.4 `GET /mpc/predictors` — 列出 adapter

```jsonc
{
  "predictors": [
    {
      "type": "csv_l0l1",
      "description": "CSV 格式: date, slot, price_pred (L0), price_real, used_real_da, price_l1",
      "required_params": ["predictions_csv", "price_unit"],
      "sample": "src/intraday_mpc/samples/sample_15min_l0l1.csv"
    }
  ]
}
```

### 10.5 SCADA 客户端范式 (伪代码)

```python
# 客户端持久化 (Redis / 本地 sqlite)
state = {
    'soc_now_kwh': 100_000.0,
    't_now_in_day': 0,
    'committed_queue': [{'chg_kw':0,'dis_kw':0}] * 3,  # 长度 = decision_lag
    'daily_dis_so_far_kwh': 0.0,
    'date': '2026-01-01',
}

def on_slot_boundary():
    # 1. 拉本地预测器算 L1
    full_l1 = my_predictor.forecast_l1(state['date'], state['t_now_in_day'])
    window = full_l1[state['t_now_in_day'] + 3:96]

    # 2. 调 MPC step
    r = requests.post(f'{API}/mpc/step', headers={'X-API-Token': TOKEN}, json={
        'soc_now_kwh': state['soc_now_kwh'],
        't_now_in_day': state['t_now_in_day'],
        'committed_queue': state['committed_queue'],
        'daily_dis_so_far_kwh': state['daily_dis_so_far_kwh'],
        'price_forecast': window.tolist(),
        'storage_params': STORAGE_PARAMS,
        'decision_lag': 3,
    }).json()

    # 3. 下发 slot t 的动作 = committed_queue[0] 给 BMS
    bms.execute(state['committed_queue'][0])

    # 4. 滚动: 更新 soc + daily_dis + queue
    a = state['committed_queue'][0]
    DT = 0.25
    state['soc_now_kwh'] += (a['chg_kw'] * 0.92 - a['dis_kw'] / 0.92) * DT
    state['daily_dis_so_far_kwh'] += a['dis_kw'] * DT
    state['committed_queue'].pop(0)
    state['committed_queue'].append(r['next_action'])
    state['t_now_in_day'] += 1
    # 跨日复位
    if state['t_now_in_day'] >= 96:
        state['t_now_in_day'] = 0
        state['daily_dis_so_far_kwh'] = 0.0
        state['date'] = next_day(state['date'])
```

---

## 11. 变更记录

| 日期 | 改动 |
|---|---|
| **2026-06-27** | **业主自投(case7) 两处修正**: ① **电网充储 bug**: 旧 `Xg≤负荷` 约束挡不住"电网一边供负荷一边充满储能"(新能源<负荷时), 实测 qinhuai 旧版 510h/47GWh 网充储。改 `Xg+放电≤负荷` (由能量守恒 ⇒ 充电+上网必全来自新能源), 挂在 `允许储能购网充电` 开关(默认禁)。② **输配双算**: 下网电价 gp 已含 per-kWh 输配, 而 1192 下输配改按 730 固定容量费收(下网不再交 per-kWh 输配), 旧版两头都算→双算且高估降本。新增 `自投扣输配`(默认1): 下网/自用避免按 `gp−输配电价` 计, 输配只留 730 一笔。qinhuai: 年降本 40395→38589万, 到户电量均价精确降 0.029。 |
| **2026-06-27** | **业主自投新增「绿电成本价」+ 不考虑削峰容量费**: `gd_finance.breakeven_unit_price` = 全投资后税 IRR 恰好=折现率 的盈亏平衡度电价(比 IRR 不误导, 直接对比到户电量均价)。`计入削峰容量费` 默认 0(申报需量削峰省的容量费不计入降本)。 |
| **2026-06-27** | **绿电直连新增「业主自投·自发自用降本」模式 (case7, 端点 `/green-direct/standard-self-invest`)**: 取代 IRR 联合反求的定位。无绿电结算, 目标=最小化[下网电成本+容量电费(可削峰)+新建电源CRF年化−余电上网], 到户综合价直接用不叠费, 其余政策约束全与绿电直供共用不变。产出: 最优容量+8760调度+等效电价(基线/自投后/降幅)+新建电源后税经济性。定容用CRF简单年化, 报告走 gd_finance 后税(年降本额做毛收益); 等效电价的电源成本用「后税等额年化」(gd_finance.after_tax_levelized_cost)。xlsx 加 `容量费含固定`(变压器固定容量费开关) + `光伏/风电/储能运行期`。 |
| **2026-06-27** | ⚠️ **绿电直连 1192 费用口径修正 (按山西可研 §9.2)**: 可研"用户购电价格对比表"明示绿电直供 **系统运行费=0、线损=0** (全豁免), 旧模型把系统运行费(~0.064/kWh × 下网电量)硬算到项目头上是错的。case5 加两开关: `cap_fee_to_project` (默认 False, 容量费归用户) + `proj_per_kwh_fee_basis` (默认 `none` 可研豁免 / `grid_import` 旧 / `storage_charge`)。标准流程默认改为可研口径 → 项目侧 1192 费=0, 净收益 +~1400万/年, IRR8% 绿电价回落 ~0.05-0.06。另暴露 `life_pv/life_wind/life_batt` (可研 25/20/12)。 |
| **2026-06-27** | **绿电直连后税经评 (`gd_finance`) 全面接入**: 新建 `src/green_direct/core/gd_finance.py` (按绿电口径重写后税现金流: 所得税/直线折旧/等额本金贷款/残值/中途换电池), 不再硬套储能专用 finance_py 的 synth_k26 hack。① 正向定容 result 附 `经评后税` (全投资/资本金 IRR/NPV/PB); ② 反向反价 / 联合求解的二分目标改用**全投资后税 IRR** + **动态回收期** (原为税前 simple IRR / 静态回收期); ③ 标准输入 xlsx 参数表新增 9 个后税字段 (所得税率/运维率/运维增长/贷款比例/贷款利率/贷款年限/折旧年限/残值率/电池更换年), 缺省兜底 (税25%/贷70%@5%×15y/折旧15y/残值5%)。⚠ 含税后命中同一 IRR 目标的绿电直供价高于税前口径。 |
| **2026-05-29** | ⚠️ **独储价差门槛语义切换 (breaking)**: 杂费不再加入 LP 的 chg 成本 (取消 standalone_mode 第 ④ 件事). LP 门槛恢复纯价差: `η_rt × 放电价 − 节点价 > threshold`. 杂费改为 F 端按充电量扣 (跟风储一体 F 端口径一致, 仅基数不同). 影响: 同样输入下 LP 决策略激进, 独储 F 通常 +5~10%. 沧州和田 case: F 892.9 → 968.9 万 (+8.5%), 循环 122.8 → 145.2 (+18%). |
| **2026-05-29** | **日内 MPC + 15min 粒度上线** (§10): ① core_lp 加 `dt_hours` 参数 (默认 1.0, 向后 0 偏差) + 自动检测数据粒度; LP 约束 `Σdis×DT ≤ daily_dis_cap` 单位修正; ② 新增 `src/intraday_mpc/` 子项目 (core/lp + predictor + strategies + simulator + report); ③ API 加 3 个 endpoint: `/mpc/step` (同步 <100ms), `/mpc/backtest` (异步 /jobs), `/mpc/predictors`; ④ 10 天 smoke test: oracle 100% → DA 95.24% → MPC **98.20%** (+2.96 pp, 全部循环约束 0 超额) |
| 2026-05-25 | **绿电直连 4 个 bug 修复**: ① 风电出力曲线没加载 (现 ninja API 自动拉, 支持 wind_data_file) ② 风电单价 costw 没传给 LP (revenue_breakdown 漏算) ③ mode_a case 0/1 装机相同 (_make_ac pv_only 优先级修正) ④ 锁定容量时 capex_total 不算 (batt 路径漏 exist_b × costb, 现 wind/pv/batt 三类对称) — 修后 PV+风+储 锁定 1.5GW/1GW/3.2GWh 总投资正确显示 124.4 亿 |
| 2026-05-25 | 砍掉 Excel / LibreOffice 引擎 (Mac TCC + Office 沙盒难配, finance_py 已 0 误差对齐), FinanceCfg.engine 锁死 `python` |
| 2026-05-25 | GreenDirectCfg 加锁装机字段 `pv_fixed_kw` / `wind_fixed_kw` / `batt_fixed_kwh` (跟外部模拟器对标用), 任一非空自动放宽 1192 政策约束. GUI 加"仿真模式 · 锁装机"折叠区 |
| 2026-05-22 | SizingCfg 加 4 个 LP 约束开关: `allow_chg_curt` / `allow_chg_nonc` (充电通道开关), `allowed_charge_hours` / `allowed_discharge_hours` (时段限制, 用 ±999 价格预处理实现, 不动 LP), `min_chg_dis_gap_h` (充放最小间隔, 触发 MILP). 三个定容 tab GUI 共享"充放约束"折叠区 |
| 2026-05-22 | .env 自动加载 + 内置 NINJA_API_TOKEN, 选地市自动拉 PV 曲线无需手填 token |
| 2026-05-20 | **绿电直连子项目上线** (§9): 3 个新 endpoint (`/green-direct/cities,/jobs,/quote-back`), GUI 第 5 个 tab `🌱 绿电直连`, LP 修了 3 个 bug (SOC 闭环 / 申报需量进 objective / `make_assets_config` 默认), `finance_py` 加 `total_capex_wan_override` 路径支持 PV+Batt 混合 CAPEX, 4 模式 NPV/IRR/PB 自动附加到绿电直连 result |
| 2026-05-19 | 独储**充放电价从不同 xlsx 取**: SizingCfg 加 `chg_price_dataset` / `dis_price_dataset` (文件名)。`chg/dis_price_col` 改为高级用法 |
| 2026-05-19 | 独储支持上下网电价分列: SizingCfg 加 `chg_price_col` / `dis_price_col`; 新 endpoint `GET /datasets/{name}/columns` |
| 2026-05-14 | `misc_fee` 计费基数修正：输配按损耗 / 其余 3 项按全额 (前版相反) |
| 2026-05-14 | `misc_fee` 4 分量构造说明 (输配/线损/系统/政府)；独储 GUI 已拆分输入，前端合成单值传给 API |
| 2026-05-14 | SizingCfg 字段说明细化：`capture/share/misc_fee` 在独储 vs 风储一体下的语义；新增 F 公式拆解 |
| 2026-05-14 | 新增 `POST /finance/quick`，FinanceCfg.engine 默认改 `python` |
| 2026-05-12 | 迁移 Mac 部署，端口 8765 → 8900 |
| 2026-05-09 | 引入真独储 `standalone_mode` 完整变换 |
| 2026-05-01 | finance_py Python 引擎与 Excel 模板对齐到 0 误差 |
