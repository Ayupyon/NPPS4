"""Read-only NPPS4 session sampler and local Tk dashboard (Python standard library only)."""

import argparse
import contextlib
import csv
import datetime
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
import tkinter
import tkinter.filedialog
import tkinter.messagebox
import tkinter.ttk
import tomllib
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATE = ROOT / "data" / "online-monitor"
HISTORY = STATE / "history-60s.sqlite3"
INTERVAL = 5
WINDOW = 60
SERVER = "http://127.0.0.1:51376/"


def source_database() -> pathlib.Path:
    config_path = pathlib.Path(os.environ.get("NPPS4_CONFIG", ROOT / "config.toml"))
    with config_path.open("rb") as stream:
        config = tomllib.load(stream)
    url = os.environ.get("NPPS4_CONFIG_DATABASE_URL", config["database"]["url"])
    prefix = "sqlite+aiosqlite:///"
    if not url.startswith(prefix) or "?" in url:
        raise ValueError("此工具当前支持本机 SQLite 数据库；配置中的数据库类型不受支持。")
    return (ROOT / url[len(prefix) :]).resolve()


def open_history(path: pathlib.Path = HISTORY, source: pathlib.Path | None = None) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS samples ("
        "at INTEGER PRIMARY KEY, count INTEGER, error TEXT);"
    )
    if source is not None:
        identity = json.dumps([str(source.resolve()), WINDOW, INTERVAL, SERVER])
        conn.execute("INSERT OR IGNORE INTO metadata VALUES ('source', ?)", (identity,))
        saved = conn.execute("SELECT value FROM metadata WHERE key='source'").fetchone()[0]
        if saved != identity:
            conn.close()
            raise ValueError("数据源或统计口径已改变。请为新的服务器使用独立历史目录，不能混用旧纪录。")
    conn.commit()
    return conn


def read_count(source: pathlib.Path, now: int) -> int:
    # mode=ro forbids creating a missing game DB or writing to an existing one.
    with contextlib.closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        return conn.execute(
            'SELECT COUNT(DISTINCT user_id) FROM "session" '
            "WHERE user_id > 0 AND last_accessed > ? AND last_accessed <= ?",
            (now - WINDOW, now),
        ).fetchone()[0]


def probe_server() -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(SERVER, timeout=2) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")


def collect_sample(conn: sqlite3.Connection, source: pathlib.Path) -> None:
    now = int(time.time())
    try:
        probe_server()
        count = read_count(source, now)
        error = None
    except Exception as exc:
        # Unavailable is never recorded as zero players.
        count, error = None, f"{type(exc).__name__}: {exc}"
    conn.execute("INSERT OR IGNORE INTO samples VALUES (?, ?, ?)", (now, count, error))
    conn.commit()


def report(conn: sqlite3.Connection, start: int, end: int, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    if end < start:
        raise ValueError("结束时间必须晚于开始时间。")
    latest = conn.execute("SELECT * FROM samples ORDER BY at DESC LIMIT 1").fetchone()
    first = conn.execute("SELECT MIN(at) FROM samples").fetchone()[0]
    peak = conn.execute(
        "SELECT at, count FROM samples WHERE count IS NOT NULL ORDER BY count DESC, at LIMIT 1"
    ).fetchone()
    rows = conn.execute("SELECT * FROM samples WHERE at BETWEEN ? AND ? ORDER BY at", (start, end)).fetchall()
    valid = [r for r in rows if r["count"] is not None]
    period_peak = max(valid, key=lambda r: r["count"]) if valid else None
    missing = sum(r["count"] is None for r in rows)
    gaps = sum(b["at"] - a["at"] > INTERVAL * 3 for a, b in zip(rows, rows[1:]))
    partial = (
        not rows or rows[0]["at"] > start + INTERVAL * 3 or rows[-1]["at"] < end - INTERVAL * 3 or bool(missing or gaps)
    )
    return {
        "current": latest["count"] if latest and 0 <= now - latest["at"] <= INTERVAL * 3 else None,
        "latest": dict(latest) if latest else None,
        "first": first,
        "peak": dict(peak) if peak else None,
        "period_peak": {"at": period_peak["at"], "count": period_peak["count"]} if period_peak else None,
        "partial": partial,
        "failed_samples": missing,
        "gaps": gaps,
        "rows": [dict(r) for r in rows],
    }


@contextlib.contextmanager
def collector_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "collector.lock").open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def collect_forever() -> None:
    with collector_lock() as acquired:
        if not acquired:
            return
        source = source_database()
        with contextlib.closing(open_history(source=source)) as conn:
            while True:
                tick = time.monotonic()
                collect_sample(conn, source)
                time.sleep(max(0.1, INTERVAL - (time.monotonic() - tick)))


def ensure_collector() -> None:
    source = source_database()
    with contextlib.closing(open_history(source=source)) as conn:
        latest = conn.execute("SELECT MAX(at) FROM samples").fetchone()[0]
        if latest is not None and 0 <= time.time() - latest < INTERVAL * 3:
            return
    python = pathlib.Path(sys.executable)
    if os.name == "nt" and python.with_name("pythonw.exe").exists():
        python = python.with_name("pythonw.exe")
    with (STATE / "collector.log").open("ab") as log:
        subprocess.Popen(
            [str(python), str(pathlib.Path(__file__).resolve()), "--collect"],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
    deadline = time.monotonic() + 12
    with contextlib.closing(open_history(source=source)) as conn:
        while time.monotonic() < deadline:
            latest = conn.execute("SELECT MAX(at) FROM samples").fetchone()[0]
            if latest is not None and 0 <= time.time() - latest < INTERVAL * 3:
                return
            time.sleep(0.25)
    raise RuntimeError("采集器没有写入记录，请查看 data/online-monitor/collector.log。")


def stamp(value: int | None) -> str:
    return datetime.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S") if value is not None else "暂无记录"


def peak_label(value: dict | None) -> str:
    return f"{value['count']} 人\n{stamp(value['at'])}" if value else "暂无数据"


class Dashboard:
    def __init__(self, root: tkinter.Tk):
        self.root = root
        self.conn = open_history(source=source_database())
        self.rows = []
        root.title("NPPS4 · 在线人数监测")
        root.geometry("1000x740")
        root.minsize(900, 670)
        root.configure(bg="#f2f5fa")
        style = tkinter.ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f2f5fa")
        style.configure("TLabel", background="#f2f5fa", font=("Microsoft YaHei UI", 10))
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=7)
        frame = tkinter.ttk.Frame(root, padding=22)
        frame.pack(fill="both", expand=True)
        tkinter.ttk.Label(frame, text="服务器在线人数", font=("Microsoft YaHei UI", 23, "bold")).pack(anchor="w")
        tkinter.ttk.Label(frame, text="最近 1 分钟有请求的去重账号 · 每 5 秒采集 · 本机时间显示").pack(
            anchor="w", pady=(4, 15)
        )
        cards = tkinter.ttk.Frame(frame)
        cards.pack(fill="x")
        self.card_values = []
        for title in ["当前活跃在线", "所选时段采样峰值", "监测以来采样峰值"]:
            card = tkinter.Frame(cards, bg="white", padx=18, pady=14)
            card.pack(side="left", expand=True, fill="both", padx=(0, 8))
            tkinter.Label(card, text=title, bg="white", fg="#536174", font=("Microsoft YaHei UI", 11)).pack(anchor="w")
            value = tkinter.StringVar(value="读取中…")
            tkinter.Label(
                card,
                textvariable=value,
                bg="white",
                fg="#214f83",
                font=("Microsoft YaHei UI", 16, "bold"),
                justify="left",
            ).pack(anchor="w", pady=(10, 0))
            self.card_values.append(value)
        self.status = tkinter.StringVar()
        tkinter.ttk.Label(frame, textvariable=self.status, wraplength=940).pack(anchor="w", pady=12)
        controls = tkinter.ttk.Frame(frame)
        controls.pack(fill="x")
        self.period = tkinter.StringVar(value="过去 24 小时")
        combo = tkinter.ttk.Combobox(
            controls,
            textvariable=self.period,
            state="readonly",
            width=15,
            values=["过去 1 小时", "过去 24 小时", "过去 7 天", "过去 30 天", "全部监测记录", "自定义"],
        )
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda event: self.refresh())
        self.begin = tkinter.StringVar(value=stamp(int(time.time()) - 86400))
        self.end = tkinter.StringVar(value=stamp(int(time.time())))
        for text, variable in [("从", self.begin), ("至", self.end)]:
            tkinter.ttk.Label(controls, text=text).pack(side="left", padx=6)
            tkinter.ttk.Entry(controls, textvariable=variable, width=20).pack(side="left")
        tkinter.ttk.Button(controls, text="查询", command=self.refresh).pack(side="left", padx=6)
        tkinter.ttk.Button(controls, text="导出 CSV", command=self.export).pack(side="right")
        self.coverage = tkinter.StringVar()
        tkinter.ttk.Label(frame, textvariable=self.coverage, wraplength=940).pack(anchor="w", pady=10)
        self.chart = tkinter.Canvas(frame, background="white", height=230, highlightthickness=0)
        self.chart.pack(fill="both", expand=True)
        self.chart.bind("<Configure>", lambda event: self.draw())
        note = (
            "开服以来峰值：未知（安装监测前没有完整人数历史）。本工具只展示实际采集到的峰值。\n"
            "人数是活跃度估计：演出或停留页面超过 1 分钟无请求可能被判离线；退出后约 1 分钟加刷新延迟消失。\n"
            "采样可能遗漏两个采集点之间的短暂峰值；服务不可达或采集失败显示未知，不计作 0 人。\n"
            "关闭此窗口后后台继续记录；电脑重启后，双击开服工具或本工具即可恢复。历史保存在 data/online-monitor。"
        )
        tkinter.ttk.Label(frame, text=note, wraplength=940, foreground="#5d6878").pack(anchor="w", pady=(14, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.tick()

    def close(self) -> None:
        self.conn.close()
        self.root.destroy()

    def tick(self) -> None:
        self.refresh()
        self.root.after(INTERVAL * 1000, self.tick)

    def refresh(self) -> None:
        try:
            now = int(time.time())
            durations = {"过去 1 小时": 3600, "过去 24 小时": 86400, "过去 7 天": 604800, "过去 30 天": 2592000}
            period = self.period.get()
            if period == "自定义":
                start = int(datetime.datetime.fromisoformat(self.begin.get()).timestamp())
                end = int(datetime.datetime.fromisoformat(self.end.get()).timestamp())
                if end > now:
                    raise ValueError("结束时间不能晚于当前时间。")
            elif period == "全部监测记录":
                start = self.conn.execute("SELECT MIN(at) FROM samples").fetchone()[0] or now
                end = now
            else:
                start, end = now - durations[period], now
            result = report(self.conn, start, end, now)
            self.rows = result["rows"]
            self.card_values[0].set(f"{result['current']} 人" if result["current"] is not None else "未知 / 未连接")
            self.card_values[1].set(peak_label(result["period_peak"]))
            self.card_values[2].set(peak_label(result["peak"]))
            latest = result["latest"]
            detail = (
                "采集正常" if result["current"] is not None else "采集不可用；请检查本地服务、采集进程及 collector.log"
            )
            if latest and latest["error"]:
                detail = "服务或数据库不可达：" + latest["error"][:160]
            self.status.set(
                f"{detail}\n最近采集：{stamp(latest['at'] if latest else None)}    首次监测：{stamp(result['first'])}"
            )
            coverage = "记录不完整，仅代表已采集数据" if result["partial"] else "所选时段采集连续（5 秒采样）"
            self.coverage.set(
                f"{stamp(start)} → {stamp(end)}\n{coverage}；失败点 {result['failed_samples']}，中断段 {result['gaps']}。"
            )
            self.draw()
        except Exception as exc:
            self.coverage.set(f"查询失败：{exc}")
            self.rows = []
            for value in self.card_values:
                value.set("查询失败")
            self.draw()

    def draw(self) -> None:
        canvas = self.chart
        canvas.delete("all")
        width, height = max(200, canvas.winfo_width()), max(100, canvas.winfo_height())
        valid = [r for r in self.rows if r["count"] is not None]
        if not valid:
            canvas.create_text(width / 2, height / 2, text="此时段暂无有效采样", fill="#718096")
            return
        start, end = self.rows[0]["at"], self.rows[-1]["at"]
        maximum = max(1, max(r["count"] for r in valid))
        canvas.create_line(45, 20, 45, height - 30, width - 20, height - 30, fill="#cbd5e1")
        canvas.create_text(22, 20, text=str(maximum), fill="#536174")
        canvas.create_text(22, height - 30, text="0", fill="#536174")
        canvas.create_text(45, height - 12, text=stamp(start), anchor="w", fill="#536174")
        canvas.create_text(width - 20, height - 12, text=stamp(end), anchor="e", fill="#536174")
        # Aggregate per screen column using min/max, retaining spikes without millions of canvas items.
        buckets = {}
        for row in self.rows:
            x = int(45 + (width - 65) * (row["at"] - start) / max(1, end - start))
            buckets.setdefault(x, []).append(row["count"])
        for x, values in buckets.items():
            counts = [v for v in values if v is not None]
            if counts:
                top = height - 30 - (height - 50) * max(counts) / maximum
                bottom = height - 30 - (height - 50) * min(counts) / maximum
                canvas.create_line(x, top, x, max(top + 2, bottom), fill="#2d72b8", width=2)

    def export(self) -> None:
        self.refresh()
        if not self.rows:
            tkinter.messagebox.showinfo("导出", "所选时段没有可导出的记录。")
            return
        filename = tkinter.filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile="online-samples.csv", filetypes=[("CSV", "*.csv")]
        )
        if filename:
            try:
                with open(filename, "w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["unix_seconds", "local_time", "active_accounts_1min", "error"])
                    writer.writerows((r["at"], stamp(r["at"]), r["count"], r["error"]) for r in self.rows)
            except OSError as exc:
                tkinter.messagebox.showerror("导出失败", str(exc))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="Run background collector only")
    parser.add_argument("--start-collector", action="store_true", help="Ensure collector runs, then exit")
    parser.add_argument("--status", action="store_true", help="Print current and recorded peaks as JSON")
    args = parser.parse_args()
    if args.collect:
        collect_forever()
    elif args.status:
        with contextlib.closing(open_history(source=source_database())) as conn:
            result = report(conn, int(time.time()) - 86400, int(time.time()))
            result.pop("rows")
            print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        ensure_collector()
        if not args.start_collector:
            root = tkinter.Tk()
            Dashboard(root)
            root.mainloop()


if __name__ == "__main__":
    main()
