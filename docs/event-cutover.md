# Static event cutover

Start with an empty event module and matching game, admin and watcher builds. Use `static_assets.dir` for the installed release. Keep the reward egg policy at `resources/reward_egg_policy.json`. Old schedules under tests are regression fixtures only.

1. During maintenance, block new sessions and drain active lives including training and AC. Stop game workers and administrators. Back up the deployment and databases and verify recovery on an offline copy.
2. Run `python tools/reset_event_progress.py PATH_TO_OFFLINE_SQLITE` for counts. Inspect the named event tables, shared receipts and negative Marathon clear IDs. Preserve normal player progress and inventory. The tool supports SQLite.
3. For a separately authorized cutover run `python tools/reset_event_progress.py PATH_TO_OFFLINE_SQLITE --apply-with-backup NEW_BACKUP_PATH`. Use a new file in a protected directory. The script creates an integrity-checked SQLite backup, deletes in a transaction and records a sibling .static_event_reset_v1 marker to prevent repetition. Retain this marker. If interrupted at commit, compare the database and backup before deciding how to recover.
4. Install the empty bundle. Verify `/event-health`, the installed schedule, accounts, assets and existing mail before reopening. Restore matching application, resources and database backups during maintenance if verification fails. Normal resource rollback never restores player databases.

For subsequent publications, use the authenticated editor. Watcher health checks compare the loaded release revision before unblocking requests and background settlement. A failed revision stays quarantined. Inspect event-status.json and submit a corrected release. When the game and admin run separately they must share EVENT_STOP_FILE. Keep it outside public resource paths.
