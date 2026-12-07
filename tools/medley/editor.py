"""Local desktop MF package editor. Does not publish or access player saves."""

import datetime
import hashlib
import math
import pathlib
import sqlite3
import struct
import tkinter
import tkinter.filedialog
import tkinter.messagebox
import tkinter.ttk
import zoneinfo

import bootstrap
import package_tool


from npps4.system.medley import config


def png_image(blob: bytes) -> tkinter.PhotoImage:
    if len(blob) < 24 or blob[:8] != b"\x89PNG\r\n\x1a\n" or blob[12:16] != b"IHDR":
        raise ValueError("请选择有效的 PNG 图像")
    width, height = struct.unpack(">II", blob[16:24])
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError("需要最大边不超过4096的有效PNG")
    return tkinter.PhotoImage(data=blob, format="png")


class Editor:
    def __init__(self, root: tkinter.Tk):
        self.root = root
        root.title("MF 活动包编辑器 · 开发候选 0.2")
        root.geometry("1120x850")
        self.base = bootstrap.ROOT / "resources/events/medley_examples/period-1"
        self.event = config.Event.model_validate_json((self.base / "event.json").read_text(encoding="utf8"))
        self.reset_dates()
        self.rules = config.Rules.model_validate_json((self.base / "rules.json").read_text(encoding="utf8"))
        self.assets = {name: (self.base / name).read_bytes() for name in self.event.assets.files}
        self.variables = {}
        master = bootstrap.ROOT / "data/db/59.4/unit.db_"
        with sqlite3.connect(master.as_uri() + "?mode=ro", uri=True) as db:
            self.units = {r[0] for r in db.execute("SELECT unit_id FROM unit_m")}
        item_master = bootstrap.ROOT / "data/db/59.4/item.db_"
        with sqlite3.connect(item_master.as_uri() + "?mode=ro", uri=True) as db:
            self.items = {r[0] for r in db.execute("SELECT item_id FROM kg_item_m")}
        style = tkinter.ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 10))
        outer = tkinter.ttk.Frame(root, padding=16)
        outer.pack(fill="both", expand=True)
        tkinter.ttk.Label(outer, text="Medley Festival 活动包", font=("Microsoft YaHei UI", 20, "bold")).pack(
            anchor="w"
        )
        tkinter.ttk.Label(
            outer, text="离线准备与预览 · 不连接正式服 · 当前仅输出测试候选包", foreground="#8c4a13"
        ).pack(anchor="w", pady=(4, 12))
        buttons = tkinter.ttk.Frame(outer)
        buttons.pack(fill="x")
        for label, fn in [
            ("新建一期", self.new),
            ("导入活动包", self.load),
            ("导入歌池 CSV", lambda: self.table("songs", config.Song)),
            ("导入奖励 CSV", lambda: self.table("rewards", config.Reward)),
            ("导入应援 CSV", lambda: self.table("yell", config.Yell)),
            ("清空应援", self.clear_yell),
            ("导入排名奖励 CSV", self.rank_table),
        ]:
            tkinter.ttk.Button(buttons, text=label, command=lambda f=fn: self.safe(f)).pack(side="left", padx=(0, 6))
        form = tkinter.ttk.LabelFrame(
            outer, text="活动信息（日期包含时区，例如 2026-11-05T18:00:00-08:00）", padding=10
        )
        form.pack(fill="x", pady=10)
        fields = [
            ("name", "名称"),
            ("instance_id", "独立实例 ID"),
            ("historical_period", "历史期号/说明"),
            ("open_at", "展示开始"),
            ("start_at", "开放开局"),
            ("end_at", "停止开局"),
            ("settle_until", "结算宽限截止"),
            ("claim_until", "领奖截止"),
            ("close_at", "结束展示"),
        ]
        for index, (key, label) in enumerate(fields):
            row, column = divmod(index, 3)
            tkinter.ttk.Label(form, text=label).grid(row=row * 2, column=column, sticky="w", padx=5)
            var = tkinter.StringVar()
            tkinter.ttk.Entry(form, textvariable=var, width=34).grid(
                row=row * 2 + 1, column=column, sticky="ew", padx=5, pady=(0, 8)
            )
            self.variables[key] = var
            form.columnconfigure(column, weight=1)
        media = tkinter.ttk.Frame(outer)
        media.pack(fill="x")
        for key, label in [("background", "替换背景"), ("banner", "替换入口横幅"), ("title", "替换标题图")]:
            tkinter.ttk.Button(media, text=label, command=lambda k=key: self.safe(lambda: self.asset(k))).pack(
                side="left", padx=(0, 8)
            )
        tkinter.ttk.Button(media, text="预览并校验", command=lambda: self.safe(self.validate)).pack(
            side="right", padx=5
        )
        tkinter.ttk.Button(media, text="输出测试活动包", command=lambda: self.safe(self.save)).pack(
            side="right", padx=5
        )
        body = tkinter.ttk.PanedWindow(outer, orient="horizontal")
        body.pack(fill="both", expand=True, pady=10)
        self.preview = tkinter.Text(body, wrap="word", font=("Microsoft YaHei UI", 10), width=60)
        body.add(self.preview, weight=3)
        image_frame = tkinter.ttk.Frame(body)
        body.add(image_frame, weight=2)
        tkinter.ttk.Label(image_frame, text="背景预览（素材尺寸尚未完成原生界面验收）").pack(anchor="w")
        self.image_label = tkinter.ttk.Label(image_frame)
        self.image_label.pack(fill="both", expand=True)
        self.status = tkinter.StringVar(value="可先导入 period-2 的表格与素材，验证配置复用。")
        tkinter.ttk.Label(outer, textvariable=self.status).pack(anchor="w")
        self.populate()
        self.validate()

    def safe(self, fn) -> None:
        try:
            fn()
        except Exception as exc:
            tkinter.messagebox.showerror("请修正后重试", str(exc), parent=self.root)

    def populate(self) -> None:
        for key, var in self.variables.items():
            value = getattr(self.event, key)
            if key.endswith("_at") or key.endswith("_until"):
                value = datetime.datetime.fromtimestamp(value, zoneinfo.ZoneInfo("America/Los_Angeles")).isoformat()
            var.set(str(value))

    def new(self) -> None:
        # New instance must not reuse progress of any previous event.
        self.event.instance_id += 1
        self.event.name = "新一期 Medley Festival"
        self.event.rank_rewards = []
        self.event.yell = []
        self.reset_dates()
        self.populate()
        self.status.set("请填写新日期并导入本期歌池、奖励、素材；已清空应援编队配置。")

    def reset_dates(self) -> None:
        current = datetime.datetime.now(zoneinfo.ZoneInfo("America/Los_Angeles"))
        start = (current + datetime.timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        self.event.open_at = int(current.timestamp())
        self.event.start_at = int(start.timestamp())
        self.event.end_at = int((start + datetime.timedelta(days=7)).timestamp())
        self.event.settle_until = self.event.end_at + 3600
        self.event.claim_until = self.event.end_at + 7 * 86400
        self.event.close_at = self.event.claim_until

    def collect(self) -> config.Package:
        data = self.event.model_dump()
        for key, var in self.variables.items():
            value = var.get().strip()
            if key == "instance_id":
                data[key] = int(value)
            elif key.endswith("_at") or key.endswith("_until"):
                time = datetime.datetime.fromisoformat(value)
                if time.tzinfo is None:
                    raise ValueError("日期必须包含时区，例如 -08:00")
                data[key] = int(time.timestamp())
            else:
                data[key] = value
        self.event = config.Event.model_validate(data)
        package = config.Package(self.event, self.rules)
        package_tool.validate_catalog(package, package_tool.local_catalog(package.event.songs), self.units, self.items)
        return package

    def validate(self) -> config.Package:
        package = self.collect()
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", package_tool.preview(package))
        image = png_image(self.assets[self.event.assets.background])
        scale = max(1, math.ceil(image.width() / 400), math.ceil(image.height() / 340))
        self.tk_image = image.subsample(scale)
        self.image_label.configure(image=self.tk_image)
        self.status.set("结构、谱面目录、卡片ID与奖励校验通过；仍为未实机验证的候选。")
        return package

    def table(self, field: str, model) -> None:
        filename = tkinter.filedialog.askopenfilename(
            title="选择 CSV 表格", filetypes=[("CSV", "*.csv")], initialdir=self.base
        )
        if filename:
            setattr(self.event, field, package_tool.rows(pathlib.Path(filename), model))
            self.validate()

    def rank_table(self) -> None:
        filename = tkinter.filedialog.askopenfilename(
            title="排名奖励 CSV", filetypes=[("CSV", "*.csv")], initialdir=self.base
        )
        if filename:
            self.event.rank_rewards = package_tool.rank_rows(pathlib.Path(filename))
            self.validate()

    def clear_yell(self) -> None:
        self.event.yell = []
        self.validate()

    def asset(self, field: str) -> None:
        filename = tkinter.filedialog.askopenfilename(title="选择 PNG 图片", filetypes=[("PNG", "*.png")])
        if filename:
            blob = pathlib.Path(filename).read_bytes()
            png_image(blob)
            path = "assets/" + field + ".png"
            self.assets[path] = blob
            setattr(self.event.assets, field, path)
            self.event.assets.files[path] = hashlib.sha256(blob).hexdigest()
            self.event.assets.binding_verified = False
            self.validate()

    def load(self) -> None:
        filename = tkinter.filedialog.askopenfilename(filetypes=[("MF 活动包", "*.mfpack")])
        if filename:
            package, self.assets = package_tool.import_package(pathlib.Path(filename))
            self.event, self.rules = package.event, package.rules
            self.populate()
            self.validate()

    def save(self) -> None:
        package = self.validate()
        filename = tkinter.filedialog.asksaveasfilename(
            defaultextension=".mfpack",
            initialfile=f"MF-{self.event.instance_id}-candidate.mfpack",
            filetypes=[("MF 活动包", "*.mfpack")],
        )
        if filename:
            package_tool.export_package(package, self.assets, pathlib.Path(filename))
            self.status.set("测试候选活动包已输出。未部署；原生客户端与资源仍待验收。")


if __name__ == "__main__":
    root = tkinter.Tk()
    Editor(root)
    root.mainloop()
