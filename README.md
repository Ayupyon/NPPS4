Null-Pointer Private Server: Revisited
=====

[![Python: 3.14](https://img.shields.io/badge/Python-3.14-blue)](https://www.python.org/)
[![Static Type Checker: Pyright](https://img.shields.io/badge/Static%20Type%20Checker-Pyright-CEB98F)](https://www.npmjs.com/package/pyright)
[![Code Style: Black](https://img.shields.io/badge/Code%20Style-Black-000000.svg)](https://black.readthedocs.io/)
[Build workflow](.github/workflows/main.yml) · [Image workflow](.github/workflows/ci-docker.yml)

WIP SIF1 v9.11 private server written in Python 3.12+ using FastAPI.

Notes
-----

* This project is currently in need of funding.

* Database schema changes constantly. Expect frequent database wipes.

Requirements
-----

NPPS4 supports Python 3.12 and later. Python 3.11 and earlier is not supported. Built-in static-asset compilers and preview encoders depend on `Pillow>=11.3,<14` (included in `requirements.txt`).

Install Manually
----

1. Install Python 3.12 or later.
2. Create virtual environment.
3. Activate it.
4. `pip install -r requirements.txt -r requirements-perf.txt`

Note: If you're using Termux, make sure to have Rust toolchain and remove `-r requirements-perf.txt`.

Development Environment
-----

From a local checkout, use Python 3.12 or later to create and activate a virtual environment:

```sh
python -m venv .venv
source .venv/bin/activate
```

On Windows PowerShell, activate it with `.venv\Scripts\Activate.ps1` instead.

Install the runtime dependencies and Black:

```sh
python -m pip install -r requirements-dev.txt
```

For the optional performance dependencies, also install `requirements-perf.txt` as described above.
To run the server, complete the configuration and client database setup in [Starting Up](#starting-up).

Follow [CONTRIBUTE.md](CONTRIBUTE.md) when making changes. Format Python files and check their formatting with:

```sh
python -m black -l 120 .
python -m black -l 120 --check .
```

The [Build workflow](.github/workflows/main.yml) also checks types with Pyright. Install Node.js and npm, then use its version constraint:

```sh
npm install -g 'pyright@>1.1.376||<1.1.376'
pyright
```

Versioned server images
-----

[ci-docker.yml](.github/workflows/ci-docker.yml) verifies pushes to `master`, pull requests targeting `master`, manual runs and pushes matching `v*`. It runs Black, Pyright, CI script tests, self-contained unit tests and isolated game server and Admin API startup checks. It then builds and smoke-tests a local `linux/amd64` image. Branch, PR and manual runs stop after verification.

Only a new, non-forced tag push can publish after these checks. Use `vX.Y.Z` with three decimal integers, no leading zeros except zero itself and no suffix (for example, `v1.2.3`). The publication job checks that the tag still resolves to the tested commit and that the exact GHCR version is unused. A moved tag, existing image or inconclusive lookup blocks publication. The job verifies both `linux/amd64` and `linux/arm64` in the image index, then publishes only the original version tag. It does not update `latest` or `master`. Protect tags and restrict registry writers separately to prevent changes outside CI.

To select a release, set `SERVER_IMAGE` to the full image reference from GHCR including its exact version tag. Inspect both platforms and record the digest before switching.

```sh
docker buildx imagetools inspect "$SERVER_IMAGE"
docker pull "$SERVER_IMAGE"
```

Choose a compatible `web-management` release independently. Back up the player database and export the overlay database before switching. Keep the previous verified image and web version together for recovery. Overlay rollback affects catalog data only. For `deploy` versions with `assets-init`, configure the exact server image, resource tag and web tag before starting. When migrating from a polling deployment, stop the old stack first and follow the deployment guide to prevent earlier services from replacing local files.

Starting Up
-----

Before starting the server, you need 3 things:
1. Create configuration file.
2. Get private key.
3. Get client game database.

### Create configuration file.

Copy out `config.sample.toml` to `config.toml` and adjust as needed. The file has extensive comments on each
configuration values.

For the shared local Test configuration and server development handoff (2026-12-07), read
[`docs/agent-handoff-20261207.md`](docs/agent-handoff-20261207.md) first.
Use [`config.local-test.sample.toml`](config.local-test.sample.toml) with your own secret and database.
The current sample uses SQLite; existing deployments must preserve their own data and keys.
Events load from `events/schedule.json` under the active `events` module (`compiled_dir/current/events`, falling back to `base_dir/events`). An installation without an event release starts with an empty schedule.
Historical event periods are preserved; deploying this snapshot does not open a new event.
Server source, event packages and migrations are included; player data and client installers are not.
See the handoff for pending device acceptance, client backlog and isolated validation results.

### Get private key.

> [!WARNING]
> A private key is required due to internal request-response verification done in the game.

#### Using provided private key

NPPS4 provides default private key which is used to develop other private servers by the community
and compatible with community-patched APK.

There's nothing to do to use this private key. This private key is used by default as per the sample configuration
key `main.server_private_key`.

The public key of the default server key is:
```
-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDE0RNd6047aeBirzVb61DolatY
YWpaEUIPugOIkobHDc9qVR5iliMLyC0ErXO1siLBwN+U3zaDVOa5uhXbiS7uYq5c
cpxComxTnZtcn/b+mKDpYWLaC0Gv7UoiT8rpNqN3Vko645usz9OFc4VciijsHGRP
XmmmoP6qykfI/vba8wIDAQAB
-----END PUBLIC KEY-----
```

#### Using your own private key

> [!IMPORTANT]
> The private key **must** be 1024-bit RSA stored in PEM format!

If you already have your existing private key, simply put them as `server_key.pem`.

To get the public key, run:

```
python make_server_key.py -p
```

#### Generating your own private key

To generate a new private key, run:

```sh
python make_server_key.py
```

The public key, for your game client will be printed to stdout in PEM format. Patch your game to use the
newly-provided public key.

### Get client game database.

There's 2 simple methods: Having local copy of SIF client files or loading it directly through internet.

#### Create local copy

First, follow the instruction at https://gist.github.com/ece4eb73b3396403c6a2f11610a783b8.

Then set the `download.backend` to `internal` and configure the `download.internal.archive_root` directory in the
configuration file to your local copy of SIF client files.

#### Loading directly from internet

Look at the URL in https://gist.github.com/ece4eb73b3396403c6a2f11610a783b8.

Set the `download.backend` to `n4dlapi` and configure `download.n4dlapi.server` to the URL writen in above gist (not
the gist itself).

Database
-----

Please consult [SQLAlchemy supported database backends](https://docs.sqlalchemy.org/en/20/dialects/index.html) for
more information. If in doubt, SQLite3 is a safe choice if you don't need performance as it's already a part of NPPS4
required dependencies.

Otherwise, install the additional dependencies depending on which backend you want to use. Ensure to install the 
"async" version of the database packages!

* SQLite3: `aiosqlite` (already installed)
* PostgreSQL: `asyncpg`
* MySQL/MariaDB: `asyncmy`

Running
-----

On Windows, double-click `Start-Test-Server.cmd` to start the local test server and a Cloudflare quick tunnel.
It uses this checkout's `venv` and `config.toml`, reuses an already running server/tunnel, and verifies the public
URL before displaying and copying it. It refuses to start on a port owned by another program. Launch attempts
are serialized to prevent duplicate starts when double-clicked repeatedly. Put `cloudflared.exe` in the repository
root, in `data/tools/`, on PATH, or set `NPPS4_CLOUDFLARED` to its full path. Logs, process identities and
`public-url.txt` are stored under the ignored `data/launcher/` directory. Closing the launcher window leaves
background services running. Double-click `Stop-Test-Server.cmd` to request a graceful server shutdown and then stop its recorded tunnel. It preserves player data and refuses to force-kill a server that has not finished exiting. Run `powershell -File scripts/stop-local-test.ps1 -CheckOnly` to inspect targets without stopping them. An already running server is reused without reloading edited code.
For manually started tunnels without a saved URL or `--logfile`, use the original tunnel window to find the URL;
the launcher reports this instead of starting another tunnel. No player database is copied or restored by the launcher;
a newly started server runs the project's normal startup migrations and fixes.

From the project directory, run the server. The command upgrades the database and applies data fixes before serving requests.
```sh
python -m npps4 run --host 0.0.0.0 --port 51376
```

For a multi-worker deployment, run the migrations and data fixes before launching Gunicorn. Event home ZIP
acknowledgments are held in worker memory. Use a single worker or keep each client session on the same worker
when event client resources are enabled.
```sh
alembic upgrade head
python -m npps4 script apply_fixes
pip install gunicorn uvicorn-worker # only needs to be done once

gunicorn --preload npps4.run.app:main -w 4 -k uvicorn_worker.UvicornWorker -b <your lan IP or 0.0.0.0>:51376
```

Private-server gameplay
-----

To carry over the extension launcher's gameplay settings, merge these entries into your existing `[gameplay]` section.
The event settings enable the bundled Marathon rules and client resources. Omit them for deployments that previously
had activity disabled.

```toml
[gameplay]
game_day_offset_minutes = 240
random_live_rotation_anchor = 1794254400
master_challenge_daily_limit = 10
daily_friend_scout = true
scout_audit = true
friend_mail = true
daily_clear_required_groups = { "20010015" = 13, "20010016" = 113 }
daily_clear_bonus_loveca = { "20010015" = 1, "20010016" = 1, "20010017" = 1 }
block_fragment_achievement_claims = true
starter_unit_numbers = [937, 938, 939, 940, 941, 942, 943, 944, 945, 946, 947, 948, 949, 950, 951, 952, 953, 954]
starter_post_tutorial_gold = 1000000
reward_egg_policy = "resources/reward_egg_policy.json"
event_client_resources = true
```

For retro scouting artwork, set `backend = "custom"` under `[download]` and
`file = "external/retro_scouting_download.py"` under `[download.custom]`. The provider uses your
`[download.n4dlapi]` settings for upstream files and client databases.

Before switching the running service, back up the deployment database and rehearse startup on a copy.
Point a separate config file at the copy, then run
`NPPS4_CONFIG=rehearsal.toml python -m npps4 run --host 127.0.0.1 --port 51400`.
After verifying the rehearsal, configure the service to use the normal run command with its existing host and port.

Updating
-----

Before updating, please ensure if database breakage is not happening. See [DBBREAKAGE.md](DBBREAKAGE.md) for
information.

If there's no database breakage or you already know a way to handle the breakage (either by doing stuff manually or
destroying the database), run:

```
git pull --ff-only
alembic upgrade head
```

Update existing configuration entries that point to the bundled JSON files to use these paths.

| Setting | Bundled file |
| --- | --- |
| `server_data` | `resources/server_data.json` |
| `reward_egg_policy` | `resources/reward_egg_policy.json` |

If you customized the bundled server data, carry those edits into its new location before restarting.
Keep pointing to your deployment's own data files if you configured separate paths such as `data/server_data.json`.

Most changes requires a server restart. However, changes that only touch `server_data.json` does not require server
restart as that particular file is hot-reloaded by the server.

Local 59.4 reference data and retry fixes
-----

The server loads the versioned `resources/master-overlays/live-59.4.json` when its download backend provides the
59.4 live database. This restores the deployed local daily MASTER selection (14 songs; 106 removed rotation rows)
and the missing 2,868 song-goal rewards across 239 charts. It creates an independently verified database under
`data/master-overlays/`, keyed by the source and patch contents. Download originals and the player database are
not edited. Conflicting customized rows stop loading instead of being overwritten. Repeated loading reuses the
verified copy; another master-data version is not patched. Do not use a raw `data/db/59.4/live.db_` row count to
judge the active result: the database loader returns the patched copy.

A normal server restart loads these reference changes and the tutorial/ranking code. This repository change does
not restart an existing process, migrate player tables, or compensate historical rewards. Keep any ongoing live
settlement recovery work and its matching client patch intact when scheduling that restart.

Personal rankings use the same tie order for lists and own-position lookup, honor rank jumps and page offsets,
and return a successful empty list for an empty daily ranking. Tutorial progress and skip requests serialize per
account; completed phases are successful no-ops. Phase rewards and state changes share a savepoint so a failed
phase can be retried without retaining a partial award. Both use the existing SQLite/PostgreSQL account lock;
no new player tables or columns are required.

Static assets catalog, local overlays, and Admin API
-----

Configure layered `[static_assets]` settings in `config.toml` (see [`config.sample.toml`](config.sample.toml)):

- `base_dir`: Path to the installed `<cache-dir>/current` directory of an immutable `v*-resources` release from `NPPS4-base-assets`. Relative paths start at the server root. Starting `main.py` or `npps4.run.admin_api` does **not** automatically fetch releases over the network. Leaving `base_dir` empty lets `npps4` gameplay fall back to `[download]`, while Admin API catalog and overlay management returns HTTP `503`.
- `overlay_db`: Standalone local WAL-mode SQLite file for staged edits, canonical source `blobs`, and applied snapshots (default `"data/overlays.sqlite"`). It is decoupled from `[database].url` even when the main player database uses PostgreSQL. A missing or empty `overlays.sqlite` serves unmodified `base_dir` without manual initialization.
- `compiled_dir`: Disposable directory for compiled generations (`current` and `.previous-1`), `staged-previews/`, and `apply-status.json` (default `"data/compiled"`). Keep `base_dir` and `compiled_dir` on the same filesystem so unchanged immutable files can be hardlinked instead of copied.
- `npps4_health_url`: Optional URL polled after gameplay-domain activation (expects HTTP `200` JSON `{"revision": "<generation>"}`; default `""`). `/event-health` actively validates the active generation across `units`, `items`, `songs`, and `events` (returning HTTP `503` with an error summary on failure). Failures trigger automatic rollback to `.previous-1`. Legacy `restart_token_file` keys in existing `config.toml` files are ignored.
- `max_applied_snapshots`: Maximum number of retained `applied_snapshots` for discard/rollback (default `10`).
- `public_asset_base_url`: Optional public URL prefix, such as `"/game-assets"` when fronted by Caddy (default `""`).
- `preview_audio_cache_dir`: Directory for the bounded LRU cache of decrypted official audio previews (default `"data/preview-audio-cache"`, relative to the server root).
- `preview_audio_cache_max_mb`: Maximum on-disk audio cache size in MiB (default `64`; set to `0` to serve extracted audio from memory without disk caching).

Deprecated `static_assets.dir` and `[static_assets.github]` keys (in TOML or `NPPS4_CONFIG_STATIC_ASSETS_*` environment variables) fail fast at startup with migration guidance pointing to `base_dir`, `overlay_db`, and `compiled_dir`.

### Building and exporting container images

Use `scripts/build_image.py` (Python 3.11+ pure standard library, no push or registry login logic) as the single build entry point for both local staging exports and `.github/workflows/ci-docker.yml`:

```sh
# Build, run container smoke tests, and atomically export dist/npps4-staging.tar.gz
python3 scripts/build_image.py --output dist/npps4-staging.tar.gz --smoke-test

# Load a single-platform image locally and run smoke tests
python3 scripts/build_image.py --load --tag npps4:smoke --platform linux/amd64 --smoke-test

# Export and verify a multi-platform OCI layout directory (used by tag-release CI)
python3 scripts/build_image.py --oci-dir build/oci --digest-file build/oci.digest --platform linux/amd64,linux/arm64
```

### Fetching releases and validating configuration

Use `python -m npps4.static_assets.fetch` in a POSIX environment with `fcntl`, such as Linux, to install verified releases and validate configuration. Run the `resources` command before starting the server and set `static_assets.base_dir` to `<cache-dir>/current`. For the examples below, replace each angle-bracket argument with its actual value. Use the `NPPS4-base-assets` slug for resources and the `web-management` slug for the web bundle. Replace `v1.2.3` with the selected web release tag.

```sh
# Install a v*-resources baseline release from GitHub Releases or a local directory
python -m npps4.static_assets.fetch resources --tag v59.4.0-resources --dest <cache-dir> --repo <slug>
python -m npps4.static_assets.fetch resources --tag v59.4.0-resources --dest <cache-dir> --from-dir <local-dir> --keep 2

# Choose one source for the same web release, remote or local
python -m npps4.static_assets.fetch web --tag v1.2.3 --dest <web-cache-dir> --repo <slug>
python -m npps4.static_assets.fetch web --tag v1.2.3 --dest <web-cache-dir> --from-dir <local-dir-or-zip> --keep 2

# Validate ConfigData schema (including deprecated-key checks) and RSA private key loading
python -m npps4.static_assets.fetch --validate-config config.toml
```

- `resources` verifies `SHA256SUMS`, `manifest.json` (`schema_version: 2`), every module bundle and `previews-shard-NNN.zip`, and extracted SQLite integrity (`PRAGMA quick_check`). Unchanged preview WebP files are deduplicated by SHA-256 hardlinks against previously cached tags (copy fallback on `EXDEV`).
- The web release contains `web-management-dist.zip`, `manifest.json` and `SHA256SUMS`. Keep all three together even when passing the ZIP path. Web CI checks the manifest against the source commit and includes digests for both the archive and manifest. The `web` fetcher requires a single ZIP with a checksum, verifies every listed file and requires a root `index.html` before atomically switching `current`. Serve `<web-cache-dir>/current` under `/admin/` with history fallback and proxy `/api/` to the Admin API.
- `--keep` controls retained tag directories (default `2`, keeping `current` and `.previous-1`). Pass `--repo <slug>` or set `GITHUB_REPOSITORY` for remote GitHub Release fetches; standard `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` and optional `GITHUB_TOKEN` environment variables are honored.

### Layered runtime loading

Per-module loaders (`unit_catalog.py`, `item_catalog.py`, `song_catalog.py`, `download.py`, and `config.event_directory()`) resolve `compiled_dir/current/<module>` first, then `base_dir/<module>`, and fall back to the configured download backend only when neither provides or declares the module:

- **Songs & beatmaps**: When `songs/live.db_` is provided by an active module, the server loads `live.db_`, beatmaps, `catalog_meta.json`, `assets_manifest.json`, `official_audio_index.json`, and client update packages from that directory; otherwise it falls back to the download backend, `resources/master-overlays/live-59.4.json`, and `resources/beatmaps/`. `song_catalog.get_official_preview()` checks both `assets/image/live/en/` and `en/assets/image/live/` layouts, and `medley/gateway.py` resolves beatmaps via `song_catalog.get_beatmap_path()`.
- **Unit runtime loading & absent-only fallback (`unit_catalog.py`)**: Unmodified `base_dir/units/` baselines do not require `client/update/unit_db_*.zip` (likewise `item_catalog.py` accepts unmodified `base_dir/items/` without `client/update/item_db_*.zip`). Corrupt or incomplete declared `units/` modules still raise `UnitCatalogError`. When unmodified `base_dir` has empty `unit_limit_curves`, `unit_catalog.py` derives default limit curve `1` for official limit-capable URs (`rarity == 4` with a 100-row `unit_level_up_pattern_m`).
- **Client delivery & `/game-assets/...`**: `download/update` appends compiled `unit_db_<zip_sha8>.zip` (with additive `db/unit/custom_card_art.json` when custom units exist), `item_db_<db_sha8>.zip`, `live_db_<db_sha8>.zip`, and optional `*_assets_<canonical_json_sha8>.zip` archives only for modified domains. `download.get_raw_files` checks `unit_catalog.get_asset_override()` before `item_catalog` and legacy backends.
- **Per-unit level-limit curves & dynamic paths**: `npps4/db/unit.py` pins the active `unit_catalog_bundle` per request context, and `npps4/system/unit.py` (`resolve_unit_level_limit_id`) resolves each card's effective `level_limit_id` without mutating stored `main.Unit.level_limit_id` rows. `db/item.py`, `db/live.py`, and `/game-assets/events/client/*` resolve active paths dynamically rather than pinning them at import time.
- **Unit catalog verification**: Run `NPPS4_CONFIG=config.local-test.sample.toml .venv/bin/python -B -m unittest tests/test_unit_catalog.py -v`.

`GET /api/v1/songs/preview-asset` resolves client asset paths in order (reported via `X-Asset-Source`):

1. `overlay`: Staged source upload from `overlays.sqlite` `blobs`.
2. `static-catalog`: Track `asset_overrides` installed under `songs/assets/` (`songs/assets_manifest.json`).
3. `official-preview`: Pre-extracted official cover/title WebP previews under `previews/` (`previews/manifest.json`).
4. `audio-cache` / `n4dlapi-range`: Official audio indexed in `songs/official_audio_index.json`, fetched via verified ZIP byte-range requests and HonokaMiku decryption, then stored in `preview_audio_cache_dir` so browser `<audio>` HTTP `206` range seeking is served from disk.
5. `n4dlapi`: Fallback raw asset proxy via the configured `n4dlapi` backend.

### Local overlay store, Global Apply, and Admin API endpoints

The standalone Admin API (`npps4.admin_api.app`) persists all edits across `units`, `items`, `songs`, and `events` in `data/overlays.sqlite` instead of writing to GitHub. Uploaded canonical source files (PNGs, audio, beatmaps, event artwork) are stored in `blobs(sha256 PRIMARY KEY)` with reference-checked garbage collection; compiled `.texb`/`.imag`/`.zip` outputs and 3-tier WebP previews live solely in disposable `compiled_dir` directories.

Every catalog mutation checks a global monotonic integer `expected_revision` (in the request body for writes, or as `?expected_revision=` for `DELETE` endpoints) and returns HTTP `409` with `current_revision` on conflict. Edits remain staged until explicitly applied; `GET /api/v1/previews/{path}?variant=thumb|medium|card|full` serves in-memory-cached dual-layer manifests (`compiled_dir/staged-previews/` over `base_dir/previews/`) with `ETag` and `Cache-Control: private, max-age=300` (`If-None-Match` -> `304`).

- **Global Apply & backup**: `GET /api/v1/overlays/status`, `POST /api/v1/overlays/apply`, `POST /api/v1/overlays/discard`, `POST /api/v1/overlays/rollback` (optional `snapshot_id`), `GET /api/v1/overlays/export` (consistent snapshot streamed via the SQLite Online Backup API as `application/vnd.sqlite3`). During apply/health checks, `compiled_dir/apply-status.json` gates `config.release_pending()`. All four domains hot-switch dynamically in `npps4` without process restart; admin-only edits skip `npps4_health_url` polling.
- **Previews**: `GET /api/v1/previews/{path}`
- **Members**: `GET /api/v1/members/catalog`, `GET /api/v1/members/catalog/{unit_id}`, `GET /api/v1/members/overrides`, `GET /api/v1/members/{unit_id}/overrides`, `PUT /api/v1/members/{unit_id}/overrides`, `GET /api/v1/members/custom`, `GET /api/v1/members/custom/{id}`, `GET /api/v1/members/custom/{id}/art/{slot}` (optional `?cropped=true`), `POST /api/v1/members/custom`, `PUT /api/v1/members/custom/{id}`, `DELETE /api/v1/members/custom/{unit_id}` (returns `409` if owned by players or referenced by events).
  - Gameplay overrides on native placeholder `3989` are rejected. Shared-skill edits include the source and complete confirmed group.
  - Custom member `kind` uses catalog IDs 1 regular, 2 event, 3 promotional, 4 practice, 5 BOX, 6 costume, 7 LIVE ARENA. `art.main` / `art.awakened` accept raw base64 PNGs or an existing slot SHA-256 digest; `frames[slot].mode` supports `fixed` (`512 x 720`) or `crop`.
- **Items**: `GET /api/v1/items`, `GET /api/v1/items/assets/{path}`, `GET /api/v1/items/{kind}/{item_id}`, `POST /api/v1/items/{kind}`, `PUT /api/v1/items/{kind}/{item_id}`, `PATCH /api/v1/items/{kind}/{item_id}/archive`, `POST /api/v1/items/{kind}/{item_id}/restore`, `DELETE /api/v1/items/{kind}/{item_id}` (protected currencies `{2,3,4}` and player-inventory/item-exchange reference checks preserved).
- **Events**: `GET /api/v1/events`, `GET /api/v1/events/presets/{kind}`, `GET /api/v1/events/templates/{id}` (built-in `jp-*` fallback from `base_dir`), `GET /api/v1/events/{id}`, `GET /api/v1/events/{id}/images` (served from `blobs`), `GET /api/v1/events/deployment`, `PUT /api/v1/events/templates`, `PUT /api/v1/events`, `POST /api/v1/events/{id}/{action}`. Lifecycle actions queue changes for Global Apply; `terminate` also writes `config.event_stops()` (`event-stops.json`) immediately so `npps4` stops new sessions without waiting for apply. Event artwork (`1380 x 640` PNG) compiles locally to encrypted KLab `TEXB`/`TIMG` packages via `honkypy` and `Pillow`.
- **Songs & beatmaps**: `GET /api/v1/songs`, `POST /api/v1/songs`, `GET /api/v1/songs/{track_id}`, `PUT /api/v1/songs/{track_id}`, `PATCH /api/v1/songs/{track_id}/status`, `DELETE /api/v1/songs/{track_id}`, `GET /api/v1/songs/{track_id}/charts/{filename}`, `POST /api/v1/songs/validate-beatmap`, `GET /api/v1/songs/reward-templates` (defaults to `resources/song_reward_templates.json`), `GET /api/v1/songs/preview-asset`, `GET /api/v1/songs/rotations`, `PUT /api/v1/songs/rotations`.

All mutating `/api/v1` endpoints require `X-Requested-With: XMLHttpRequest`. Use a `web-management` version that supports the local overlay endpoints. Keep the revision captured when the edit was opened, including zero. On a `409` with `current_revision`, preserve edits, reload the affected records and review changes before resubmitting. A `409` reporting player or event references requires resolving those dependencies.

The management status bar shows the global `revision`, `applied_revision` and per-domain `diff_summary`. Use `pending_apply` to detect changes, since discard advances the revision even when it clears the diff. Before any global action, review all four domains and export an authenticated SQLite backup (`overlays-rev-<revision>.sqlite`). This backup covers the overlay store only.

- Apply activates the staged data. Check `apply_status` and refresh status after an error before retrying.
- Discard replaces all staged entries with the last applied snapshot, or clears them if there is none.
- Rollback replaces the staged entries and activates the chosen snapshot. Pass a `snapshot_id` from `snapshots` or omit it for the previous snapshot, which requires at least two retained snapshots.
- After a failed emergency termination, re-read the event and deployment state. The queued record may already have been saved even if writing the immediate stop marker failed.

Client App
-----

Use `sif-patcher` to prepare a compatible client for iOS or Android.

Contribute
-----

See [CONTRIBUTE.md](CONTRIBUTE.md)


License
-----

zLib license, excluding any files in `external/`.

Public domain/unlicense, any files in `external/`.
