# 当前测试服活动配置补同步 — 2026-12-09

此前共享缺少 `schedule.51376.json`、`medley_51376/jp-037.v2.json`，MF/协力延长档期的改动也仅在本地。数据库 ZIP 只含数据库，不包含 `resources/events`，因此不能单独复现当前活动。本次补齐 Git 中的日程、引用文件、共享样例和 MF v2 专用谱面编号兼容代码。

## 部署入口

已有部署保留自己的数据库、密钥和其他配置，只核对以下配置项：

```toml
[gameplay]
event_schedule = "resources/events/schedule.51376.json"
```

从仓库根目录启动；新部署可参考 `config.local-test.sample.toml`。需要兼容的 `data/db/59.4` 游戏主数据库。活动由统一日程加载，不再依赖历史文档中的 MF 包目录环境变量。Gist 中的当前完整配置已经引用此日程；此前缺的是仓库中的引用文件。

## 此次同步的当前状态

| 活动 | ID／实例 | 2026-12-09 阶段 | 当前入口 |
|---|---|---|---|
| Medley Festival 第一期 | 39；保留 JP-037 历史期次键 | active | `medley_51376/jp-037.v2.json` |
| 友情大合战／协力 | 102；`team-duty-v050-test-r1` | active | `team_duty_test.json` 及其 assets/content 清单 |
| Score Match | 11；`sif006-zero-20261121-r1` | hidden（已结束） | `score_match_zero_20261121.json` |
| Marathon 历史期 | 1、2 | hidden | `marathon_rules.json` |

MF 和协力比赛窗口保留本机现有设置：开始 `2026-12-04T22:00:00Z`，结束 `2036-12-31T22:00:00Z`。这是长期测试档期，不是新增一期活动，也没有重置任何玩家进度。MF 领奖／关闭时间为 `2037-01-07T22:00:00Z`。保留 event ID、实例键、奖励、应援与谱面内容，不重新导入玩家库或重发奖励。

MF v2 中部分活动专用 `live_difficulty_id` 在普通曲表中没有记录，编译器须根据显式 `live_setting_id` 查询主数据并读取真实谱面。该兼容修复及回归随配置一起提交。v2、旧单 JSON 和 `.mfpack` 的 Package SHA-256 应相同，见验证记录。

## 验证与边界

结果见 `current-events-validation-20261209.txt`。验证在独立 Git 工作副本进行，只复制游戏主数据库；未连接生产玩家库，未迁移、清库或重启现有服务。

当前原工作区的 CF 开发、MF 编排记忆/结算相关改动和启动器调整仍由原开发流程继续处理，本次只同步复现当前活动日程所必需的修改。未生成 APK/IPA。手机端结算后首页轮播、底部活动列表、真实下载/旧缓存及多人流程仍需分别验收，不能用接口测试替代。此前交接待办仍有效。
