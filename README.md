Null-Pointer Private Server: Revisited
=====

[![Python: 3.14](https://img.shields.io/badge/Python-3.14-blue)](https://www.python.org/)
[![Static Type Checker: Pyright](https://img.shields.io/badge/Static%20Type%20Checker-Pyright-CEB98F)](https://github.com/microsoft/pyright)
[![Code Style: Black](https://img.shields.io/badge/Code%20Style-Black-000000.svg)](https://github.com/psf/black)
[![Build](https://github.com/DarkEnergyProcessor/NPPS4/actions/workflows/main.yml/badge.svg)](https://github.com/DarkEnergyProcessor/NPPS4/actions/workflows/main.yml)

WIP SIF1 v9.11 private server written in Python 3.12+ using FastAPI.

Notes
-----

* This project is currently in need of funding.

* Database schema changes constantly. Expect frequent database wipes.

Requirements
-----

NPPS4 supports Python 3.12 and later. Python 3.11 and earlier is not supported.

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

CI also checks types with Pyright. Install Node.js and npm, then use the same Pyright version constraint as CI:

```sh
npm install -g 'pyright@>1.1.376||<1.1.376'
pyright
```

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
Events load from `events/schedule.json` under the installed static asset directory. An installation without an event release starts with an empty schedule.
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

First, follow the instruction at https://gist.github.com/MikuAuahDark/ece4eb73b3396403c6a2f11610a783b8.

Then set the `download.backend` to `internal` and configure the `download.internal.archive_root` directory in the
configuration file to your local copy of SIF client files.

#### Loading directly from internet

Look at the URL in https://gist.github.com/MikuAuahDark/ece4eb73b3396403c6a2f11610a783b8.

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

Static assets catalog and Admin API song management
-----

Configure `[static_assets]` in `config.toml` (see [`config.sample.toml`](config.sample.toml)) to point `dir` at an
installed static release root (such as `/srv/game-assets/current`) and optionally set `public_asset_base_url` (such
as `"/game-assets"` when fronted by Caddy). When configured with `songs/live.db_`, the server loads `live.db_`,
beatmaps, `catalog_meta.json`, `assets_manifest.json`, `official_audio_index.json`, and client update packages from
that directory; otherwise it falls back to the configured download backend, `resources/master-overlays/live-59.4.json`,
and `resources/beatmaps/`.

For `items/` and `units/`, `npps4/system/item_catalog.py` and `npps4/system/unit_catalog.py` load the installed
master databases, client update packages, and asset overrides from `[static_assets].dir`:

- **Unit runtime loading & absent-only fallback (`unit_catalog.py`)**: `download.get_db_path("unit")` resolves
  `units/unit.db_` only after validating `unit.db_` (67-table schema SHA-256), `unit_catalog.sqlite`,
  `catalog_meta.json`, `assets_manifest.json`, `client/update/unit_db_<sha8>.zip`, conditional
  `custom_card_art.json`, optional `client/update/unit_assets_<sha8>.zip`, and all `unit_id -> unit_level_limit_id`
  mappings against `unit_level_limit_m` and `unit_level_limit_pattern_m` (401 rows covering levels `100..500`). The
  server falls back to `CURRENT_BACKEND.get_db_path("unit")` **only** when both `units/` and a `"units"` entry in
  `manifest.json` are absent; missing or corrupt artifacts in a present/declared `units` module raise
  `UnitCatalogError` instead of silently reverting to `59.4/unit.db_`.
- **Client delivery & `/game-assets/units/...`**: `download/update` appends `unit_db_<sha8>.zip` (containing
  `db/unit/unit.db_` and, when custom units exist, additive `db/unit/custom_card_art.json` while leaving `card.db_`
  untouched) and optional `unit_assets_<sha8>.zip`; `download.get_raw_files` checks `unit_catalog.get_asset_override()`
  before `item_catalog` and legacy backends; `/game-assets/units/(assets|client)/...` serves public unit artifacts.
- **Per-unit level-limit curves**: `npps4/db/unit.py` (`get_session()`) pins the active `unit_catalog_bundle` per
  request context, and `npps4/system/unit.py` (`resolve_unit_level_limit_id`) resolves each card's effective
  `level_limit_id` dynamically across newly created cards, existing owned cards, level `101..500` stat/HP/`max_exp`
  calculations, and client `level_limit_id` payloads without mutating stored `main.Unit.level_limit_id` rows. Release
  rollback and override reset revert curves immediately, and legacy `units`-absent fallback sanitizes persisted
  `>= 3` IDs to `int(rarity == 4)`.
- **Unit catalog verification**: Run `NPPS4_CONFIG=config.local-test.sample.toml .venv/bin/python -B -m unittest tests/test_unit_catalog.py -v`
  (optionally set `SIF_TEST_UNIT_RELEASE`, `SIF_TEST_UNIT_EDITED_RELEASE`, and `SIF_TEST_UNIT_CUSTOM_RELEASE` to
  compiled `units` release directories to execute `CompiledUnitRuntimeTests`).

Preview audio caching options under `[static_assets]`:

- `preview_audio_cache_dir`: Directory for the bounded LRU cache of decrypted official audio previews (default `"data/preview-audio-cache"`, relative to the server root).
- `preview_audio_cache_max_mb`: Maximum on-disk audio cache size in MiB (default `64`; set to `0` to serve extracted audio from memory without disk caching).

`GET /api/v1/songs/preview-asset` resolves client asset paths in 4 tiers (reported via `X-Asset-Source`):

1. `static-catalog`: Track `asset_overrides` installed under `songs/assets/` (`songs/assets_manifest.json`).
2. `official-preview`: Pre-extracted official cover/title WebP previews under `previews/` (`previews/manifest.json`).
3. `audio-cache` / `n4dlapi-range`: Official audio indexed in `songs/official_audio_index.json`, fetched via verified ZIP byte-range requests and HonokaMiku decryption, then stored in `preview_audio_cache_dir` so browser `<audio>` HTTP `206` range seeking is served from disk.
4. `n4dlapi`: Fallback raw asset proxy via the configured `n4dlapi` backend.

To enable GitHub-backed song, item and member editing in the standalone Admin API (`npps4.admin_api.app`),
configure `[static_assets.github]` in `config.toml`:

```toml
[static_assets.github]
repo = "owner/static-resources"
branch = "main"
token_env = "STATIC_ASSETS_GITHUB_TOKEN"
sync_trigger_file = "/run/npps4/sync.trigger"
```

- `repo` and `branch` select the GitHub repository and branch holding songs, items and member overrides.
- The member editor requires `units/editor-rules.json` (and `units/custom-rules.json` for custom cards) on that branch. It reads and writes per-ID `units/overrides/<unit_id>/override.json` and `units/custom/<unit_id>/unit.json` (with `units/custom/<unit_id>/assets/`), reads read-only official baseline files at `units/official/<unit_id>/unit.json`, and supports transitional migration from legacy `units/overrides.json` and `units/custom.json` on save. Official `units/official/<unit_id>/unit.json` files are read-only and never modified by the Admin API; the token stays on the server.
- Member reads and writes return the server-selected repository, branch and document path in `target` alongside `base_commit_sha`. These fields let operators review the destination. Only send the revision and mutation fields on save. All uploaded originals and cropped images share the destination repository's visibility.
- Each custom art slot can use `frames[slot].mode` of `fixed` (512 × 720) or `crop`. A crop stores the full source, normalized offsets `x` and `y`, zoom percentage and a separate plain 512 × 720 PNG. Pass the PNG as base64 in `rendered` for a changed crop. Unchanged crops can reuse their digest. Read the result with `&cropped=true` on the revision-pinned artwork URL.
- Authenticated `GET /api/v1/members/catalog` and `GET /api/v1/members/catalog/{unit_id}` browse, filter, sort, search across `zh-CN`/`ja`/`en`/aliases/leader names (`{lead}_{rate}`)/dual IDs/`skill:`/`leader:`/`pair` (`page_size` `24`/`48`/`96`, defaulting `kind` to `1,2,3,5`), and inspect full unit details (including pre-override `original` baseline, nullable `unit_level_limit_id`, and `limit_growth` curves) from installed `units/unit_catalog.sqlite` without calling GitHub. `GET /api/v1/previews/{path}?variant=thumb|medium|card|full` serves SHA-256-verified WebP previews (`X-Asset-Source: previews`) from installed `previews/manifest.json` (returning `404` when an entry such as an unimported official-unit preview is absent).
- Custom members additionally support `GET /api/v1/members/custom`, `GET /api/v1/members/custom/{id}`, `POST /api/v1/members/custom` (to allocate an ID `>= 1000001`), and `PUT /api/v1/members/custom/{id}` (sending `base_commit_sha`, the single member as `document`, and the usual CSRF header, falling back to local `unit_catalog.sqlite` read-only on `GET` when GitHub is unconfigured).
- The custom member `kind` uses catalog IDs 1 regular, 2 event, 3 promotional, 4 practice, 5 BOX, 6 costume, 7 LIVE ARENA. Legacy records default to 1. Use the matching 59.4 custom rules export for all seven kinds. BOX and costume require an awakened UR. Practice and arena have a single non-awakened state. Practice, costume and arena have one level and no leader skill. Only practice can use skill EXP templates.
- The member's `art.main` and optional `art.awakened` accept a base64 PNG without a data URL prefix, or the same slot's previous SHA-256 digest to keep the image. Omitting an existing secondary slot removes it on update. The server commits the record and PNG changes together under `units/custom/<id>/assets/`. Read the raw PNG with `GET /api/v1/members/custom/{id}/art/{slot}?ref={base_commit_sha}`. This editor does not publish client bundles.
- Authenticated `GET /api/v1/members/overrides` and `GET /api/v1/members/{unit_id}/overrides` return repository overrides, with the per-unit endpoint (`GET /api/v1/members/{unit_id}/overrides`) also returning the read-only `original` baseline from `units/official/{unit_id}/unit.json` (supplemented with `card` from local `unit_catalog.sqlite` when available, or falling back read-only to `unit_catalog.sqlite` when GitHub is unconfigured). Submit `base_commit_sha`, a full per-card `document`, and optional `sync_unit_ids` to `PUT /api/v1/members/{unit_id}/overrides` with the usual CSRF header. Gameplay overrides on native placeholder `3989` are rejected, and existing `metadata` / `asset_overrides` on per-ID overrides are preserved across gameplay edits and restores. An empty changes map without template or growth restores original gameplay values (deleting `override.json` when no `metadata` or `asset_overrides` remain). For shared skill edits include the source and the complete confirmed group. A stale revision returns 409. One commit updates the source configuration only. No player database is modified.
- `token_env`: Environment variable name containing the GitHub PAT (read-only routes work without a token for public repos or local fallback; mutations require write access).
- `sync_trigger_file`: Local trigger file path written by `POST /api/v1/assets/sync-now` for host sync watchers.

Authenticated `admin-api` catalog, song, item, member, and event management endpoints (prefixed with `/api/v1`, mutations require `X-Requested-With: XMLHttpRequest`):

- **Asset sync & previews**: `GET /api/v1/assets/sync-status` (with per-module `modules` and `pending_deployment`), `POST /api/v1/assets/sync-now`, `GET /api/v1/previews/{path}`
- **Members**: `GET /api/v1/members/catalog`, `GET /api/v1/members/catalog/{unit_id}`, `GET /api/v1/members/overrides`, `GET /api/v1/members/{unit_id}/overrides`, `PUT /api/v1/members/{unit_id}/overrides`, `GET /api/v1/members/custom`, `GET /api/v1/members/custom/{id}`, `GET /api/v1/members/custom/{id}/art/{slot}`, `POST /api/v1/members/custom`, `PUT /api/v1/members/custom/{id}`
- **Events**: `GET /api/v1/events` (local `event_catalog.sqlite` summaries, template summaries without `rows`, presets, reward references), `GET /api/v1/events/presets/{kind}`, `GET /api/v1/events/templates/{id}` (lazy full template with `jp-*` built-in fallback), `GET /api/v1/events/{id}` (lazy detail for split definitions or legacy inline `events`), `GET /api/v1/events/{id}/images`, `GET /api/v1/events/deployment`, `PUT /api/v1/events/templates`, `PUT /api/v1/events`, `POST /api/v1/events/{id}/{action}` (event/template saves and write lifecycle actions atomically migrate any remaining legacy inline `events` entries in `events/config.json` to `events/definitions/{id}/` without changing untouched events, while `preview` remains read-only)
- **Songs & beatmaps**: `GET /api/v1/songs`, `POST /api/v1/songs`, `GET /api/v1/songs/{track_id}`, `PUT /api/v1/songs/{track_id}`, `PATCH /api/v1/songs/{track_id}/status`, `DELETE /api/v1/songs/{track_id}`, `GET /api/v1/songs/{track_id}/charts/{filename}`, `POST /api/v1/songs/validate-beatmap`, `GET /api/v1/songs/reward-templates`, `GET /api/v1/songs/preview-asset`, `GET /api/v1/songs/rotations`, `PUT /api/v1/songs/rotations`

Client App
-----

To get compatible client, please look at https://ethanaobrien.github.io/sif-patcher/. Both iOS and Android are
supported.

Contribute
-----

See [CONTRIBUTE.md](CONTRIBUTE.md)


License
-----

zLib license, excluding any files in `external/`.

Public domain/unlicense, any files in `external/`.
