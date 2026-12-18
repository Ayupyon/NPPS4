# 活动资源部署与旧版配置参考

通过 Web 发布活动后，服务端读取 `static_assets.dir/events/schedule.json` 和同目录下的 `client/`。旧版首页包、展示资源和 Score Match 发布包仅用于回归测试，存放于 `tests/fixtures/events/client/`。Medley 和 Team Duty 仍使用服务端直接提供的静态文件。

以下内容记录旧版配置格式和部署流程。旧的 `gameplay.event_schedule` 配置项和 `resources/events/` 路径已停用。

---

## 首期 Challenge Festival

CF 使用 `challenge_festival` 类型和逐轮配置，只支持 v1。启用前先准备 SQLite 表和与活动日期匹配的客户端下载包。参见[首期配置、数据来源和验收步骤](challenge-festival.md)。默认共享排期不启用 CF。

## 51376 的 MF v2 示例

将 `[gameplay].event_schedule` 设为 `"resources/events/schedule.51376.json"`。该调度表只将 MF 切换到 `medley_51376/jp-037.v2.json`，其他活动继续引用现有配置。调度表本身仍为版本 1。修改后重启服务。

MF 的 `live_difficulty_id` 可以使用活动专属编号。此时同时填写 `live_setting_id`，编译器按它从主数据库读取曲目、难度和判定门槛，并从谱面文件计算音符数和校验值。只填难度编号时仍走通用查表流程。

迁移已有活动时保留原历史期次作为 `instance_key`，核对编译后的 `Package.sha256` 与原包一致。当前实例的档期、应援卡和奖励见 v2 文件。旧包与单 JSON 留作兼容对照，同一张调度表只加载其中一份。

## 1. 总体架构与活动加载流程

### 1.1 统一配置入口

当前版本已移除旧的 `marathon_policy`、`score_match_policy`、`team_duty_test.json` 硬编码以及 `NPPS4_MF_PACKAGE_DIRECTORY` 环境变量，全部活动统一由 `config.toml` 中的 `[gameplay]` 配置驱动：

```toml
[gameplay]
event_schedule = "resources/events/schedule.json"
event_client_resources = true
```

- 对应配置模型为 `npps4/config/data.py` 中的 `ConfigData.gameplay.event_schedule`（环境变量：`NPPS4_CONFIG_GAMEPLAY_EVENT_SCHEDULE`），类型为 `str | None`，默认 `None`。
- 路径相对于项目根目录 `config.ROOT_DIR` 解析：
  - `resources/events/schedule.json`：空模板调度表（`events: []`）。
  - `resources/events/schedule.legacy.json`：指向四套存量 v1/单 JSON 活动的兼容调度表。
  - 若 `event_schedule` 未设置（`None`），`schedule.current()` 返回 `schedule.EMPTY`（空调度器，所有活动关闭）。

### 1.2 核心模块职责

| 模块 | 关键符号 / 接口 | 职责说明 |
| :--- | :--- | :--- |
| `npps4/system/events/schedule.py` | `EventType`、`EventPhase`、`Window`、`Event`、`EventScheduler`、`legacy()`、`load()`、`EMPTY`、`current()` | 解析调度表；将 v1 规则与 v2 编译结果统一抽象为 `Event`；执行启动期身份、时间窗与约束校验；按 `(start_at, event_id)` 升序建立索引并缓存（`@functools.lru_cache(maxsize=8)`）。 |
| `npps4/system/events/simplified.py` | `merge()`、`song_metadata()`、`compile_song()`、`duty_asset()`、`compile_event()` | 解析 `schema_version: 2` 定义；递归合并 `rule_preset` 与 `rules_override`；连接客户端 `live.db` 与 `resources/beatmaps/` 自动补全曲目与谱面元数据；输出各引擎兼容的 `Event`。 |
| `npps4/system/events/delivery.py` | `Listing`、`PROVIDERS`、`listings()`、`banner_expiry()` | 为首页横幅、活动列表、Live 排期构建并行展示数据；通过各引擎 `EventProvider` 过滤客户端能力与资源就绪状态；计算 `banner/bannerList` 的 `time_limit`。 |
| `npps4/system/events/dispatch.py` | `require()`、`yell()`、`ranking()`、`ranking_detail()` | 按 `event_id` 定位处于非 `hidden` 阶段的启用活动，将共用接口（应援编队、活动排名、单曲排名详情）分发至对应引擎。 |
| `npps4/system/events/resources.py` | `visible()`、`downloads()`、`medley_downloads()`、`acknowledge()`、`presentation()` | 为 `download/event` 聚合活动资源包、在 `lbonus/execute` 中确认下载完成、为 `event/presentation` 返回展示配置。 |
| `npps4/system/event_worker.py` | `advance()`、`ticker()`、`install()` | 挂载至 FastAPI `lifespan_context`，每 2 秒触发一次 `advance()`，统一推进四大引擎的后台状态与到期排名冻结。 |
| `npps4/game/__init__.py` | `if not config.is_script_mode():` | 统一导入全部游戏路由模块（包括 `battle`、`duty`、`festival`、`marathon`、`mf_candidate` 等），不再按环境变量条件裁剪路由。 |
| `npps4/run/app.py` | `schedule.current()`、`event_worker.install(app.core)` | 服务启动加载阶段立即调用 `schedule.current()`（fail-fast 校验）并安装 `event_worker` 后台协程。 |
| `npps4/svinfo.py` | `test_instance()`、`get_hash_key()`、`build_server_info()` | 从 `schedule.current().instances(EventType.MEDLEY_FESTIVAL)` 聚合 `options["server_info_instance"]`（以 `"+"` 拼接），用于生成 `server_info.json` 缓存键及响应中的 `mf_test_instance`（替代旧环境变量）。 |

### 1.3 启动与加载校验规则

#### 活动类型与生命周期阶段

- **`EventType`（`StrEnum`）**：`marathon`、`score_match`、`medley_festival`、`team_duty`。
- **`EventPhase`（`StrEnum`）**：`hidden`、`preview`、`active`、`settling`、`results`。
- **时间窗不变量**：`Window` 构造时强制校验：

```text
0 <= open_at <= start_at < end_at <= settle_until <= close_at
```

任一不等式不满足（或 ISO-8601 日期未带时区）直接抛出 `ValueError`。`Window.phase(now)`（以及 `Event.phase(now)` 在 `enabled=True` 时）按以下半开区间判定阶段：

| 时间区间 / 条件 | `EventPhase` | 说明 |
| :--- | :--- | :--- |
| `enabled == False` 或 `now < open_at` 或 `now >= close_at` | `hidden` | 对外完全不可见，入口与共用接口均拒绝访问。 |
| `open_at <= now < start_at` | `preview` | 预告期：展示列表与活动首页预告，尚未开赛。 |
| `start_at <= now < end_at` | `active` | 活跃期：可正常匹配、打歌、累计 PT、编辑应援。 |
| `end_at <= now < settle_until` | `settling` | 结算宽限期：允许未完成房间/对局收尾，等待后台冻结排名。 |
| `settle_until <= now < close_at` | `results` | 结果期：排名已可冻结与展示/领奖，直至 `close_at` 隐藏。 |

> **Medley Festival 内部细分阶段提示**：MF 的 `Package.phase(now)` 在 `settle_until <= close_at` 之间额外支持 `claim_until`（`settle_until <= claim_until <= close_at`）：`settle_until <= now < claim_until` 为 `"results"`，`claim_until <= now < close_at` 为 `"closed_rewards"`，结算宽限标签为 `"settlement"`；在 `schedule.Window` 视角下 `[settle_until, close_at)` 统一归为 `EventPhase.RESULTS`。

#### 启动与调度校验（Fail-Fast）

`schedule.load()` 与 `EventScheduler.__init__()` 在应用启动导入 `npps4/run/app.py` 时执行以下严格校验，任一失败即抛出 `ValueError` 阻止错误配置上线：

1. **调度表顶层版本**：`schedule.json` 顶层 `schema_version` 必须为 `1`。
2. **条目格式与版本**：
   - `events[]` 每项必须为 JSON 对象（`dict`）；`enabled: false` 的条目会被跳过。
   - 若指定条目级 `schema_version`，仅允许 `1` 或 `2`。
   - 若条目指向非 `.mfpack` 外部文件且未将条目级 `schema_version` 固定为 `1`：读取外部文件；若外部文件 `schema_version == 2` 则按 v2 编译；若条目级声明了 `schema_version: 2` 但外部文件不是 `2`，报错。
   - 若既非有效 v2，又不满足 `version == 1` 且同时拥有 `path` 与 `event_type`，则抛出 `ValueError`。
3. **身份与全局唯一性**：
   - `event_id` 必须为正整数（严格 `type(event_id) is int and event_id > 0`），`instance_key` 必须为非空字符串。
   - 跨**所有**活动类型全局校验 `event_id` 唯一与 `instance_key` 唯一（`Duplicate event_id` / `Duplicate instance_key`）。
4. **Marathon 启用期次不重叠**：
   - 仅对 `EventType.MARATHON` 的启用期次（`enabled=True`）按 `(start_at, event_id)` 排序后校验 `previous.window.end_at <= following.window.start_at`。
   - 相邻衔接（`previous.end_at == following.start_at`）允许，时间交叉则抛出 `ValueError("Overlapping active Marathon windows")`。
   - 注：虽然多个 Marathon 活动允许在**结果期**与下一期的预告/活跃期并存，但同一时刻只能有一期处于 `ACTIVE` 状态；`Score Match`、`Medley Festival`、`Team Duty` 则允许任意时间重叠并行。

### 1.4 多活动并行展示与路由分发机制

#### 排序与并行返回

- `EventScheduler.events` 固定按 `(window.start_at, event_id)` 升序排列，**无 `priority` 字段或优先级覆盖机制**。
- `delivery.listings(context)` 遍历所有非 `HIDDEN` 活动，依次调用 `PROVIDERS[event.event_type].listing(context, event)`；只要通过各自 `EventProvider` 的客户端能力与资源就绪检查，所有活动均会并行返回。

各类型 `EventProvider` 的准入条件：

- `MarathonProvider`：无协议标记拦截，直接返回活动描述符；仅当 `event_home.ready_package(context, event.instance_key)` 就绪时附带 `home_asset`。
- `ScoreMatchProvider`：当 `score_match_delivery.marker(context)` 为 `False`（显式错误协议）或资源加载失败时返回 `None`；当携带有效协议标记（`score_match_protocol == 1`）或已持久化下载就绪（`saved["ready"]`）时返回，仅 `ready` 为真时附带 `home_asset`。
- `TeamDutyProvider`：需同时满足 `team_duty_content.ready(context)` 为真与 `team_duty.session_capable(context, remember=True)` 为真（首次需携带 `team_duty_protocol == 1` 且 `team_duty_assets >= minimum_song_asset_revision`）。
- `MedleyProvider`：经 `medley_entry.visible_packages(context)` 检查，若包设置了 `native_test_revision`，客户端当前会话必须匹配该修订号（`mf_assets`）。

#### 入口接口与共用接口分发

| 接口 | 源码位置 | 调度与分发行为 |
| :--- | :--- | :--- |
| `live/schedule` | `npps4/game/live.py` | 返回 `event_list`（来自 `delivery.listings()` 的 `item.descriptor`）；若存在活动带 `event_presentation_protocol` 或开启全局 `event_client_resources`，置 `event_presentation_protocol = 1`；若当前存在活跃 Marathon 期次，将其活动曲注入 `live_list`。 |
| `event/eventList` | `npps4/game/event.py` | 将 `delivery.listings()` 全部转为 `item.banner(home=False)`，填入 `target_list` 的 `position == 1`（`position` 1..6）；若列表为空且 `not marathon.enabled()`，返回错误码 `ERROR_CODE_EVENT_NO_EVENT_DATA`。 |
| `banner/bannerList` | `npps4/game/banner.py` | 将 `delivery.listings()` 中 `item.home_asset` 非空的条目转为 `item.banner(home=True)` 插入列表，并按 `banner_type == 0`（活动）优先、`banner_type == 18`（引继）置后排序。`time_limit` 由 `delivery.banner_expiry(now, DEFAULT_EXPIRY)` 计算。 |
| `download/event` | `npps4/game/download.py` | 仅当 `package_type == DownloadPackageType.EVENT_SCENARIO`（`5`）时，调用 `resources.downloads()` 聚合所有非 `HIDDEN` 活动需要下载的 ZIP 资源 URL 与大小（经 `links` 字典按 URL 去重）。 |
| `lbonus/execute` | `npps4/game/lbonus.py` | 执行登录奖励后调用 `resources.acknowledge(context)`，为各非 `HIDDEN` 活动确认登录期下载状态。 |
| `event/presentation` | `npps4/game/event.py` | 校验 `protocol_version == 1` 与 `event_id`（`0` 表示匹配首个可用活动），调用 `resources.presentation(context, request.event_id)` 返回 Score Match 或（开启 `event_client_resources` 时）Marathon 的展示清单。 |
| `event/eventYellDeck` | `npps4/game/event.py` | 调用 `dispatch.yell(context, request)`，按 `event_id` 路由到对应引擎保存应援队伍。 |
| `ranking/eventPlayer`<br>`ranking/eventLive`<br>`ranking/eventFriendPlayer`<br>`ranking/eventFriendLive` | `npps4/game/ranking.py` | 调用 `dispatch.ranking(context, request, scores=..., friends=...)`，按 `event_id` 路由至四引擎各自的 PT/分数排名与好友榜实现。 |
| `ranking/eventLiveDetail` | `npps4/game/ranking.py` | 调用 `dispatch.ranking_detail(context, request)`，按 `event_id` 路由至对应引擎的队伍详情查询。 |

**`banner/bannerList` 的 `time_limit` 计算规则**（`delivery.banner_expiry(now, default)`）：
1. 收集所有 `enabled == True` 且 `window.close_at > now` 的活动；若未开启 `event_client_resources`（即 `event_presentation.protocol_version() is None`），会排除 `MARATHON` 类型。
2. 若上述集合为空且未开启 `event_client_resources`，直接返回 `default`（`2147483647`）。
3. 否则取 `expiry = min(default, now + 60)` 与所有候选活动 `Window` 五个时间节点（`open_at`、`start_at`、`end_at`、`settle_until`、`close_at`）中严格大于 `now` 的时间点之最小值，确保客户端在活动阶段切换或最多 60 秒后刷新横幅。

#### 后台 `event_worker` 周期驱动职责

`npps4/system/event_worker.py` 在应用生命周期内启动后台协程 `ticker()`，每 2 秒调用一次 `advance()`，在独立 `BasicSchoolIdolContext` 事务中依次驱动四类活动：

| 引擎 | 执行粒度 | 调用逻辑 |
| :--- | :--- | :--- |
| `SCORE_MATCH` | 全局单事务（取启用列表切片 `[:1]`） | `score_match.lock()` → `score_match.sweep()`（清理/推进超时房间）→ `score_match_ranking.settle_due()`（冻结已达 `freeze_at` 的历史与当前实例排名）。 |
| `TEAM_DUTY` | 逐启用实例（`with team_duty.using(event):`） | `team_duty_worker.advance()`（推进超时 `private_lobby` / `lobby` / `ready` / `playing` 房间状态；若 `rewards_enabled` 为真则结算待发奖励）。 |
| `MARATHON` | 全局单事务（取 `by_type[MARATHON][:1]`） | `marathon.lock()` → `marathon.finalize_due()`（为所有已过 `freeze_at` 且未冻结的注册期次生成排名快照）。 |
| `MEDLEY_FESTIVAL` | 逐启用实例 | 当 `event.window.settle_until <= util.time()` 时调用 `medley_engine.freeze_registered(context.db.main, event.rules)` 冻结排名快照。 |

#### 客户端能力与资源下载确认持久化（无标记刷新与重启恢复）

客户端从打歌结算返回主页或活动页时，部分原生刷新请求会**省略**自定义扩展协议标记（无标记刷新）。四套活动对会话能力与下载确认的持久化情况如下：

| 活动类型 | 持久化载体与键格式 | 写入与确认时机 | 无标记刷新 / 服务重启行为 |
| :--- | :--- | :--- | :--- |
| **Score Match** | `team_duty_payload` 表（`room_id=0`），`kind = "sm_assets:" + sha256(instance_key)[:32]` | `download/event` 时调用 `remember(..., ready=(package_id in excluded))`；`lbonus/execute` 在 1800 秒内调用 `confirm()` 将 `ready` 置 `true`（绑定当前登录 `token` 的 SHA-256 与资源 `revision`）。 | 无标记刷新及服务重启后，只要数据库中同一会话 `ready=True`，`ScoreMatchProvider` 与 `resources.presentation()` 仍正常返回活动入口与首页横幅（若显式传入非法 `score_match_protocol != 1` 仍拒绝）。 |
| **Team Duty** | `team_duty_payload` 表（`room_id=0`）：<br>1. `kind = "client_capability"`（会话能力）<br>2. `kind = "team_duty_content:" + sha256(instance)[:24]`（按实例隔离的内容包回执，兼容旧单实例键 `"team_duty_content"`） | `session_capable(..., remember=True)` 写入 `session_hash`、`protocol=1`、`assets` 修订号；`team_duty_content.offer()` 记录内容包 `revision` 与 `installed`；`lbonus/execute` 中的 `confirm_login()` 将 `installed` 置 `True`。 | 无标记刷新及服务重启后，同一登录会话可直接从数据库恢复能力与多实例隔离的内容包就绪状态，不丢失入口与首页横幅。 |
| **Medley Festival** | `mf_receipt` 表，主键 `(user_id, event_id=0, action="client_assets", request_id=sha256(token_text))` | `medley/entry.py` 的 `client_revision()` 在收到有效 `mf_assets` 时使用 SQLite `ON CONFLICT DO UPDATE` 写入 `{"mf_assets": revision}`。 | 无 `mf_assets` 标记的刷新及服务重启后，仍可按登录会话读取已记录的 `mf_assets`，维持可见性与展示字段。 |
| **Marathon** | **进程内内存字典**（`npps4/system/event_home.py`）：`_pending`、`_acknowledged`（键为 `(sha256(token_text).digest(), period_key)`，上限 4096 条；确认窗 `1800` 秒，就绪有效期 `21600` 秒） | `download/event` 调用 `offer_package()` 写入 `_pending`（若已在 `excluded` 则直接写入 `_acknowledged`）；`lbonus/execute` 调用 `acknowledge_offer()` 转入 `_acknowledged`。 | **尚未落库持久化**：服务进程重启或超过 `READY_LIFETIME`（21600 秒）后内存状态清空，活动列表描述符仍正常返回，但 `home_asset` 会回退为 `None`（需客户端重新走一次 `download/event` + `lbonus/execute` 确认）。 |

---

## 2. 统一活动调度表格式（`schedule.json`）

调度表固定采用顶层 `schema_version: 1`：

```json
{
  "schema_version": 1,
  "events": []
}
```

### 2.1 条目字段说明

| 字段 | 适用版本 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `schema_version` | 通用 | `int` (`1` 或 `2`) | 否 | 省略时：若指向外部非 `.mfpack` JSON 且该文件含 `"schema_version": 2` 则按 v2 解析；否则按 v1 解析。 |
| `enabled` | 通用 | `bool` | 否 | 默认 `true`。设为 `false` 时 `schedule.load()` 直接跳过该条目，不纳入 `EventScheduler`（也不参与唯一性与窗口重叠校验）。 |
| `path` | v1 必填 / v2 可选 | `str` | 视写法 | 相对调度表所在目录的文件路径。v2 外部引用时必填；v2 内联写法不填。 |
| `event_type` | v1 必填 / v2 内联 | `str` | 视写法 | `"marathon"`、`"score_match"`、`"medley_festival"`、`"team_duty"`。 |
| `server_info_instance` | 通用（主要用于 MF） | `str` | 否 | 注入到 `event.options["server_info_instance"]`（若 v2 文件内部未设置则由调度条目补充）。`svinfo.test_instance()` 会收集全部启用 MF 实例的该字段以 `"+"` 拼接写入 `server_info.json` 的 `mf_test_instance`。 |
| `instance_key` | v1 MF 可选 | `str` | 否 | 仅 v1 `medley_festival` 支持在条目上覆盖 `instance_key`（默认 `str(event.instance_id)`）。 |
| `assets`、`content_manifest`、`banner_id`、`public_wait_seconds`、`dynamic_bots`、`rewards_enabled` 等 | v1 Team Duty | 各自类型 | 否 | `legacy()` 会将整个条目 `options` 合并进 `event.options`；其中 `assets`、`content_manifest` 为相对 `path.parent` 的 JSON 路径。 |

### 2.2 支持的条目写法与 v1/v2 共存示例

1. **v1 存量兼容引用**：指定 `event_type` 与 `path`（及可选类型附加参数）。
2. **v2 外部文件引用**：仅指定 `path`（外部文件内声明 `"schema_version": 2`），无需在调度表中重复写字段。
3. **v2 内联写法**：直接在 `events[]` 中编写完整的 `"schema_version": 2` 活动对象。

v1 与 v2 共存示例：

```json
{
  "schema_version": 1,
  "events": [
    {
      "event_type": "marathon",
      "path": "marathon_rules.json"
    },
    {
      "event_type": "medley_festival",
      "path": "medley_51376/jp-037.json",
      "server_info_instance": "github-51376"
    },
    {
      "path": "instances/score_match_202612_v2.json"
    },
    {
      "schema_version": 2,
      "event_type": "team_duty",
      "event_id": 204,
      "instance_key": "td-202612-r1",
      "name": "第2期 友情大合战",
      "schedule": {
        "open_at": "2026-12-20T00:00:00+09:00",
        "start_at": "2026-12-20T06:00:00+09:00",
        "end_at": "2026-12-25T15:00:00+09:00",
        "settle_until": "2026-12-25T15:15:00+09:00",
        "close_at": "2026-12-27T15:00:00+09:00"
      },
      "presentation": {
        "banner_asset": "assets/image/event/art_20261202/coop_banner.png",
        "asset_bgm_id": 201,
        "minimum_asset_revision": 2,
        "legacy_asset_bgm_id": 1
      },
      "rule_preset": "presets/team_duty_default.json",
      "content": {
        "songs": [
          { "live_difficulty_id": 690399 },
          { "live_difficulty_id": 690400 }
        ]
      }
    }
  ]
}
```

---

## 3. v2 简化配置格式（推荐新开活动使用）

v2 格式由 `npps4/system/events/simplified.py` 编译，将冗余的曲目元数据、预设规则参数从每个实例的配置中抽离出来，在加载时自动对齐现有引擎的数据结构。

### 3.1 通用顶层字段

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `schema_version` | `int` | 是 | — | 固定为 `2`。 |
| `event_type` | `str` | 是 | — | `"marathon"`、`"score_match"`、`"medley_festival"`、`"team_duty"`。 |
| `event_id` | `int` | 是 | — | 正整数，所有启用与已加载活动之间全局唯一。 |
| `instance_key` | `str` | 是 | — | 非空字符串，全局唯一。对 Score Match / Team Duty 同时作为数据库实例主键（Team Duty 要求匹配 `^[a-zA-Z0-9_-]+$`）。 |
| `enabled` | `bool` | 否 | `true` | 是否启用；若在内联/外部文件内部设为 `false`，条目仍进入 `EventScheduler`（占用 ID/Key 唯一性校验），但阶段恒为 `hidden`。若需彻底跳过加载请在 `schedule.json` 条目上设 `enabled: false`。 |
| `name` | `str` | 是 | — | 活动显示名称。 |
| `description` | `str` | 否 | `""` | 活动描述文本（Marathon / Score Match / Team Duty / Medley 均会传入前端描述符）。 |
| `member_category` | `int` | 否 | `1` | 企划分类（`1` = μ's，`2` = Aqours）。 |
| `schedule` | `dict` | 是 | — | 包含 `open_at`、`start_at`、`end_at`、`settle_until`、`close_at`（支持 Unix 秒级整数或带时区 ISO-8601 字符串）；MF 额外支持可选 `claim_until`（默认等于 `close_at`）。 |
| `client_gate` | `dict` | 否 | `{}` | 客户端版本/资源门控配置，按活动类型解析。 |
| `presentation` | `dict` | 是 | — | 美术资源、图标、BGM 等展示配置，按活动类型解析。 |
| `cheer_units` | `list[dict]` | 否 | `[]` | 应援加成社员列表，每项为 `{"unit_id": int, "amount": int, "rank_max_amount": int}`。 |
| `rule_preset` | `str` | 是 | — | 预设规则 JSON 路径（相对当前定义文件目录；内联时相对 `schedule.json` 目录）。预设内的 `event_type` 必须与当前活动一致。 |
| `rules_override` | `dict` | 否 | `{}` | 深度合并覆盖预设中的 `rules`。 |
| `content` | `dict` | 是 | — | 活动曲池（`songs`）及奖励/运行参数，按活动类型解析。 |
| `server_info_instance` | `str` | 否 | — | 可选，写入 `event.options["server_info_instance"]`。 |

### 3.2 默认预设文件与 `rules_override` 覆盖机制

`resources/events/presets/` 下内置 4 个预设文件：

| 预设文件 | 适用活动 | 预设中包含的典型规则内容 |
| :--- | :--- | :--- |
| `marathon_default.json` | `marathon` | `version` (`"history-rewards-r2"`)、`allowed_factors`、`normal_token_count` (`"1"`..`"5"`)、`normal_point_per_token`、`cheer_sources`、`score_percent_by_rank`、`combo_percent_by_rank`、`minimum_reward_points`、`minimum_reward_clears`、`point_rewards`、`point_rank_rewards`、`score_rank_rewards`。 |
| `score_match_default.json` | `score_match` | `version` (`"zero-scheduled-20261121-r1"`)、`schema`、`allowed_factors`、`initial_rating`、`live_seconds`、`matching_seconds`、`poll_seconds`、`lp`、`pt_base`、`pt_failed`、`rank_percent`、`score_percent`、`test_rating_delta`、`rounding`、`point_rewards`、`point_rank_rewards`、`rating_rank_rewards`。 |
| `medley_default.json` | `medley_festival` | `version` (`"modern_mf_candidate_0.12"`)、`lp`、`base_pt`、`exp`、`coin`、`bond`、`count_percent`、`lp_factors`、`score_percent`、`combo_percent`、`reroll_cost`、`reroll_limit`、`allow_waiting_yell`、`max_yell_percent`、`arrangements`、`guest_rate`、`guest_pt_percent`、`song_guest_policy`、`missions`、`mission_table`、`encore_enabled`、`encore_counts_for_pt_rank`、`encore_tiers`、`encore_policy`、`drops`、`live_count_add_pt`、`position_base_pt`、`academy_pt_percent`、`rounding`、`rank_policy`、`effort_policy`、`failed_main_policy`。 |
| `team_duty_default.json` | `team_duty` | `public_wait`、`private_wait`、`countdown`、`result_grace`、`mission_types`、`contribution_rates`、`failure_points`、`bot_score`、`bot_perfect_percent`、`bot_microphones`、`point_formula`、`mission_drop_table`。 |

**合并机制（`simplified.merge(base, overrides)`）**：
- 对 `preset["rules"]` 与 `rules_override` 执行递归字典合并：若同一键在两边均为 `dict`，递归合并子键；否则由 `rules_override` 直接替换（列表如 `point_rewards`、`arrangements` 等会整表替换，不做元素级合并）。
- 对 `medley_festival`，`compile_event()` 会自动注入 `"description": ""` 与 `"provenance": "custom_candidate"` 后校验 `medley_config.Rules`，再自动重新计算 `template_version` 与 `template_sha256`（无需手动算哈希）。

### 3.3 `songs[]` 自动补全机制与显式字段要求

`simplified.compile_song()` 打开只读客户端主数据 `live.db`（`marathon.client_database("live")`）及 `resources/beatmaps/`：

1. 每首曲目在 `content.songs[]` 中仅需提供 `live_difficulty_id`（以及任何你想覆盖自动值的键）。
2. 按顺序在 `normal_live_m`、`special_live_m`、`free_live_m` 中查找 `live_difficulty_id` 对应的 `chart` 行；找不到则抛出 `ValueError`。
3. 联查 `live_setting_m`（按 `live_setting_id`）和 `live_track_m`（按 `live_track_id`），读取 `resources/beatmaps/<notes_setting_asset>`。
4. 先构造各引擎的默认字典，再用曲目条目中除 `live_difficulty_id` 以外的显式字段（`supplied`）做字典并集覆盖（`| supplied`）。

**各引擎补全字段与显式要求**：

| 活动类型 | 从 `live.db` / beatmap 自动补全的字段 | 必须显式提供的条件 / 额外约束 |
| :--- | :--- | :--- |
| `marathon` | `id`、`setting_id`、`cost`（来自 `chart.capital_value`）、`base_point`（默认 `60`）。 | 若曲目来自 `free_live_m`（无 `capital_value` 字段），**必须显式提供 `cost`**，否则抛出 `ValueError`；如需自定义活动曲 PT 可显式传 `base_point`。 |
| `score_match` | 展开 `live_setting_m` 全部字段，并补充 `name`、`sound_asset`、`id`、`phase: 0`、`random_flag: 0`。 | 若 `live_setting_m` 元数据完整，通常只需 `live_difficulty_id`。 |
| `team_duty` | `live_difficulty_id`、`live_setting_id`、`difficulty`、`lp`（来自 `chart.capital_value`）、`notes`（谱面音符数）、`duration`（`ceil(live_time_m.live_time)`）、`base_points`（默认 `40`）、`score_target`（默认 `s_rank_score * 4`）、`perfect_target`（默认 `s_rank_combo * 3`）、`score_thresholds`、`combo_thresholds`。 | 1. 若曲目来自 `free_live_m`（无 `capital_value`），**必须显式提供 `lp`**。<br>2. 若 `live.db` 不含 `live_time_m` 表或缺少对应 `live_track_id` 的 `live_time`，**必须显式提供 `duration`**。<br>3. 同 `difficulty` 下所有曲目的 `lp` 必须一致，否则抛出 `ValueError`。 |
| `medley_festival` | `live_difficulty_id`、`live_setting_id`、`track_id`、`title`、`difficulty`、`attribute`、`notes`、`score_s`、`score_limits`、`combo_limits`、`chart_sha256`（谱面文件 SHA-256）。 | 对每个出现的 `attribute` 与 `rules.lp` 中的每个 `difficulty`，池内不同 `track_id` 数量必须 `>= 4`（当 `encore_enabled=true`）或 `>= 3`（当 `encore_enabled=false`）。 |

### 3.4 四种活动的 v2 字段详表与精简示例

#### 1) Marathon (`event_type: "marathon"`)

- **`presentation`（必填）**：`banner_asset`（入口/列表横幅资源路径）、`point_icon_asset`（活动道具图标路径）、`point_name`（活动道具名称）。
- **`client_gate`**：编译阶段不使用，可省略或 `{}`。
- **`content`**：
  - `songs`（必填）：含 `live_difficulty_id` 的列表。
  - `normal_live_rewards`（可选）：校验要求 `revision == "historical-base-lp-v1"`、`tokens_by_base_lp == {"5": 5, "10": 10, "15": 16, "25": 27}`、`include_master_challenge == true`。
  - `event_live_rewards`（可选）：校验要求 `revision == "late-token-pt-20261111-v1"`、`rounding == "half-up-per-play-before-multiplier"` 及 `"1"`/`"2"`/`"3"`/`"4"`/`"6"` 难度表。

```json
{
  "schema_version": 2,
  "event_type": "marathon",
  "event_id": 201,
  "instance_key": "marathon-202612-r1",
  "name": "第2回 传统活动",
  "description": "收集活动道具挑战活动曲。",
  "member_category": 1,
  "schedule": {
    "open_at": "2026-12-10T00:00:00+09:00",
    "start_at": "2026-12-10T01:00:00+09:00",
    "end_at": "2026-12-15T01:00:00+09:00",
    "settle_until": "2026-12-15T01:15:00+09:00",
    "close_at": "2026-12-17T01:00:00+09:00"
  },
  "presentation": {
    "banner_asset": "assets/image/live/live_icon/l_jacket_001.png",
    "point_icon_asset": "assets/flash/ui/live/img/e_icon_01.png",
    "point_name": "Token"
  },
  "cheer_units": [],
  "rule_preset": "../presets/marathon_default.json",
  "rules_override": {
    "normal_point_per_token": 2
  },
  "content": {
    "songs": [
      { "live_difficulty_id": 34, "cost": 15, "base_point": 60 },
      { "live_difficulty_id": 35, "cost": 30, "base_point": 125 }
    ]
  }
}
```

#### 2) Score Match (`event_type: "score_match"`)

- **`presentation`**：
  - `art_key`（必填）：关联展示目录中的美术绑定键。
  - `home_manifest`（可选）：首页资源清单 JSON 路径（相对当前定义文件目录；默认使用 `resources/events/score_match_home.json`）。
  - `presentation_catalog`（可选）：展示资源目录 JSON 路径（默认使用 `resources/events/score_match_presentation.json`）。
- **`client_gate`**：编译阶段不使用（运行时通过协议头/字段 `score_match_protocol: 1` 识别）。
- **`content`**：
  - `songs`（必填）：含 `live_difficulty_id` 的列表。
  - `phase2_at`（可选）：阶段 2 切换时间戳（Unix 秒或带时区 ISO-8601），默认等于 `schedule.start_at`。

```json
{
  "schema_version": 2,
  "event_type": "score_match",
  "event_id": 202,
  "instance_key": "sm-202612-r1",
  "name": "第2回 Score Match",
  "description": "四人同曲竞技；活动PT与SMpt分别排名。",
  "member_category": 1,
  "schedule": {
    "open_at": "2026-12-10T00:00:00+09:00",
    "start_at": "2026-12-10T01:00:00+09:00",
    "end_at": "2026-12-15T01:00:00+09:00",
    "settle_until": "2026-12-15T01:10:00+09:00",
    "close_at": "2026-12-17T01:00:00+09:00"
  },
  "presentation": {
    "art_key": "sif006-first-sm-art-r2"
  },
  "cheer_units": [],
  "rule_preset": "../presets/score_match_default.json",
  "rules_override": {
    "initial_rating": 1000
  },
  "content": {
    "phase2_at": "2026-12-12T01:00:00+09:00",
    "songs": [
      { "live_difficulty_id": 208 },
      { "live_difficulty_id": 209 }
    ]
  }
}
```

#### 3) Medley Festival (`event_type: "medley_festival"`)

- **`schedule`**：除 5 个通用时间点外，可附加可选 `claim_until`（排名领奖截止，默认等于 `close_at`）。
- **`presentation`（对应 `medley_config.Assets`）**：
  - `banner`（必填，须在 `files` 内）、`background`（必填，须在 `files` 内）、`title`（必填，须在 `files` 内）、`bgm_id`（必填非负整数）、`files`（必填，键为 `"assets/..."` 相对路径，值为 64 位小写 hex SHA-256）、`binding_verified`（可选布尔，默认 `false`）。
- **`client_gate`**：可选 `native_test_revision`（匹配 `^[a-z0-9.-]+$`，例如 `"mf-jp01-r1"`，用于门控并触发 `mf_downloads` 下载包）。
- **`content`**：
  - `songs`（必填）：含 `live_difficulty_id` 的列表，需满足各属性与难度组合的曲目数量下限。
  - `rewards`（可选，默认 `[]`）：累计 PT 奖励列表（`medley_config.Reward`）。
  - `rank_rewards`（可选，默认 `[]`）：PT/Score 排名奖励列表（`medley_config.RankReward`；非空时规则 `rank_policy` 必须为 `"pt_and_main_score_competition_claim"`）。

```json
{
  "schema_version": 2,
  "event_type": "medley_festival",
  "event_id": 203,
  "instance_key": "mf-202612-r1",
  "name": "第2回 Medley Festival",
  "description": "最多三曲连奏。",
  "member_category": 1,
  "schedule": {
    "open_at": "2026-12-10T00:00:00+09:00",
    "start_at": "2026-12-10T01:00:00+09:00",
    "end_at": "2026-12-15T01:00:00+09:00",
    "settle_until": "2026-12-15T02:00:00+09:00",
    "claim_until": "2026-12-17T01:00:00+09:00",
    "close_at": "2026-12-17T01:00:00+09:00"
  },
  "client_gate": {
    "native_test_revision": "mf-jp01-r1"
  },
  "presentation": {
    "banner": "assets/image/event/mf_banner.png",
    "background": "assets/image/event/mf_bg.png",
    "title": "assets/image/event/mf_title.png",
    "bgm_id": 1,
    "files": {
      "assets/image/event/mf_banner.png": "0000000000000000000000000000000000000000000000000000000000000000",
      "assets/image/event/mf_bg.png": "1111111111111111111111111111111111111111111111111111111111111111",
      "assets/image/event/mf_title.png": "2222222222222222222222222222222222222222222222222222222222222222"
    }
  },
  "cheer_units": [],
  "rule_preset": "../presets/medley_default.json",
  "rules_override": {
    "encore_enabled": false
  },
  "content": {
    "songs": [
      { "live_difficulty_id": 2001 }
    ],
    "rewards": [],
    "rank_rewards": []
  }
}
```
> 注：上例仅示意结构；实际部署 MF 时 `content.songs` 必须包含每个出现属性与配置难度至少 3 首（无安可）或 4 首（含安可）不同曲目，且 `files` 中须填写真实 64 位 SHA-256。

#### 4) Team Duty (`event_type: "team_duty"`)

- **`presentation`**：
  - `banner_asset`（必填）：`compile_event()` 直接读取。
  - `asset_bgm_id`、`minimum_asset_revision`、`legacy_asset_bgm_id`（运行时 `duty/top` 调用 `team_duty.presentation_bgm()` 时必读）：如果省略，进入活动首页时会触发 `KeyError`。
- **`client_gate`**：可选 `minimum_song_asset_revision`（整数，默认 `0`，要求客户端请求中的 `team_duty_assets >= minimum_song_asset_revision`）。
- **`content`**：
  - `songs`（必填）：含 `live_difficulty_id` 的列表。
  - `assets`（可选）：外部 `assets_data` JSON 路径；**省略时由 `duty_asset()` 自动从 `live.db` + `resources/beatmaps/` 生成**。
  - `content_manifest`（可选）：外部内容下载清单 JSON 路径（对应 `content_package`，需与 `instance_key` 一致）。
  - `options`（可选）：透传到 `event.options` 的运行开关，常用字段包括 `rewards_enabled`（`bool`）、`dynamic_bots`（`bool`）、`public_wait_seconds`（`int`）、`free_play`（`bool`）、`banner_id`（`int`）。

```json
{
  "schema_version": 2,
  "event_type": "team_duty",
  "event_id": 204,
  "instance_key": "team-duty-202612-r1",
  "name": "第2回 友情大合战",
  "description": "四人协作达成任务，积累活动PT和共同目标分数，领取活动奖励。",
  "member_category": 1,
  "schedule": {
    "open_at": "2026-12-10T00:00:00+09:00",
    "start_at": "2026-12-10T01:00:00+09:00",
    "end_at": "2026-12-15T01:00:00+09:00",
    "settle_until": "2026-12-15T01:07:00+09:00",
    "close_at": "2026-12-16T01:00:00+09:00"
  },
  "client_gate": {
    "minimum_song_asset_revision": 2
  },
  "presentation": {
    "banner_asset": "assets/image/event/art_20261202/coop_banner.png",
    "asset_bgm_id": 201,
    "minimum_asset_revision": 2,
    "legacy_asset_bgm_id": 1
  },
  "cheer_units": [],
  "rule_preset": "../presets/team_duty_default.json",
  "rules_override": {
    "public_wait": 45
  },
  "content": {
    "options": {
      "rewards_enabled": true,
      "dynamic_bots": true,
      "public_wait_seconds": 40
    },
    "songs": [
      { "live_difficulty_id": 690399 },
      { "live_difficulty_id": 690400 }
    ]
  }
}
```

---

## 4. v1 存量兼容格式与 `.mfpack` 单 JSON 化

### 4.1 为什么存量实例必须保持不可变规则哈希

四套活动引擎均会在实例首次注册到主数据库时写入不可变规则摘要，并在后续每次运行期读取、房间匹配或结算时强校验该哈希；一旦配置被改动导致摘要不一致，对应引擎会立即报错拒绝执行，防止同一期次下不同玩家的计分公式、曲池或奖励表发生分裂：

| 引擎 | 数据库表与哈希字段 | 校验位置与计算方式 |
| :--- | :--- | :--- |
| **Marathon** | `sif005_period.rule_hash` | `npps4/system/marathon.py` 中的 `register_period()`：`sha256(marathon.dump(rule))`，不一致时抛出 `SIF005: published rules changed; create a new period key instead`。 |
| **Score Match** | `sif006_event.rule_hash`（及 `sif006_room.rule_hash`） | `npps4/system/score_match_ranking.py` 中的 `register_event()`：复制规则并移除 `"enabled"` 后计算 `sha256(score_match.dump(value))`，不一致时拒绝；匹配房间亦按 `rule_hash` 隔离。 |
| **Medley Festival** | `mf_event_state.package_sha256` | `npps4/system/medley/engine.py`：以 `Package.sha256`（即 `digest({"event": ..., "rules": ...})`）绑定实例与会话快照；除 `can_replace_guest_template()` 明确允许的历史平滑演进路径外，其余变更均被拒绝。 |
| **Team Duty** | `team_duty_event.rule_hash` | `npps4/system/team_duty_rooms.py` 中的 `Rooms._lock()`：计算 `team_duty_rules.Rules.digest()`，不一致时抛出 `DutyError("published instance rules are immutable; use a new instance")`。 |

### 4.2 v1 零中断迁移机制

`schedule.py` 的 `legacy(kind, path, options)` 为正在运行或已结算的存量活动提供零中断桥接：
- **Marathon**：直接调用 `marathon.load_policy(path)`，将 `periods[]` 中每个历史 `rule` 原样作为 `Event.rules` 挂入调度器（并按 `selected_period_key` / `hidden_period_keys` 计算 `enabled`），`marathon.dump(ev.rules)` 字节级不变。
- **Score Match**：直接读取原 JSON（如 `score_match_zero_20261121.json`）作为 `Event.rules`，移除 `enabled` 后的哈希与历史完全一致；`Window.settle_until` 取 `min(close, end + finish_grace_seconds)`。
- **Team Duty**：读取 `data["policy"]` 并经 `team_duty_rules.Rules.model_validate_json()` 校验，`Rules.digest()` 保持不变；默认将 `banner_asset` 绑定为 `assets/image/event/art_20261202/coop_banner.png`，并挂载条目传入的 `assets`、`content_manifest` 等 `options`；窗口 `open_at = max(0, policy.start - 1)`、`close_at = policy.end + 86400`。
- **Medley Festival**：统一调用 `medley/catalog.py` 的 `load_package(path)` 解析为 `medley_config.Package`。

### 4.3 Medley Festival `.mfpack` 单 JSON 化

`resources/events/medley_51376/jp-037.json` 是从原 `.mfpack` 归档（`jp-037.mfpack`）无损转换而来的单文件 JSON 格式：

- **原 `.mfpack` 结构**：ZIP 压缩包，内含 `event.json`、`rules.json`、`manifest.json`（含 `schema_version: 1` 与 `sha256: package.sha256`）以及 `assets/*` 二进制资源，由 `medley/archive.py` 的 `import_package()` 读取并校验每个资源文件 SHA-256。
- **新单 JSON 结构**：顶层仅包含 `"event"` 和 `"rules"` 两个 JSON 对象，分别对应原 `event.json` 与 `rules.json` 的内容：

```json
{
  "event": { ... },
  "rules": { ... }
}
```

- **加载与哈希等价性**：
  - `npps4/system/medley/catalog.py` 的 `load_package(path)` 按后缀自动分流：`.mfpack` 走 `archive.import_package(path)[0]`，`.json` 走 `config.Package.restore(schedule.read(path))`。
  - 由于 `Package.sha256` 仅由 `Package.snapshot()`（即 `{"event": ..., "rules": ...}`，当 `rank_rewards` 为空时剔除 `rank_rewards`）经 `digest()` 计算得出，因此 `jp-037.json` 与 `jp-037.mfpack` 产出的 `Package.sha256` 完全一致，运行中可无缝替换而不会触发 `mf_event_state.package_sha256` 校验失败。

---

## 5. 运维操作指南

### 5.1 新增一期 v2 活动

1. **规划唯一标识与时间窗**：
   - 分配全局不重复的 `event_id`（正整数）和 `instance_key`（建议含类型与期次标识，如 `"sm-202612-r1"`）。
   - 确认时间满足 `open_at <= start_at < end_at <= settle_until <= close_at`；若是 Marathon，确认 `[start_at, end_at)` 与其他启用 Marathon 期次不重叠。
2. **检查曲目与预设**：
   - 从 `resources/events/presets/` 选择对应预设；如需调整倍率、奖励或等待时间，只写入 `rules_override`。
   - 确保 `content.songs[]` 中的 `live_difficulty_id` 存在于服务端使用的 `live.db`（及对应 `resources/beatmaps/*.json`）；若是 `free_live_m` 曲目，记得给 Marathon 补 `cost`、给 Team Duty 补 `lp`；Team Duty 若缺 `live_time_m` 数据还需显式补 `duration`。
   - 若为 Team Duty，确认 `presentation` 中同时包含 `banner_asset`、`asset_bgm_id`、`minimum_asset_revision`、`legacy_asset_bgm_id`，且同难度下所有曲目 `lp` 相同。
   - 若为 Medley Festival，确认曲池内每属性×每难度满足至少 3 首（或开启安可时 4 首）不同歌曲。
3. **注册到调度表并预校验**：
   - 将独立 v2 JSON 写入 `resources/events/` 子目录并在 `config.toml` 所指调度表的 `events[]` 中添加 `{"path": "..."}`（或直接内联）。
   - 若涉及 MF 客户端资源门控需通过 `server_info.json` 下发，同时在条目或 v2 文件中配置 `server_info_instance`。
   - 启动/测试前可通过执行调度器加载与单测（如 `python -m unittest tests.test_event_scheduler`）验证无 `ValueError` 后再重启服务进程。

### 5.2 下线或归档旧活动

1. **仍在 `SETTLING` / `RESULTS`（或 MF `claim_until` 领奖期）的活动**：
   - **不要立即删除或设 `enabled: false`**。应保留其在调度表中，由 `Window.phase(now)` 在到达 `close_at` 后自动转为 `hidden`。
   - 提前隐藏会导致玩家无法查看最终榜单或领取结果页奖励。
2. **已过 `close_at` 的历史活动**：
   - 此时活动对玩家已自动不可见；若需整理调度表，可将调度表条目改为 `"enabled": false` 或从当前 `events[]` 移除（建议同时保留原始配置备份以便审计）。
   - **保留数据库表记录**：切勿手工删除 `sif005_period`、`sif006_event`、`mf_event_state`、`team_duty_event` 等表中的历史记录，否则会破坏玩家历史战绩与奖励账本外键/追溯关系。

### 5.3 运维注意事项

- **严禁修改已上线实例的规则字段**：一旦玩家进入活动并在数据库落入 `rule_hash` / `package_sha256`，任何影响规则摘要的修改（曲目、PT 倍率、LP、奖励表等）都会导致引擎拒绝服务。若必须调整规则，**务必启用新的 `instance_key`（及对应 `event_id`）开新期次**。
- **修改配置后必须重启服务进程**：`schedule.load()` 与 `marathon.load_policy()` 均带有 `@functools.lru_cache`，且 `npps4/run/app.py` 在模块导入阶段读取 `schedule.current()`；热改 JSON 文件不会在运行中自动生效。
- **留意 `server_info` 磁盘缓存**：`svinfo.generate_server_info()` 会按 `get_hash_key()`（包含 `test_instance()`）在 `<data_directory>/server_info/<sha1>.zip` 缓存打包文件；若变更了 MF `server_info_instance`，哈希会自动变化生成新文件，但客户端仍需重新请求 `download/update` 获取最新 `server_info`。
- **Marathon 首页资源确认的状态特性**：在未对 `event_home` 做数据库持久化之前，重启服务端会导致当前在线会话的 Marathon `home_asset` 暂时回退为空，直到客户端重新触发登录下载确认。
