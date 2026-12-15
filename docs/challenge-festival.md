# Challenge Festival 1

## Scope and provenance

The first Japanese Challenge Festival uses client event ID **69**, category **4** and revision `cf-jp01-0521-r1`. The historical event index is 67. The 0.6.1 client includes the transport, course restrictions and artwork. The shared schedule stays unchanged. Selecting CF requires a separate schedule and the SQLite schema below.

- [Moegirl, first Challenge Festival](https://zh.moegirl.org.cn/LoveLive!学园偶像祭/第一次_Challenge_Festival) (archived revision 8096800) provides the two upper course pools. Of 80 entries, 76 match exactly. Four use the playable chart's combo count. [First-edition records](https://w.atwiki.jp/lovelive-sif/pages/629.html) and [supplemental records](https://w.atwiki.jp/lovelive-sif/pages/631.html) support reward and combination rules.
- The lower two pools use 12 entries from [contemporary intermediate reports](https://xn--hckp3ac2l023wu2ve.com/第1回チャレンジフェスティバル（チャレフェス）.html), including two inferred abbreviations. The remaining 68 use lower-difficulty charts from the corresponding or adjacent rounds. See [the per-chart crosswalk](challenge-festival-charts.csv) for all 160 slots and their hashes. The historical evidence file `resources/events/challenge_first_sources.json` is incomplete by design. Only `challenge_first_0521.json` is the runtime template.
- Four courses cost 5/10/15/25 LP per round. Each has five rounds and eight choices per round. This edition uses single LP and PT rewards only. Score ranking is disabled.
- Guest probabilities are server estimates. Each of three slots rolls independently at 25%, 32.5%, 40%, 47.5% or 55% in rounds 1 through 5. Selection is uniform among eligible costumes, excluding members already drawn. Box weights, box contents and base coin and bond values also include server-defined values.

## Database prerequisite

Use a backup or isolated test database. Gameplay currently requires SQLite. Registering metadata alone does not create the tables on an existing installation. The maintainer supplies the reviewed Alembic revision per [CONTRIBUTE.md](../CONTRIBUTE.md). On a development copy at the previous head, run `alembic revision --autogenerate -m "challenge festival"`, inspect the operations, then run `alembic upgrade head` and `alembic check`. On deployments use the published revision. Never generate a competing revision on a running server.

| New table | Columns |
| --- | --- |
| cf_actor | user_id, revision, active_session |
| cf_instance | event_id, digest, snapshot, revision, ranking_frozen |
| cf_progress | event_id, user_id, pt, best_score, plays |
| cf_session | id, user_id, event_id, state, course_id, round, snapshot, rounds, response |
| cf_receipt | user_id, event_id, action, operation_id, digest, response |
| cf_reward_ledger | event_id, user_id, key, delivery |
| cf_ranking | event_id, user_id, pt, score, pt_rank, score_rank |

Two indexes cover `cf_session.user_id` and `cf_session.event_id`. Existing columns are unchanged. The PostgreSQL copy tool checks the schema for the checked-out Alembic head. Its metadata support does not enable CF gameplay on PostgreSQL.

## Prepare the test instance

From the server root with Python 3.12+ and project dependencies, supply the operator's 0.6.1 common assets or the encrypted `localization/mf_11/db/event/event_common.db_` file. This example reproduces the December test window.

```sh
python -m scripts.prepare_cf_0521_schedule --assets /path/to/common-assets.zip --start 2026-12-10T12:38:48-08:00 --cf-only
```

The command writes separate `resources/events/cf-69-1796935128.json` and `resources/events/schedule-with-cf-1796935128.json` files plus a package under `static/challenge/`. The generated files are local deployment outputs. The example retains the github-51376 server identity and disables other events in the generated copy. Omit `--cf-only` to retain concurrent events. Timing uses ten competition days, one hour of settlement and a close five days after competition ends.

The native client checks its own calendar after a banner tap. A stale calendar may reject an event visible in all three server selectors. The tool verifies the JP baseline and updates only the open, start, end and close dates for ID 69 in JST. Its package ID is derived from the patched database. ZIP metadata can affect the archive digest. Always deploy the generated manifest and ZIP together.

Select the generated file via `[gameplay].event_schedule` only after confirming the schema and static file availability. Keep the original schedule for rollback. The first write locks the instance digest. Do not change dates or rules under a recorded ID. For a new test window use an isolated database without existing ID 69 progress. To disable the event, restore the previous schedule and retain the data.

## Checks

- Confirm `gdpr/get` captures the client revision before the markerless type-5 `download/event`. Fetch the offered ZIP, verify its size and SHA-256, then repeat with the installed package excluded. An incompatible marker must revoke the receipt. A different login must not inherit it.
- Compare `banner/bannerList`, `event/eventList`, `live/schedule`, `challenge/challengeInfo` and `challenge/top`. Verify event 69 and its dates on the test schedule. Repeat after five rounds, settlement, cache expiry and restart without re-login.
- The automated suite covers database recovery, retry safety, ranks, downloads, selector refreshes and concurrent events. Follow [client release checks](client-release-checks.txt) on both platforms. Test clean installs and upgrades with old downloads, both banner taps, live interruption and return to the menu. Repeat separately for MF and Score Match. Offline results cannot establish which resources a device loaded.
