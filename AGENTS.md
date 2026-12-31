# NPPS4 agent guide

NPPS4 is a Python 3.12+ FastAPI server for the discontinued Love Live! School Idol Festival game.

## Where to work

- `npps4/game/`: game client endpoints, usually one module per feature; request/response models live in the endpoint module or `game/models.py`. `game/__init__.py` imports endpoint modules to register them.
- `npps4/system/`: reusable gameplay and account logic called by endpoints and `external/` scripts. Treat public functions here as compatibility contracts for those scripts.
- `npps4/idol/`: game request routing (`core.py`), request contexts and transaction lifecycle (`session.py`), database session access (`database.py`), and cache/error helpers.
- `npps4/db/`: SQLAlchemy tables; `main.py` defines server-owned data, while other modules map client game data. `npps4/alembic/` contains main database migrations.
- `npps4/data/schema.py`: structured server data models; `resources/server_data.json` and `resources/server_data_schema.json`: server data and its JSON schema. `npps4/config/` handles runtime configuration; `npps4/download/` selects and implements game file providers.
- `npps4/app/`: FastAPI app and routers; `npps4/run/`: launch entry points and router assembly. `npps4/webview/` serves game-facing HTML using root `templates/` and `static/`; `npps4/webui/` is the administrative UI with its own assets.
- `npps4/static_assets/`: standalone local overlay store (`overlay_store.py`), built-in incremental compilers (`compiler.py`, `compile_{units,items,songs,events}.py`, `event_artwork.py`), cached dual-layer WebP preview builder (`previews.py`), shared PNG validation (`png_validation.py`), and release fetcher / config validator CLI (`fetch.py`, retained for non-Docker local setups). `scripts/build_image.py` is the single push-free build entry point for `Dockerfile` (shared by local staging exports and `ci-docker.yml`).
- `npps4/admin_api/`: standalone Admin API managing staged edits in `data/overlays.sqlite` and Global Apply endpoints (`overlays.py`); mutations use monotonic integer `expected_revision` locking (`409` on conflict).
- `external/`: public-domain gameplay scripts; `resources/beatmaps/`: game beatmaps; `resources/song_reward_templates.json`: default song reward templates; `npps4/serialcode/`: serial code handling; `npps4/scriptutils/` and root `scripts/`: script helpers and maintenance tools.

## Rules

- Follow `CONTRIBUTE.md`: format Python with Black at 120 columns. Group imports as standard library, third party, project-relative modules, then `typing`; sort each group. Use `import module` for standard library and third party packages, and import whole project modules with relative `from ... import module`. Type function parameters; use Python 3.12 generic syntax and `collections.abc` for collection protocols.
- Never commit or roll back a database transaction inside gameplay or system functions. The `BasicSchoolIdolContext` manager in `npps4/idol/session.py` owns commit, rollback, and cleanup; use `await context.db.main.flush()` when pending writes must reach the database before context exit.
- For main database schema changes, follow `CONTRIBUTE.md`: tell the human which tables/fields changed.
- Server setup and runtime requirements are in `README.md`; database breaking changes are tracked in `DBBREAKAGE.md`. Do not assume a local config, private key, or client game database exists.

## Workflow

- For every event, test both banners after settlement without logging in again. Follow item 2 of docs/client-release-checks.txt, including markerless refreshes, loss of in-memory state and actual downloaded artwork. MF and Score Match have both lost their entries this way. Track each event separately.

- Before generating an event client installer, follow `docs/client-release-checks.txt` and save the applicable per-stage results. The user explicitly requested this on 2026-11-25; distinguish native-device checks from Lua/engine-boundary simulation.
- Agents may inspect files and write code. Due to sandbox constraints, the human might need to run most project commands manually, especially Black formatting and Alembic migrations. Give the exact commands needed and state which checks were not run; do not claim manual commands passed.

## Current handoff

- `static_assets.overlay_db` (default `data/overlays.sqlite`) is a standalone WAL-mode SQLite database decoupled from `[database].url`; store only structured `overlay_entries`, canonical uploaded source `blobs`, and retained `applied_snapshots` there (never compiled `.texb`/`.zip` outputs or WebP previews). Missing or empty `overlays.sqlite` falls back to unmodified `static_assets.base_dir`.
- Keep immutable `static_assets.base_dir` (`NPPS4-base-assets` `v*-resources`) separate from disposable `static_assets.compiled_dir` (default `data/compiled`); never place symlinks inside resolved release directories (use hardlinks with copy fallback on `EXDEV`).
- Event deployments load `schedule.json` and `client/` dynamically from `config.event_directory()` (`compiled_dir/current/events`, falling back to `base_dir/events`). Historical catalogs under `tests/fixtures/events/` are for regression tests only.
- Compiled generation swaps hot-reload across all four domains without restarting `npps4`; `GET /event-health` actively validates runtime loaders across `units`, `items`, `songs`, and `events` (returning `503` on failure to trigger `compiler.py` rollback). `restart_token_file` has been removed (legacy TOML entries remain ignored by Pydantic defaults).

- Before continuing shared Test development, read `docs/agent-handoff-20261207.md`, `docs/handoff-validation-20261207.txt` and the 35-item `docs/client-backlog-20261207.json`. Do not equate integration with device acceptance.
- Preserve player data, event receipts, current client build sources and validation evidence. Never copy a private config or database into a commit.
