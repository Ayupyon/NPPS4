# NPPS4 Admin API 文档

本文档基于当前已实现的源码编写，描述 NPPS4 独立管理后端（Admin API）的架构、配置、认证安全机制、REST 接口规范、指标语义及测试方法。

---

## 1. 概述与独立端口架构

NPPS4 Admin API 是一个与游戏主服（默认监听 `51376` 端口）解耦的独立 FastAPI 服务，用于提供管理员鉴权、服务器在线人数与日活（DAU）监测查询、手动采样触发及 CSV 数据导出。

- **独立监听端口**：默认监听 `127.0.0.1:51377`（由 `npps4/run/admin_api.py` 启动，配置项位于 `[admin_api]`）。
- **只读访问游戏主库**：通过 `[database].url`（默认 `sqlite+aiosqlite:///data/main.sqlite3`）解析出本地 SQLite 文件路径，并以 `?mode=ro` 只读 URI 模式连接，仅读取 `"session"` 表统计活跃账号，不写入游戏主库。
  > 注意：在线监测要求主库为本地 SQLite 文件（`sqlite+aiosqlite:///` 或 `sqlite:///`，不能为 `:memory:` 或包含 `?` 查询参数）。若主库不可用，采样记录会写入错误信息而不会导致 API 进程崩溃。
- **独立监测历史库**：监测数据存储在 `data/online-monitor/history-60s.sqlite3`（WAL 模式），包含三张表：
  - `metadata`：记录数据源校验信息（`source`）、HMAC 盐值（`dau_salt`）、DAU 起始日（`dau_first_day`）与起始时间戳（`dau_first_at`）。
  - `samples`：按秒记录采样结果（`at`, `count`, `error`）。
  - `daily_active_visitors`：按日记录去重访客哈希（`day`, `user_hash`, `first_seen`, `last_seen`）。
- **与旧版桌面监测工具兼容**：与 `Online-Monitor.cmd` / `tools/online_monitor.py` 共享同一个 `data/online-monitor/history-60s.sqlite3` 与文件锁 `data/online-monitor/collector.lock`（Windows 使用 `msvcrt.locking`，POSIX 使用 `fcntl.flock`）。同一时刻只有一个采集进程持有锁并写入采样；若桌面工具的 `--collect` 已在运行，Admin API 的后台采集协程会自动等待锁并在锁释放后接管，不会发生写冲突。

---

## 2. 配置说明

Admin API 的配置位于 `config.toml` 的 `[admin_api]` 节（参考 [config.sample.toml](../config.sample.toml)），同时支持通过 `NPPS4_CONFIG_ADMIN_API_*` 环境变量覆盖（由 `npps4/config/data.py` 中的 `ConfigData` 基于 `pydantic-settings` 加载；环境变量优先级高于 TOML 文件，亦可通过 `NPPS4_CONFIG` 指定配置文件路径）。

| 配置项 | 类型与约束 | 默认值 | 环境变量 | 说明 |
| --- | --- | --- | --- | --- |
| `host` | `str` | `"127.0.0.1"` | `NPPS4_CONFIG_ADMIN_API_HOST` | 监听地址 |
| `port` | `int` (`1..65535`) | `51377` | `NPPS4_CONFIG_ADMIN_API_PORT` | 监听端口 |
| `admin_password_hash` | `str` | `""` | `NPPS4_CONFIG_ADMIN_API_ADMIN_PASSWORD_HASH` | scrypt 管理员密码哈希；为空时禁止登录 |
| `session_secret` | `str` | `""` | `NPPS4_CONFIG_ADMIN_API_SESSION_SECRET` | 会话签名密钥；为空时每次启动生成随机临时密钥（重启后旧会话失效） |
| `session_ttl_seconds` | `int` (`> 0`) | `43200` | `NPPS4_CONFIG_ADMIN_API_SESSION_TTL_SECONDS` | 会话有效期（秒），默认 12 小时 |
| `cors_origins` | `list[str]` | `["http://localhost:5173", "http://127.0.0.1:5173"]` | `NPPS4_CONFIG_ADMIN_API_CORS_ORIGINS` | 允许跨域访问的前端 Origin 列表 |
| `dau_tz_offset_minutes` | `int` (`-720..840`) | `480` | `NPPS4_CONFIG_ADMIN_API_DAU_TZ_OFFSET_MINUTES` | DAU 统计与 CSV 本地时间的固定 UTC 偏移（分钟），`480` 表示 UTC+8 |
| `cookie_secure` | `bool` | `false` | `NPPS4_CONFIG_ADMIN_API_COOKIE_SECURE` | 是否为会话 Cookie 设置 `Secure` 属性；通过 HTTPS 访问时应设为 `true` |
| `auto_start_collector` | `bool` | `true` | `NPPS4_CONFIG_ADMIN_API_AUTO_START_COLLECTOR` | 启动 Admin API 时是否自动启动后台 5 秒周期采集任务 |

---

## 3. 初始化与启动

### 3.1 生成管理员密码哈希

使用 `scripts/set_admin_password.py` 生成 scrypt 哈希配置片段：

```bash
# 交互式输入密码（推荐）
python scripts/set_admin_password.py

# 非交互式传参
python scripts/set_admin_password.py --password "your-strong-password"
```

脚本会输出如下格式的 TOML 片段，将其复制到 `config.toml` 中即可（算法参数固定为 `N=32768`, `r=8`, `p=1`, 32 字节随机盐, 32 字节密钥）：

```toml
[admin_api]
admin_password_hash = "scrypt$32768$8$1$<salt_hex>$<key_hex>"
```

### 3.2 启动服务

- **Windows 一键启动**：双击或运行根目录的 [Start-Admin-API.cmd](../Start-Admin-API.cmd)（自动查找 `VIRTUAL_ENV`、`venv\Scripts\python.exe` 或 `.venv\Scripts\python.exe` 并执行 `python -m npps4.run.admin_api`）。
- **Python 模块启动**（读取 `[admin_api].host` 与 `port`）：
  ```bash
  python -m npps4.run.admin_api
  ```
- **直接使用 Uvicorn 启动**：
  ```bash
  uvicorn npps4.run.admin_api:main --host 127.0.0.1 --port 51377
  ```

---

## 4. 认证与安全机制

实现位于 [npps4/admin_api/auth.py](../npps4/admin_api/auth.py) 与 [npps4/admin_api/app.py](../npps4/admin_api/app.py)。

- **会话 Cookie**：登录成功后签发名为 `npps4_admin_session` 的 Cookie，格式为 `<expires_at>.<64位随机hex>.<HMAC-SHA256签名>`，属性为：
  - `HttpOnly = true`
  - `SameSite = "lax"`
  - `Path = "/"`
  - `Max-Age = session_ttl_seconds`
  - `Secure = cookie_secure`
- **Bearer Token 支持**：除 Cookie 外，受保护接口也接受 `Authorization: Bearer <token>` 请求头（使用 Bearer 认证时无需额外附带 CSRF 请求头）。
- **CSRF 防护**：当使用 Cookie 认证发起变更类请求（`POST`、`PUT`、`PATCH`、`DELETE`）时，请求头必须包含：
  ```http
  X-Requested-With: XMLHttpRequest
  ```
  否则服务端返回 `403 Forbidden`（`{"detail": "Missing or invalid CSRF header"}`）。（公开路由 `POST /api/v1/auth/login` 不受此限制。）
- **按 IP 登录限流**：同一客户端 IP（`request.client.host`）在 `60` 秒窗口内连续登录失败达到 `5` 次后，后续登录尝试将直接返回 `429 Too Many Requests`（`{"detail": "Too many failed login attempts"}`），并在响应头中返回 `Retry-After`（整数秒）。同一 IP 的并发登录验证会串行排队，不同 IP 之间可并发验证。
- **CORS 策略**：允许携带凭证（`allow_credentials=True`），允许方法 `GET, POST, PUT, PATCH, DELETE`，允许请求头 `Authorization, Content-Type, X-Requested-With`，暴露响应头 `Content-Disposition, Retry-After, X-Asset-Source`。
- **HTTPS 部署建议**：当通过 Nginx 等反向代理以 HTTPS 对外提供服务时，务必在 `config.toml` 中设置 `cookie_secure = true`。

---

## 5. REST API 参考（`/api/v1/*`）

### 5.1 公共与认证接口

#### `GET /api/v1/health`
- **鉴权**：无需认证
- **响应 `200 OK`**：
  ```json
  { "status": "ok" }
  ```

#### `POST /api/v1/auth/login`
- **鉴权**：无需认证
- **请求体**：
  ```json
  { "password": "your-admin-password" }
  ```
- **响应 `200 OK`**（同时设置 `Set-Cookie: npps4_admin_session=...`）：
  ```json
  { "authenticated": true, "expires_at": 1765300000 }
  ```
- **错误码**：
  - `401`：`Invalid password`（密码错误）
  - `422`：请求体格式错误
  - `429`：`Too many failed login attempts`（附带 `Retry-After` 响应头）
  - `503`：`Admin password is not configured`（未配置 `admin_password_hash`）

#### `POST /api/v1/auth/logout`
- **鉴权**：需要认证（若使用 Cookie 认证，需附带 `X-Requested-With: XMLHttpRequest`）
- **响应 `200 OK`**（清除 `npps4_admin_session` Cookie）：
  ```json
  { "authenticated": false }
  ```
- **错误码**：`401`（未认证或密码哈希未配置）、`403`（缺少 CSRF 头）

#### `GET /api/v1/auth/me`
- **鉴权**：需要认证
- **响应 `200 OK`**：
  ```json
  { "authenticated": true, "expires_at": 1765300000 }
  ```
- **错误码**：`401`

---

### 5.2 监测数据与控制接口

以下接口均需要管理员认证；未认证统一返回 `401`（`{"detail": "Not authenticated"}`）。

#### `GET /api/v1/monitor/overview`
获取面板顶部概览 KPI 数据。

- **响应 `200 OK`**：
  ```json
  {
    "current_online": 42,
    "latest_sample_at": 1765260000,
    "latest_error": null,
    "collector_healthy": true,
    "first_sample_at": 1765000000,
    "peak_online": { "at": 1765200000, "count": 88 },
    "today_day": "2026-12-09",
    "today_dau": 310,
    "today_partial": true,
    "yesterday_day": "2026-12-08",
    "yesterday_dau": 295,
    "dau_delta": 15,
    "dau_delta_percent": 5.08,
    "peak_dau": { "day": "2026-12-07", "dau": 340 },
    "dau_first_day": "2026-12-06",
    "dau_tz_offset_minutes": 480,
    "sample_interval_seconds": 5,
    "active_window_seconds": 60
  }
  ```

#### `GET /api/v1/monitor/online`
查询指定时间范围的在线人数曲线数据。

- **查询参数**：
  - `range`：`1h` | `24h` | `7d` | `30d` | `all` | `custom`，默认 `24h`
  - `start`：`int`（Unix 秒，范围 `-2^63 .. 2^63-1`），`range=custom` 时必填
  - `end`：`int`（Unix 秒，范围 `-2^63 .. 2^63-1`），`range=custom` 时必填且必须 `end >= start`
  - `max_points`：`int`（`60 .. 2000`），默认 `360`；当原始样本数大于 `max_points` 时自动分桶降采样
- **响应 `200 OK`**：
  ```json
  {
    "start": 1765173600,
    "end": 1765260000,
    "current": 42,
    "peak": { "at": 1765200000, "count": 88 },
    "period_peak": { "at": 1765250000, "count": 65 },
    "partial": false,
    "failed_samples": 0,
    "gaps": 0,
    "total_rows": 1200,
    "downsampled": true,
    "points": [
      { "at": 1765173600, "count": 35, "min": 30, "max": 35, "error": null }
    ]
  }
  ```
- **错误码**：`401`、`422`（`range` 非法、`custom` 缺少 `start`/`end` 或 `end < start`、`max_points` 越界）

#### `GET /api/v1/monitor/dau`
查询每日活跃用户（DAU）与日内在线峰值趋势。

- **查询参数**：
  - `days`：`int`（`1 .. 365`），默认 `30`（未指定 `start_day`/`end_day` 时生效，从今日往前推算）
  - `start_day`：`YYYY-MM-DD`，自定义区间起始日（必须与 `end_day` 成对出现）
  - `end_day`：`YYYY-MM-DD`，自定义区间结束日（必须 `end_day >= start_day`，且包含首尾在内总跨度不得超过 `366` 天）
- **响应 `200 OK`**：
  ```json
  {
    "start_day": "2026-12-01",
    "end_day": "2026-12-09",
    "tz_offset_minutes": 480,
    "dau_first_day": "2026-12-01",
    "peak_dau": { "day": "2026-12-07", "dau": 340 },
    "days": [
      {
        "day": "2026-12-01",
        "dau": 280,
        "peak_online": 75,
        "peak_at": 1764590000,
        "sample_count": 17280,
        "failed_samples": 0,
        "partial": false
      }
    ]
  }
  ```
- **错误码**：`401`、`422`（日期格式错误、仅传单侧日期、`end_day < start_day` 或跨度超过 366 天）

#### `GET /api/v1/monitor/export/online.csv`
导出指定时间范围的原始在线采样 CSV（不进行降采样）。

- **查询参数**：同 `/monitor/online` 的 `range`、`start`、`end`。
- **响应 `200 OK`**：`Content-Type: text/csv`，`Content-Disposition: attachment; filename="online-{start}-{end}.csv"`。
- **CSV 列规范**：
  - `unix_time`：Unix 时间戳（秒）
  - `local_time`：按 `dau_tz_offset_minutes` 转换的本地时间（`YYYY-MM-DD HH:MM:SS`）
  - `active_accounts`：活跃账号数（采集失败时为空）
  - `error`：采集失败时的错误信息（正常时为空）

#### `GET /api/v1/monitor/export/dau.csv`
导出指定日期范围的 DAU 汇总 CSV。

- **查询参数**：同 `/monitor/dau` 的 `days`、`start_day`、`end_day`。
- **响应 `200 OK`**：`Content-Type: text/csv`，`Content-Disposition: attachment; filename="dau-{start}-{end}.csv"`。
- **CSV 列规范**：
  - `day`：日期（`YYYY-MM-DD`）
  - `dau`：当日去重日活（无数据时为空）
  - `peak_online`：当日最高在线人数
  - `peak_at`：当日最高在线出现的 Unix 时间戳（秒）
  - `sample_count`：当日总采样次数
  - `failed_samples`：当日失败采样次数
  - `partial`：数据是否不完整（小写 `"true"` 或 `"false"`）

#### `GET /api/v1/monitor/status`
获取采集器运行状态与历史库元数据。

- **响应 `200 OK`**：
  ```json
  {
    "collector_running": true,
    "collector_healthy": true,
    "latest_sample_at": 1765260000,
    "latest_error": null,
    "history_db_bytes": 1048576,
    "sample_interval_seconds": 5,
    "active_window_seconds": 60,
    "dau_tz_offset_minutes": 480,
    "auto_start_collector": true
  }
  ```

#### `POST /api/v1/monitor/collect-now`
立即触发一次同步采样并写入历史库（与后台采样共用线程锁）。

- **鉴权**：需要认证（Cookie 认证时需附带 `X-Requested-With: XMLHttpRequest`）
- **响应 `200 OK`**：
  ```json
  { "at": 1765260005, "count": 43, "error": null }
  ```
- **错误码**：`401`、`403`

---

## 6. DAU 与在线指标语义及限制

- **60 秒活跃窗口与 5 秒采样**：每次采样（`INTERVAL = 5` 秒）先通过 HTTP 探测 `http://127.0.0.1:51376/`（超时 2 秒），随后查询主库 `"session"` 表中 `user_id > 0` 且 `last_accessed` 落在 `(now - 60, now]` 内的去重 `user_id` 数量（`WINDOW = 60` 秒）。若探测或读库失败，记录 `count = null` 与 `error`，不计作 `0` 人。
- **用户隐私保护（HMAC-SHA256）**：`daily_active_visitors` 表不存储明文 `user_id`。首次记录访客时，服务端会在 `metadata` 中生成 32 字节随机 `dau_salt`，后续以 `HMAC-SHA256(dau_salt, str(user_id))` 的十六进制摘要作为 `user_hash` 进行按日去重。
- **日切时区（`dau_tz_offset_minutes`）**：DAU 日期边界按固定 UTC 偏移（默认 `480` 分钟，即东八区 00:00 日切）计算，取值范围 `-720 .. 840`。
- **数据起始日（`dau_first_day`）**：仅当启用了含访客记录的采集器并首次采集到有效样本时写入。在此之前的历史日期没有 DAU 数据（返回 `null`）。
- **不完整标记（`partial`）**：容差 `COVERAGE_TOLERANCE = 15` 秒（`INTERVAL * 3`）。
  - 在线区间 `partial = true` 的条件：区间内无样本、首样本晚于 `start + 15`、末样本早于 `end - 15`、存在失败采样（`failed_samples > 0`）或存在超过 15 秒的采样间隙（`gaps > 0`）。
  - 单日 `DailyRow.partial = true` 的条件：当日无 DAU 或无采样汇总、`dau_first_at` 晚于当日零点 `+ 15`、当日首样本晚于零点 `+ 15`、当日末样本早于 `min(now, 当日23:59:59) - 15`、当日存在失败采样或超过 15 秒的采样间隙。
- **自定义 DAU 查询跨度上限**：自定义 `start_day` 与 `end_day` 的跨度不能超过 **366 天**（`(end - start).days >= 366` 时返回 `422`）；使用 `days` 参数时范围为 `1 .. 365`。
- **在线曲线降采样**：当区间内原始样本数超过 `max_points`（默认 `360`）时，后端按时间等分桶聚合并返回 `downsampled = true`，每个点以桶内最大值作为 `count`，同时附带 `min` 与 `max` 以保留峰值尖刺。

---

## 7. 单元测试验证

Admin API 的单元测试位于 [tests/test_admin_api.py](../tests/test_admin_api.py)，覆盖密码哈希、CLI 工具、登录限流、CSRF、Cookie/Bearer 鉴权、在线与 DAU 指标计算、降采样及 CSV 导出。

运行测试命令：

```bash
python -m unittest tests/test_admin_api.py
```

## 活动配置

以下接口均需管理员身份。初始列表与默认预设直接读取本地已安装的 `events/event_catalog.sqlite`，编辑读取与写入则指向服务端静态资源 GitHub 配置对应的仓库和分支。写入前需要已有 `events/config.json`、`events/rewards/`、对应玩法预设 `events/presets/{kind}/default.json`、社员规则（`units/editor-rules.json`，以及所选自定义社员时的 `units/custom-rules.json` 与自定义社员配置），以及可用的本地曲库和道具目录。

| 方法与路径 | 行为 |
| --- | --- |
| `GET /api/v1/events` | 无 GitHub 请求，从本地 `events/event_catalog.sqlite` 返回摘要列表（含 `state`、`published_*` 与 `previews`）、`templates`（与 `document.templates` 均省略重量的 `rows` 字段，按需通过 `/api/v1/events/templates/{id}` 懒加载）、`presets`、`reward_references`、`jpRewards`、`prizes`、`modules` 与 `write_configured`（`base_commit_sha` 为 `null`） |
| `GET /api/v1/events/presets/{kind}` | 从本地 `events/event_catalog.sqlite` 返回指定玩法默认预设 |
| `GET /api/v1/events/templates/{id}` | 配置 GitHub 时从最新分支 `events/config.json` 读取模板；若分支中不存在该覆写（例如已移除的覆写）且为 `jp-*` 内置模板，则回退到本地 `event_catalog.sqlite` 的 `builtin_json`。未配置 GitHub 时直接读取本地 `event_catalog.sqlite`（`base_commit_sha` 为 `null`） |
| `GET /api/v1/events/{id}` | 懒加载单个活动的完整定义。配置 GitHub 时先读取最新 `events/config.json`：若 `id` 在 `definitions` 中，则读取 `events/definitions/{id}/{event,songs,rewards,rules}.json`；若仍位于遗留内联 `events` 中，则校验并返回该内联记录（`target.path` 为 `events/config.json`，支持重新打开，并在后续任意活动/模板保存或写入类生命周期操作时连同其余遗留内联活动一并原子迁移至 `events/definitions/{id}/`）。未配置 GitHub 时回退到本地 `event_catalog.sqlite` |
| `GET /api/v1/events/{id}/images?base_commit_sha=...` | 同一版本下按 Banner、首页背景的顺序读取两张 Base64 成品图（支持 `definitions` 与遗留内联 `events` 中的活动 ID） |
| `PUT /api/v1/events/templates` | 传入 `base_commit_sha` 和 `template`。预设从 v1 起算，自定义模板从 v1 首次保存；若 `events/config.json` 中仍存在遗留内联活动，会在同一原子提交中将所有未迁移内联活动拆分迁移至 `events/definitions/{id}/`（不修改未改动活动的 `revision`、规则与图片） |
| `PUT /api/v1/events` | 传入 `base_commit_sha`、32 位小写十六进制 `id`、`expected_revision`、`event` 和 `images`。一次提交当前活动拆分后的定义文件、索引及有改动的图片，并在同一原子提交中将 `events/config.json` 内所有其余遗留内联活动迁移至 `events/definitions/{id}/`（保持未改动活动的 `revision`、规则与图片不变；若任一内联活动时间线非法，整次提交返回 `422`） |

写入要求 `X-Requested-With` 为 `XMLHttpRequest`。`write_configured` 仅表示服务端设置了写入凭据，实际权限由 GitHub 判定。未设置凭据时可读取公开仓库，写入返回 `503`。目标分支缺少必需的 JSON 文件或需要沿用的成品图时，接口返回 `503` 并指出仓库、分支和文件路径，避免用空配置覆盖原数据。

- 新建时 `expected_revision` 传 `null`，修改时传活动当前的 `revision`。仓库提交或活动版本冲突返回 `409`，输入校验失败返回 `422`。
- 保存与发布/预览会按 `head` 合并校验所选官方社员与自定义社员（`>= 1000001`），拒绝原生占位卡 `3989`，并要求 `prize_bindings` 映射到有效道具或当前活动 `focus` / `additional` 已选社员（`u<id>`）。
- `images` 依次为 Banner 和首页背景。新建时两项均须为 1380 × 640 PNG 的 Base64 内容。修改时可将不变的项传为 `null`，服务端会校验并沿用原文件。图片路径固定为 `events/definitions/{id}/assets/banner.png` 和 `background.png`。
- 时间使用 UTC+8，奖励行按类别、起始值、截止值、奖品、数量排列。`event.policy` 可记录应用的模板 ID、版本、场景、名称、应用及手改的奖励分组。活动保留独立奖励副本，每次保存递增 `revision`。保存配置不会启动活动。

可用 `python -m unittest tests.test_admin_events_api` 在隔离仓库中复测。

### 发布与部署

- `GET /api/v1/events/deployment` 返回仓库排期（未配置 GitHub 时可只读本地状态）、当前安装版本、构建与部署状态、`modules` 四模块状态及展开后的 `events` 同步状态（`active_revision`、`github_head_sha`、`in_sync`、`pending_deployment`）。
- `POST /api/v1/events/{id}/{action}` 传入 `base_commit_sha`，沿用写入请求头。支持 `preview`、`publish`、`withdraw`、`terminate`、`archive` 和 `delete`（其中 `preview` 为只读操作、仅需仓库读权限；其余写入操作要求写凭据，并在同一原子提交中迁移 `events/config.json` 仍残留的所有遗留内联活动，其中 `delete` 会删除目标活动并迁移剩余内联活动）。预览执行编译校验并返回拟发布配置，不占用活动编号。发布在一次 Git 提交中写入不可变快照、ID 分配和排期。
- 新建活动按北京时间输入，定义文件写入 UTC。`preview_minutes` 指定提前量，`rules` 保存玩法覆盖值，`prize_bindings` 将旧模板中的数字奖品绑定到实际社员或道具。缺少绑定或未绑定到活动已选社员时发布失败。
- 终止操作仅修改已发布快照的时间，并通过共享 `EVENT_STOP_FILE` 立即将截止时间传给同一部署内的游戏进程。远端提交与本机文件写入属于两个操作，若本机写入失败，应核实远端日程和资源同步状态。

---

## 8. 社员目录、统一预览与待部署状态

以下接口同样需要管理员鉴权（未认证返回 `401`），源码位于 [npps4/admin_api/catalog_routes.py](../npps4/admin_api/catalog_routes.py)、[catalog_store.py](../npps4/admin_api/catalog_store.py)、[members.py](../npps4/admin_api/members.py)、[custom_members.py](../npps4/admin_api/custom_members.py) 与 [songs.py](../npps4/admin_api/songs.py)。

- **本地统一预览**：`GET /api/v1/previews/{path:path}?variant=thumb|medium|card|full`（默认 `full`，`card` 等价于 `medium`）自动剥离可选前缀 `external/` 后，从本地 `previews/manifest.json`（兼容 v2 `variants` 与遗留 v1 单条目）与 `previews/images/` 校验路径安全性（非法路径返回 `400`）、`image/webp` 类型、字节大小与 SHA-256 后返回 WebP，并附带 `X-Asset-Source: previews`；条目或变体缺失返回 `404`（当前静态仓库 `previews/manifest.json` 尚未导入官方社员普通图，未导入条目返回 `404`），目录缺失、未配置或校验失败返回 `503`。
- **本地社员目录浏览与详情**：
  - `GET /api/v1/members/catalog`：无 GitHub 请求，基于 `units/unit_catalog.sqlite` 分页（`page_size` 仅允许 `24` / `48` / `96`，默认 `24`）、排序（`number`、`id`、`rarity`、`color`、`role`、`stat:<rank>:<hp|smile|pure|cool>`，`direction` 为 `asc`/`desc`）、18 个多值分面筛选（未传 `kind` 时默认 `1,2,3,5`）、多语言检索（`zh-CN` / `ja` / `en` / 别名 / `centers` `{lead}_{rate}` 主唱名 / `skill:` / `leader:` / `pair`）及直查 `unit_id:`/`id:`/`No.`/`#`/纯数字（直查绕过活动筛选）。
  - `GET /api/v1/members/catalog/{unit_id}`：返回 `card`、`native`、`original`（已编辑官方卡从 `original_unit:<unit_id>` 恢复原始基线，未编辑官方卡为 `{card, native}`，自制卡为 `null`）、`override`、`growth`、`unit_level_limit_id`（可为 `null`，`null` 表示该社员不支持等级上限突破；非 `null` 时作为键索引 `limit_growth[str(unit_level_limit_id)]`，用于获取该社员在 `100..500` 级区间的有效等级上限成长曲线，包含标准曲线 `1`/`2` 及独立覆写/自制曲线 `>= 3`）、`limit_growth`、`skill_levels`、`centers`、`pairs`、`previews` 与 `translations`。
- **社员覆写与自制社员（按 ID 路径与过渡迁移）**：
  - `GET /api/v1/members/overrides`、`GET /api/v1/members/{unit_id}/overrides`、`PUT /api/v1/members/{unit_id}/overrides`：`units/official/<unit_id>/unit.json` 均为只读官方基线，Admin API 绝不写入或修改官方基线文件。配置 GitHub 时读写 `units/overrides/<unit_id>/override.json` 并合并读取遗留 `units/overrides.json`；单个社员读取端点会一并返回 `original` 基线（来自只读 `units/official/<unit_id>/unit.json`，本地目录可用时补充 `card` 字段）。`PUT /api/v1/members/3989/overrides` 会直接返回 `422` 拒绝修改原生占位卡 `3989`（仓库配置校验亦拒绝 `3989` 上的玩法覆写），对其余社员保存时保留原有 `metadata` 与 `asset_overrides`（通过社员编辑器改动它们会返回 `422`）、检查 `base_commit_sha`（冲突返回 `409`），完全恢复默认且无 `metadata`/`asset_overrides` 时删除 `override.json`，并在同一原子提交中从遗留聚合文件移除已迁移 ID。未配置 GitHub 时 `GET` 回退只读本地 `unit_catalog.sqlite`。
  - `GET /api/v1/members/custom`、`GET /api/v1/members/custom/{id}`、`GET /api/v1/members/custom/{id}/art/{slot}?ref=...&cropped=...`、`POST /api/v1/members/custom`、`PUT /api/v1/members/custom/{id}`：读写 `units/custom/<id>/unit.json` 与 `units/custom/<id>/assets/<slot>[-crop].png`，兼容读取遗留 `units/custom.json` 与根目录图片路径并在保存时一并原子迁移到 `assets/`；未配置 GitHub 时列表与详情 `GET` 回退只读本地 `unit_catalog.sqlite`。
- **全模块待部署状态**：`GET /api/v1/assets/sync-status` 新增 `modules`（`units`、`items`、`songs`、`events` 各自的 `active_revision`、`github_head_sha`、`in_sync`、`pending_deployment`）与顶层 `pending_deployment`，并在 `in_sync` 中综合四个模块状态。

复测命令（按未加密资源边界排除 `tests/test_admin_songs_api.py` 中的加密音频/音频缓存用例；设置 `SIF_TEST_SOURCE_ROOT=../static-resources` 以及构建目录环境变量 `SIF_TEST_CATALOG` / `SIF_TEST_EDITED_CATALOG` 可执行真实 59.4 目录与构造器集成测试）：

```bash
NPPS4_CONFIG=config.local-test.sample.toml SIF_TEST_SOURCE_ROOT=../static-resources .venv/bin/python -B -m unittest tests/test_admin_api.py tests/test_admin_catalog_api.py tests/test_admin_members_api.py tests/test_admin_events_api.py tests/test_admin_items_api.py -v
```
