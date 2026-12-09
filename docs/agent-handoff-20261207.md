# NPPS4 服务端交接 — 2026-12-07

> 当前部署请先看 [2026-12-09 活动配置补同步](current-events-20261209.md)。本文保留 12 月 7 日快照；下面的旧活动截止时间、MF 环境变量入口已由统一日程取代。

本次交接同步当前本地服务端实现、公开玩法配置、活动资源、数据库迁移和回归测试。最新已找到的客户端为 **Android/iOS 0.5.20**；这不是“全部问题已验收”的声明。接手 agent 先读本文件、根目录 `AGENTS.md`、`docs/client-release-checks.txt` 和 `docs/client-backlog-20261207.json`。

## 交付边界

- 原远端基线：`a381243`，主要停留在 2026-11-14 的配置共享。此次补入后续 SM、MF、协力、饰品等配套服务端实现。
- `config.local-test.sample.toml` 是当前本地配置的脱敏副本；实际 `config.toml` 不上传。当前本地玩家库使用 SQLite，旧样例的 PostgreSQL 不再代表本机现状。
- 不共享玩家库、`data.bak`、数据库备份、登录令牌、私人密钥、隧道状态、安装包和临时测速页。不要用他人的库覆盖自己的库。
- 本次不生成客户端，不重启现有服务器，不改变本机玩家数据。客户端补丁工作区及完整出包链并不随这次服务端提交发布；需要继续出包时向维护者取得 0.5.20 双端包、0.5.19 基线及对应补丁来源。
- 历史文档中的本机绝对路径、进程号和临时公网域名是当时证据，不能在新机器直接使用，也不是本次重新验证的结论。

## 配置加载：不要只复制 TOML

| 项目 | 实际入口 | 当前状态／注意事项 |
|---|---|---|
| 主配置 | `config.local-test.sample.toml` → 自己的 `config.toml` | 自己生成 secret，保留本机数据库、密钥与数据目录 |
| 玩家库 | `data/main.sqlite3` | 本地历史上切换为原 Test 玩家进度；账号数量以自己当前库为准，不从历史交接数字推定 |
| 客户端主数据 | `data/db`，下载提供者 | 与玩家库不同；Git 不含完整游戏数据库，需要兼容资源服务或自行准备 |
| 下载 | `external/retro_scouting_download.py` + n4dlapi | 当前共享样例保留公开资源服务地址；其可用性依赖外部服务 |
| 日替、课题、新手、好友、奖励蛋 | TOML 的 gameplay；`resources/master-overlays`、`resources/events/reward_egg_policy.json` | 04:00 北京时间切日、MASTER 挑战每天 10 次、好友邮件、每日普通招募等沿用当前值 |
| Marathon | `resources/events/marathon_rules.json` | 历史规则保留；当前选中期位于 hidden_period_keys，不应显示入口；勿为让入口出现而改写已登记活动 |
| Score Match | `gameplay.score_match_policy` → `resources/events/score_match_zero_20261121.json` | 事件 11，实例 `sif006-zero-20261121-r1`；不是示例 `score_match_rules.json` |
| 协力／友情大合战 | `resources/events/team_duty_test.json`，另见 content/assets/rewards/mission_drops 文件 | 直接由模块读取，不是 TOML 开关；事件 102，实例 `team-duty-v050-test-r1` |
| MF | 环境变量 `NPPS4_MF_PACKAGE_DIRECTORY` → `resources/events/medley_51376` | 包 `jp-037.mfpack`，实例 39；启动器自动设置，手动启动必须自己设置 |
| 下载资源与横幅 | `resources/events/*presentation*`、`static/event-art`、`static/event-presentations`、`static/score-match`、`static/team-duty`、`static/medley` | 代码、规则、版本号、下载 ZIP 必须成套；旧缓存也会影响真实加载 |

活动日期按快照原样保留。SM 已超过快照的比赛期；协力和 MF 的比赛截止时间为 Unix `1796594400`，MF 领奖/关闭时间为 `1797199200`。部署时按时区换算并检查当前阶段，**没有横幅不一定是代码缺失，也可能已经结束**。新开一期应使用新的实例及有效期，并确认奖励结算；不要直接重用历史实例来清空或重算进度。

## 接手部署（PowerShell）

以下在仓库根目录执行。Python 支持 3.12+，本次验证使用本机 Python 3.13。启动器约定虚拟环境目录名为 `venv`。

```powershell
python -m venv venv
& .\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# 仅新部署：已有 config.toml 时先合并差异，不要覆盖
Copy-Item .\config.local-test.sample.toml .\config.toml
& .\venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

把生成值写入 `config.toml` 的 `main.secret_key`，确认数据库 URL、资源服务和客户端协议密钥。示例使用仓库原有的公开默认协议私钥，不代表已获得私人生产密钥。随后：

```powershell
$env:NPPS4_MF_PACKAGE_DIRECTORY = (Resolve-Path .\resources\events\medley_51376).Path
& .\venv\Scripts\python.exe -m npps4 run --host 127.0.0.1 --port 51376
```

首启会执行迁移。已有玩家库先停写并做可恢复备份；SQLite 在线备份应使用 SQLite backup API，不能只复制正在写入的主文件而丢弃 WAL。不要运行清库、重导入或 downgrade 来排错。

另一终端可执行 `cloudflared tunnel --url http://127.0.0.1:51376`。也可使用 `Start-Test-Server.cmd`／`Stop-Test-Server.cmd`，启动器复用本仓库已有进程，并准备 Cloudflare 和 Serveo 入口；Cloudflare 可放 `data/tools/cloudflared.exe` 或使用 `NPPS4_CLOUDFLARED`。备用通道依赖本机 SSH，详见 `docs/alternate-entry.txt`。临时域名由本次启动生成，不复制维护者的旧域名。

`Online-Monitor.cmd` 及 `docs/online-monitor.txt` 提供本机监测。监测/公网 HTTP 健康检查不等同于真实游戏登录、下载和结算验收。

## 数据库与事务

当前迁移链 head 为 `ace019120301`。新增/扩展范围包括：SM 房间与报名/排名/发奖记录、协力房间/扣费/共同目标/领奖记录、MF 会话与任务、随机歌曲、玩家印章设置、饰品库存与装备/请求回执。准确列名以 `npps4/alembic/versions/` 中相应迁移为准。

本次隔离新库已执行 `alembic upgrade head`；旧 PostgreSQL 迁移工具漏掉独立的 MF/协力元数据，本次已修正并通过结构回归；不代表每一种旧生产库都已演练升级。升级已有库要先在副本运行迁移，再检查账户、累计 PT、排行榜、领取凭据和活动实例。不要删除旧活动表或旧领奖回执。

`BasicSchoolIdolContext` 统一控制 commit/rollback；玩法函数只在需要时 flush，不自行提交。重试与断线恢复必须沿用请求回执和发奖去重，不能通过重发奖励修复展示问题。

## 开发进度与证据入口

| 区域 | 已有实现／本次同步 | 验收边界与后续事项 |
|---|---|---|
| 基础玩法 | 日替 MASTER 筛选/随机、歌曲课题奖励、排行榜、教程重试、好友和邮件、登录锁与批量查询 | 保留此前修复，检查实际资源下载覆盖；参考对应 `tests/test_daily_*`、`test_social.py`、`test_live_*` |
| SM | 匹配、补位、选队、计分、双榜、结算重试/恢复、资源发布 | `docs/score-match-first-event.md`；部分低难度 SMpt/失败 PT 与反作弊仍为测试规则，未当作官方复刻验收 |
| MF | 活动包导入、连续演唱会、任务、PT 与排名奖励、编排/应援、结算 | `npps4/system/medley`、`tools/medley`、`tests/test_medley_*`；见下方 CLIENT-034/035 |
| 协力 | 原版第一期 18 首/90 谱面、57 档 PT 奖励、两类排名、机器人、公私房、应援、共同目标 | `docs/team-duty-first-round-deployment-20261202.txt`；共同目标为累计每 1 亿一档，10 亿完成十档，不是各阶段独立清零 |
| 协力后续修复 | EX/全难度入口、半 PT 应援、社员容量、奖励展示、并行入口、私房满员拒绝、房主未准备后其他成员继续 | `docs/team-duty-*-20261203.txt` 和 `docs/team-duty-private-*-20261204.txt`；接口测试与真机结果必须分开 |
| 饰品 | `game/accessory.py`、`system/accessory.py`、数据库迁移；0.5.20 客户端集成 | CLIENT-033 仍标手机待验；不要假定所有设备界面、材料和装备流程已验收 |
| 客户端 0.5.20 | 001–033 的本地待办已记录为合入，包括个人简介、汉化、MASTER 标签、iOS 自定义地址、奖励蛋次序和协力入口 | 记录状态均为 `INTEGRATED_0.5.20_PHONE_ACCEPTANCE_PENDING`，不等于手机全通过 |
| 运维 | 一键开关服、双入口、在线人数监测 | 备用通道游戏使用及网络稳定性仍需用户验证；不要暴露本机状态/SSH 私钥 |

## 未完成／重新打开的问题（优先接手）

完整 35 项摘要见 `docs/client-backlog-20261207.json`，不要仅查看最后一项。

1. **CLIENT-034**：MF 任意挑战应援社员被吃掉/重复使用后，旧队伍可能引用已不存在的社员并触发 `getBonus`。台账记录为服务端代码已应用，客户端保护仍待合入及设备测试。
2. **CLIENT-035**：MF 连续游玩后普通奖励箱三连点跳过失效，重开游戏可恢复。当前是跨会话流程候选，仍待设备诊断，不能写成已解决。
3. **跨活动结算返回横幅**：SM、MF 均有历史报告。结算回主菜单，保持登录，分别检查首页轮播与底部活动列表，点击进入当期活动；只有重登后恢复仍算失败。覆盖无协议标记请求、服务重启、缓存过期、旧下载覆盖、并行活动，逐活动比对 banner/eventList/schedule 的 ID、有效期和真实图片。不能以 MF 通过推定 SM 通过。
4. **协力私房双端验收**：第五人满员拒绝、抢最后空位、房主选队中断、其他已准备成员补位开场并结算、房主重连、关闭与开场竞争；普通业务提示应可关闭并重试，不能跳维护/重启页，不能重复扣 LP。
5. 新安装与覆盖升级分别核对实际下载资源和旧缓存；包内 Lua 正确不代表设备实际加载了该 Lua。出现新崩溃先收日志、定位、补相邻回归，再出包。

本次只是同步服务端，不改变上述验收状态。任何测试替身都不能代表手机图形、音频、真实网络或多人同步已经通过。

## 验证与继续工作

本次独立快照的测试、迁移和配置核对结果见 `docs/handoff-validation-20261207.txt`。开始新工作前读取该文件的失败/跳过项；不要把历史通过数量累加成此次通过数量。

建议按模块独立进程执行回归，避免用例共享全局配置状态。执行 `python -m unittest discover -s tests -p test_team_duty.py`（其余模块同理）需要有效的测试配置（例如 `NPPS4_CONFIG=config.sample.toml`）及用例所要求的客户端主数据。生产 `config.toml` 不应用来跑隔离回归。完成修改后按 `docs/client-release-checks.txt` 保存逐阶段证据，再单独记录 Android/iOS 手机验收。

交接后的首要动作：使用自己的数据与配置部署；核对活动阶段和资源下载；验证登录、日替、好友、三类活动进入与完整结算；继续跟踪 034/035 和两处横幅回归。不得为了让测试通过而静默删掉待办或改成旧客户端资源。

### 复现当前服的离线回归配置

准备自己的客户端主数据于 `data/db/59.4`，不要从其他人的玩家库取测试账号。以下仅供隔离副本使用：

```powershell
$env:NPPS4_CONFIG = (Resolve-Path .\config.local-test.sample.toml).Path
$env:NPPS4_CONFIG_DOWNLOAD_BACKEND = 'none'
& .\venv\Scripts\python.exe -m unittest discover -s tests -p test_score_match.py
```

测试结束后清除这些测试环境变量，再按部署章节使用实际配置。历史 `config.sample.toml` 没有选中当前 SM 实例，无法用它验证当前实例与资源绑定的一致性。
