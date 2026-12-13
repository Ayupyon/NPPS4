# Item catalog Admin API

All endpoints are under `/api/v1/items` and use the existing Admin API session
cookie or bearer authentication. Mutations also require
`X-Requested-With: XMLHttpRequest`. `kind` is `general` or `recovery`.
IDs are positive integers below `2**63`. JSON models reject unknown fields and
coercion (for example, string IDs).

## List

`GET /api/v1/items`

| Query | Type / default |
| --- | --- |
| `kind` | `general` (default), `recovery` |
| `q` | Optional text; case-insensitive ID, name, or description search |
| `subtype` | Optional subtype `value` returned in `subtypes` |
| `origin` | Optional `official` or `custom` |
| `status` | `all` (default), `active`, `archived` |
| `page` | Integer >= 1; default 1 |
| `page_size` | Integer 1..100; default 24 |

Response: `{items: ItemSummary[], total: number, page: number,
page_size: number, subtypes: {value: string, label: string}[]}`.

Each `ItemSummary` contains:

- `kind`, `item_id`, `origin`, `archived`, `protected`.
- `name`, `name_en`, `description`, `description_en`: nullable strings.
- `subtype`, `subtype_label`, `effect_summary`: strings.
- `in_game_usable`: boolean; `usage_note`: string.
- `icon_url`: nullable string pointing to the authenticated preview endpoint.
- `has_custom_assets`, `overridden`: booleans.

Subtype values: `currency`, `scouting_ticket`, `general`,
`recovery_percentage`, `recovery_fixed`, `buff`, `unit_reinforce`,
`unit_enhance`, `change_delegate`, `user_rank_up`, `lottery_ticket`,
`item_exchange`. `subtypes` contains the values present in the selected kind,
before applying filters. Recovery effects are `LP +100%`, `LP +50`, etc.

Lists read the installed release, with a legacy SQLite fallback. Source edits
appear in the list after the static resources release is built and synced.
Scouting usability follows configured item-ticket costs (plus the standard
scouting ticket); specialized items without handlers are marked data-only.
Archiving retains the SQLite master row and marks catalog metadata.

## Detail

`GET /api/v1/items/{kind}/{item_id}`

Returns the **flat source document** (described below), plus:

- `kind`, `item_id`, `protected`.
- `subtype`, `subtype_label`, `effect_summary`, `in_game_usable`, `usage_note`.
- `asset_previews: Record<string, string>`: icon **field name** to authenticated
  preview URL. Missing icons can return 404 and should use the UI placeholder.
- `usage_stats: {owner_count: number, total_amount: number,
  static_references: string[]}`.
- `can_restore: boolean`: true for official items.
- `overridden: boolean`: whether an official document differs from 59.4.
- `base_commit_sha: string | null`: GitHub revision for an edit.

When GitHub is configured, detail reads the current branch source at one commit;
otherwise it reconstructs the installed document. Ownership counts include
players with positive quantities. Reference checks read the configured
`config.get_server_data_path()` and validate it against the runtime server-data
schema; missing or invalid configuration returns 503.
Detail statistics inspect installed song
rewards, server configuration and item exchanges; deletion additionally checks
current repository song rewards/templates and item exchanges before committing.

## Source document and editor request

`ItemDocument`:

```ts
{
  origin: 'official' | 'custom';
  archived: boolean;
  item: GeneralItem | RecoveryItem;
  asset_overrides: Record<string, string>;
  buff?: Buff | null;
  unit_reinforce?: UnitReinforce | null;
  unit_reinforce_target_units?: TargetUnit[];
  unit_enhance?: UnitEnhance | null;
  change_delegate?: ChangeDelegate | null;
  user_rank_up?: UserRankUp | null;
  item_exchange?: ItemExchange | null;
  lottery_ticket?: LotteryTicket | null;
  expire?: Expire | null;
}
```

`GeneralItem` fields:

- `item_id?: number | null` (omit/null only to allocate on create).
- `item_tab_id: number` (default 1), `merchandise_flag: number` (default 0).
- Nullable strings: `name`, `name_en`, `description`, `description_en`,
  `image_asset`, `image_asset_en`, `icon_image_asset`, `icon_image_asset_en`,
  `release_tag`.
- Nullable integers: `item_category_id`, `item_sub_category_id` (default 1),
  `effect_value`, `rank`, `enhancement_exp_id`, `enhancement_pattern_id`,
  `merchandise_group_id`, `_encryption_release_id`.

`RecoveryItem` fields:

- `recovery_item_id?: number | null` (omit/null to allocate).
- Required: `name: string`, `description: string`, `recovery_type: 1 | 2`
  (percentage/fixed), `recovery_value: positive integer`.
- Nullable strings: `name_en`, `description_en`, `small_asset`, `small_asset_en`,
  `middle_asset`, `middle_asset_en`, `large_asset`, `large_asset_en`, `release_tag`.
- `_encryption_release_id: number | null`.

Nullable item fields default to null unless a different default is specified.
Fields retain the exact SQLite column names, including `_encryption_release_id`.
Icon paths use `assets/image/...png` or `en/assets/image/...png`; an optional
`external/` prefix is accepted on item fields. Override keys use normalized
virtual paths **without** `external/`; values are PNG filenames relative to the
item's `assets/` directory (for example `icon.png` or `icons/small.png`).

General sub-table models (`item_id` may be omitted/null; other fields are
required unless marked nullable):

| Field | Row fields |
| --- | --- |
| `buff` | `item_id`, `buff_type`, `buff_logic`, `buff_amount`, `limit_logic`, `limit_amount`, `event_id` (nullable) |
| `unit_reinforce` | `item_id`, `reinforce_type`, `addition_value`, `event_id` (nullable) |
| `unit_reinforce_target_units` | Array of `{item_id, unit_id}`; requires `unit_reinforce` |
| `unit_enhance` | `item_id`, `unit_id` (nullable), `rarity` (nullable), `enhance_type`, `enhance_amount` |
| `change_delegate` | `item_id`, `unit_type_id`, `rarity` |
| `user_rank_up` | `item_id`, `use_limit_rank` (nullable), `use_limit_rank_min` (nullable) |
| `item_exchange` | `item_id`, `next_item_id`, positive `amount`, `game_coin_amount` |
| `lottery_ticket` | `item_id`, `lottery_ticket_id` |
| `expire` | `add_type`, `item_id`, `expire_date: string` |

All sub-table fields except `expire_date` are integers. Nullable fields default
to null. Sub-table `item_id` may be omitted/null to inherit the containing item ID,
including an automatically allocated ID. Explicit IDs must match. `expire.add_type` is 1000 for general or 8000 for recovery. Recovery items
accept only `expire`, with no general sub-tables.

## Create and edit

`POST /api/v1/items/{kind}` (201),
`PUT /api/v1/items/{kind}/{item_id}` (200).

Both accept:

```ts
{
  document: ItemDocument;
  base_commit_sha?: string | null;
  commit_message?: string; // default "feat(items): update item"
  asset_uploads?: Record<string, string>; // filename -> raw base64 PNG, no data URL prefix
  asset_deletes?: string[]; // filenames relative to assets/, no assets/ prefix
}
```

`base_commit_sha` is required for PUT, optional for POST. Obtain it from detail.
Construct `document` by selecting only source fields from detail; computed
response fields do not belong in an edit request. Changes to IDs/origin are
rejected. POST always creates `origin: custom`, even if submitted as official.
Custom IDs must be >= 1000001; omitted IDs allocate the next unused ID after the
largest installed/repository ID, starting at 1000001 independently per kind.

Upload and delete names are relative PNG paths under `assets/`. To delete an
active override, remove its mapping from `document.asset_overrides` and include
its source filename in `asset_deletes`. Deleting a missing file, uploading and
deleting the same file, or retaining a dangling override returns 422. PNGs have
a 20 MiB file limit, checked chunks/CRCs, and a validated pixel stream (64 MiB decoded limit). Indexed images require a valid
PLTE palette before consecutive IDAT chunks; unknown critical chunks are rejected.
Assets and source JSON are published in
one atomic repository update with optimistic concurrency.

Response for all mutations:

```ts
{
  kind: 'general' | 'recovery';
  item_id: number;
  commit_sha: string;
  document: ItemDocument | null;
  deleted: boolean;
}
```

Create/edit/archive/restore return the resulting `document` and `deleted: false`.
Deletion returns `document: null` and `deleted: true`. Response documents include
optional model fields as null/empty values; stored source omits absent sub-tables.

## Restore, archive, delete

| Method/path | Request |
| --- | --- |
| `POST /{kind}/{item_id}/restore` | `{base_commit_sha: string}` |
| `PATCH /{kind}/{item_id}/archive` | `{base_commit_sha: string, archived: boolean}` |
| `DELETE /{kind}/{item_id}` | Query `force: boolean = false`, optional `base_commit_sha: string` |

Restore requires an official item and restores the bundled 59.4 baseline while
removing every file in that item's custom `assets/` directory. Archive changes
only the flag. Protected general IDs 2/3/4 reject archive and delete; editing
also preserves their ID and `item_category_id`. DELETE permits custom items
only, including when `force=true`.

Without force, ownership or static references return **409**:

```json
{"owner_count":2,"total_amount":15,"static_references":["songs/live_goal_reward_m/5"]}
```

Incoming `item_exchange.next_item_id` references always return 409, including
with `force=true`. This response also contains `forceable: false` and a `reason`
string; remove those incoming exchanges before retrying. Ownership and other
static references can be confirmed by repeating with `force=true`. Player inventory
and referencing configurations remain unchanged. Unavailable ownership/reference
sources return 503 even with force; deletion fails closed.

## Preview and errors

`GET /api/v1/items/assets/{path:path}` serves installed custom PNGs first, then
official WebPs from `previews/manifest.json`, with the existing authentication.
Successful responses include `X-Asset-Source: items` or `previews`. No remote
fetch is performed on preview misses. Internal database/sidecar paths and
symlink escapes are never public.

Errors use `{detail: string}`, except the top-level structured 409 deletion confirmation
above. Common statuses: 401 unauthenticated, 403 missing CSRF header, 404 missing
item/preview, 409 conflicting ID/revision/assets or deletion confirmation, 413
oversized encoded or decoded upload (20 MiB decoded PNG limit), 422 invalid
fields/protected operation, 503 unavailable local data or GitHub write configuration. GitHub transport failures use the existing
502/503 behavior. OpenAPI exposes the concrete request and response models.
