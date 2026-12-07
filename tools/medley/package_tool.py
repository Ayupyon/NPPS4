"""Validated offline activity packages; no server/database writes."""

import csv
import hashlib
import io
import json
import pathlib
import sqlite3
import zipfile

import bootstrap

from npps4.system.medley import config
from npps4.system.medley.archive import import_package


def local_catalog(songs: list[config.Song]) -> dict[int, dict]:
    master = bootstrap.ROOT / "data/db/59.4/live.db_"
    catalog = {}
    with sqlite3.connect(master.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        for song in songs:
            row = db.execute("SELECT * FROM live_setting_m WHERE live_setting_id=?", (song.live_setting_id,)).fetchone()
            if not row:
                continue
            base = (bootstrap.ROOT / "resources/beatmaps").resolve()
            path = (base / row["notes_setting_asset"]).resolve()
            if not path.is_relative_to(base) or not path.is_file():
                continue
            raw = path.read_bytes()
            catalog[song.live_setting_id] = dict(
                track_id=row["live_track_id"],
                attribute=row["attribute_icon_id"],
                difficulty=row["difficulty"],
                score_s=row["s_rank_score"],
                notes=len(json.loads(raw)),
                chart_sha256=hashlib.sha256(raw).hexdigest(),
            )
    return catalog


def rows(path: pathlib.Path, model: type[config.Model]) -> list[config.Model]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("表格列名为空或重复")
        result = []
        for line, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f"第{line}行列数错误")
            value = {}
            for key, item in row.items():
                if key not in model.model_fields:
                    raise ValueError(f"未知列 {key}")
                if item is None:
                    raise ValueError(f"第{line}行缺少{key}")
                field = model.model_fields[key]
                if field.annotation is int:
                    try:
                        value[key] = int(item.strip())
                    except ValueError:
                        raise ValueError(f"第{line}行{key}需要整数") from None
                elif field.annotation is bool:
                    if item.lower() not in ("true", "false", "1", "0"):
                        raise ValueError(f"第{line}行{key}需要true或false")
                    value[key] = item.lower() in ("true", "1")
                else:
                    value[key] = item.strip()
            result.append(model.model_validate(value))
    return result


def rank_rows(path: pathlib.Path) -> list[config.RankReward]:
    fields = ["metric", "first", "last", "key", "kind", "item_id", "amount"]
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != fields:
            raise ValueError("排名奖励 CSV 表头应为 " + ",".join(fields))
        result = []
        for n, row in enumerate(reader, 2):
            try:
                if None in row:
                    raise ValueError("多余列")
                reward = config.Reward(
                    key=row["key"],
                    threshold=1,
                    kind=row["kind"],
                    item_id=int(row["item_id"]),
                    amount=int(row["amount"]),
                )
                result.append(
                    config.RankReward(
                        metric=row["metric"], first=int(row["first"]), last=int(row["last"]), reward=reward
                    )
                )
            except (ValueError, TypeError) as exc:
                raise ValueError(f"排名奖励第{n}行无效") from exc
    return result


def validate_catalog(package: config.Package, catalog: dict[int, dict], units: set[int], items: set[int]) -> None:
    for song in package.event.songs:
        known = catalog.get(song.live_setting_id)
        fields = ("track_id", "attribute", "difficulty", "notes", "score_s", "chart_sha256")
        if not known or any(known[k] != getattr(song, k) for k in fields):
            raise ValueError(f"谱面{song.live_setting_id}不在核验目录或数据不匹配")
    for card in package.event.yell:
        if card.unit_id not in units:
            raise ValueError(f"无效应援卡 {card.unit_id}")
    for reward in [*package.event.rewards, *(r.reward for r in package.event.rank_rewards)]:
        if reward.kind == "unit" and reward.item_id not in units:
            raise ValueError(f"无效奖励卡 {reward.item_id}")
        if reward.kind == "item" and reward.item_id not in items:
            raise ValueError(f"未知奖励道具 {reward.item_id}")


def export_package(package: config.Package, assets: dict[str, bytes], destination: pathlib.Path) -> dict:
    expected = package.event.assets.files
    if set(expected) != set(assets):
        raise ValueError("素材列表不完整或包含未声明的文件")
    for path, blob in assets.items():
        if len(blob) > 30_000_000 or hashlib.sha256(blob).hexdigest() != expected[path]:
            raise ValueError(f"素材校验失败 {path}")
    # Exclusive creation avoids accidental overwrite of an existing package.
    with destination.open("xb") as output:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("event.json", package.event.model_dump_json(indent=2))
            archive.writestr("rules.json", package.rules.model_dump_json(indent=2))
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "sha256": package.sha256,
                        "deployable": False,
                        "native_client_verified": False,
                    },
                    indent=2,
                ),
            )
            for path, blob in assets.items():
                archive.writestr(path, blob)
    return {
        "path": str(destination.resolve()),
        "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "package_sha256": package.sha256,
        "deployable": False,
    }


def preview(package: config.Package) -> str:
    e, r = package.event, package.rules
    text = [
        e.name,
        f"实例 {e.instance_id} / {e.historical_period}",
        f"共享模板 {r.version}",
        f"歌曲 {len({s.track_id for s in e.songs})} 首 / 谱面 {len(e.songs)} 张",
        "主曲1至3首；逐曲重置体力；TOTAL COMBO按主曲记录",
        f'LP倍率：{r.lp_factors}；安可：{"开启" if r.encore_enabled else "阶段性关闭"}',
        "PT与安可收益：自定义候选规则，未确认官服完整公式",
        f"排名：PT / 主曲 SCORE，结算宽限结束后冻结；已配置 {len(e.rank_rewards)} 项排名奖励",
        "",
        "累计奖励",
    ]
    text += [
        f"{v.threshold} PT  |  {v.key}  |  {v.kind} ID {v.item_id} × {v.amount}"
        for v in sorted(e.rewards, key=lambda x: (x.threshold, x.key))
    ]
    text += ["", "应援卡（增量；总倍率从100%开始相加）"]
    text += [f"unit_id {v.unit_id}  |  未觉醒 +{v.amount}% / 觉醒 +{v.rank_max_amount}%" for v in e.yell]
    text += [
        f"{r.metric} 第{r.first}～{r.last}名 | {r.reward.kind} ID {r.reward.item_id} × {r.reward.amount}"
        for r in e.rank_rewards
    ]
    if not e.yell:
        text.append("无当期加成")
    text += ["", "未通过上线验收：原生协议、动态资源、两端手机实机。"]
    if not e.assets.binding_verified:
        text.append("页面素材尚未转换并验证游戏资源绑定；图片预览不代表客户端可显示。")
    if any(not s.resource_verified for s in e.songs):
        text.append("部分歌曲仅核验了本地谱面，音频/封面动态下载未验收。")
    return "\n".join(text)
