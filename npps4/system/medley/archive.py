"""Read versioned, integrity-checked MF archives without extracting files."""

import hashlib
import json
import pathlib
import zipfile

from . import config


def import_package(source: pathlib.Path) -> tuple[config.Package, dict[str, bytes]]:
    with zipfile.ZipFile(source) as archive:
        infos = archive.infolist()
        names = [i.filename for i in infos]
        if len(names) != len(set(names)) or len(names) > 100 or sum(i.file_size for i in infos) > 100_000_000:
            raise ValueError("活动包重复条目或大小超限")
        for info in infos:
            path = pathlib.PurePosixPath(info.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in info.filename or ":" in info.filename:
                raise ValueError("活动包包含不安全路径")
        for name in ("event.json", "rules.json", "manifest.json"):
            if name not in names:
                raise ValueError(f"活动包缺少{name}")
        package = config.Package(
            config.Event.model_validate_json(archive.read("event.json")),
            config.Rules.model_validate_json(archive.read("rules.json")),
        )
        manifest = json.loads(archive.read("manifest.json"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("sha256") != package.sha256
        ):
            raise ValueError("活动包内容校验失败")
        if set(names) != {"event.json", "rules.json", "manifest.json", *package.event.assets.files}:
            raise ValueError("活动包包含未声明内容")
        assets = {name: archive.read(name) for name in package.event.assets.files}
        for name, blob in assets.items():
            if hashlib.sha256(blob).hexdigest() != package.event.assets.files[name]:
                raise ValueError(f"资源被修改 {name}")
        return package, assets
