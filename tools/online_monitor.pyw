"""Console-free entry point with visible startup errors and a diagnostic log."""

import datetime
import tkinter
import tkinter.messagebox
import traceback

import online_monitor

if __name__ == "__main__":
    try:
        online_monitor.main()
    except Exception:
        detail = traceback.format_exc()
        log = online_monitor.STATE / "dashboard.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as stream:
                stream.write(f"\n{datetime.datetime.now().isoformat()}\n{detail}")
        except OSError:
            pass
        root = tkinter.Tk()
        root.withdraw()
        tkinter.messagebox.showerror("在线人数监测启动失败", f"请查看日志：{log}\n\n{detail[-1200:]}", parent=root)
        root.destroy()
