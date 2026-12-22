#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同济讲堂助手 —— cookie 续期/推送、守护控制、日志与参数的桌面前台。

直接双击（pythonw 启动，不会出现控制台窗口）：
    pythonw.exe tjh_app.py
后台每小时自动检查（计划任务用 pythonw 运行，同样无窗口）：
    pythonw.exe tjh_app.py --auto
"""
from __future__ import annotations

import os
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
# Windows 壳层/快捷方式对工作区路径下的图标读取不稳定，安装到本地 AppData 再引用。
LOCAL_ICON_DIR = Path(os.environ.get("LOCALAPPDATA", str(ROOT / ".local"))) / "TongjiLectureHelper"
ICON_ICO = LOCAL_ICON_DIR / "tjh.ico"
ICON_PNG = LOCAL_ICON_DIR / "tjh.png"
SOURCE_ICON_ICO = ASSETS / "tjh-v3.ico"
SOURCE_ICON_PNG = ASSETS / "tjh-v3.png"
COOKIE = ROOT / "cookie.txt"
PUSH_LOG = ROOT / "push.log"
SKIP = ROOT / "skip.txt"
APP_LOG = ROOT / "app.log"


def ensure_local_icons() -> None:
    try:
        LOCAL_ICON_DIR.mkdir(parents=True, exist_ok=True)
        for src, dst in ((SOURCE_ICON_ICO, ICON_ICO), (SOURCE_ICON_PNG, ICON_PNG)):
            if src.exists():
                shutil.copy2(src, dst)
    except OSError:
        pass

SSH_HOST = "root@10.30.41.183"
SSH_PORT = "22085"
REMOTE_DIR = "/ics2/tj-lecture"
FLAG = f"{REMOTE_DIR}/NEED_COOKIE"
SSH_OPTS = [
    "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
]
SCP_OPTS = [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
]
SSH = shutil.which("ssh") or "ssh"
SCP = shutil.which("scp") or "scp"
POWERSHELL = shutil.which("powershell") or "powershell"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
TASK_NAME = "TJLectureCookiePush"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SECRET_RE = re.compile(r"(PG\.ASP\.(?:Session|WeiXinCode)\.ID\s*=\s*)[^\s;]+")


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def append_log(path: Path, msg: str) -> None:
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{stamp()} {msg}\n")
    except OSError:
        pass


def mask_secret(text: str) -> str:
    """抹掉会话凭证，任何展示/日志都先走这里。"""
    return SECRET_RE.sub(r"\1…", text or "")


def session_short(text: str) -> str:
    m = re.search(r"PG\.ASP\.Session\.ID=([0-9a-fA-F]{8})", text or "")
    return (m.group(1) + "…") if m else "—"


def run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(ROOT),
        creationflags=CREATE_NO_WINDOW,
    )


def ssh(command: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return run([SSH] + SSH_OPTS + ["-p", SSH_PORT, SSH_HOST, command], timeout=timeout)


def scp(local: Path, remote_path: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return run([SCP] + SCP_OPTS + ["-P", SSH_PORT, str(local), f"{SSH_HOST}:{remote_path}"], timeout=timeout)


def harden_local_cookie() -> None:
    """Windows 上只允许当前用户、SYSTEM、管理员读取 cookie.txt。"""
    if os.name != "nt" or not COOKIE.exists():
        return
    ps = (
        "$sid=(New-Object System.Security.Principal.WindowsIdentity).User.Value; "
        f"icacls '{COOKIE}' /inheritance:r /grant:r \"*$sid:F\" "
        "\"*S-1-5-18:F\" \"*S-1-5-32-544:F\" | Out-Null"
    )
    try:
        run([POWERSHELL, "-NoProfile", "-Command", ps], timeout=20)
    except Exception:
        pass


def harden_remote() -> None:
    """scp 之后重新收紧服务器凭证/日志权限（scp 可能把 cookie.txt 变成 644）。"""
    cmd = (
        f"chmod 600 {REMOTE_DIR}/cookie.txt {REMOTE_DIR}/watch-state.json "
        f"{REMOTE_DIR}/skip.txt {REMOTE_DIR}/*.log 2>/dev/null; "
        f"chmod 700 {REMOTE_DIR}/traces {REMOTE_DIR} 2>/dev/null; true"
    )
    try:
        ssh(cmd, timeout=20)
    except Exception:
        pass


def refresh_cookie(timeout: float = 300) -> subprocess.CompletedProcess:
    result = run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "refresh-cookie.ps1")],
        timeout=timeout,
    )
    harden_local_cookie()
    return result


def auto_check(force: bool = False) -> int:
    """无窗口自动检查：服务端缺 cookie 才续期并推送。返回 0/1。"""
    append_log(PUSH_LOG, "[*] 0/2 检查服务器是否需要新 cookie ...")
    try:
        probe = ssh(f"test -f {FLAG} && echo NEED || echo OK", timeout=30)
    except subprocess.TimeoutExpired:
        append_log(PUSH_LOG, "[x] SSH 探测 30 秒无响应（网络不通），本次跳过")
        return 1
    out = probe.stdout or ""
    if not out.strip():
        err = (probe.stderr or "").strip().replace("\n", " ")[:160]
        append_log(PUSH_LOG, f"[x] SSH 失败：{err or '无输出'}")
        return 1
    if not force and "NEED" not in out:
        append_log(PUSH_LOG, "[=] 服务器 cookie 正常，跳过（--force 可强制推送）")
        return 0

    append_log(PUSH_LOG, "[!] 服务器缺 cookie，开始续期")
    append_log(PUSH_LOG, "[*] 1/2 从微信本地库续期 ...")
    try:
        rr = refresh_cookie()
    except subprocess.TimeoutExpired:
        append_log(PUSH_LOG, "[x] 续期超时")
        return 1
    if rr.returncode != 0:
        tail = ((rr.stdout or "") + (rr.stderr or "")).strip().splitlines()
        append_log(PUSH_LOG, "[x] 续期失败：微信里可能还没重新登录，先在电脑微信打开一次讲座页")
        for line in tail[-3:]:
            append_log(PUSH_LOG, f"    {mask_secret(line)[:200]}")
        return 1

    append_log(PUSH_LOG, "[*] 2/2 推送到服务器 ...")
    try:
        sp = scp(COOKIE, f"{REMOTE_DIR}/cookie.txt")
    except subprocess.TimeoutExpired:
        append_log(PUSH_LOG, "[x] scp 120 秒无响应，推送失败")
        return 1
    if sp.returncode != 0:
        append_log(PUSH_LOG, "[x] 推送失败：检查 SSH 是否可连")
        return 1
    harden_remote()
    append_log(PUSH_LOG, "[ok] 已推送，服务器守护会在 5 分钟内自动加载")
    return 0


def force_push_existing() -> int:
    """不重新提取，直接把当前 cookie.txt 推到服务器。"""
    append_log(PUSH_LOG, "[*] 强制推送当前本地 cookie ...")
    if not COOKIE.exists():
        append_log(PUSH_LOG, "[x] 本地没有 cookie.txt")
        return 1
    try:
        sp = scp(COOKIE, f"{REMOTE_DIR}/cookie.txt")
    except subprocess.TimeoutExpired:
        append_log(PUSH_LOG, "[x] scp 120 秒无响应，推送失败")
        return 1
    if sp.returncode != 0:
        append_log(PUSH_LOG, "[x] 推送失败：检查 SSH 是否可连")
        return 1
    harden_remote()
    append_log(PUSH_LOG, "[ok] 已推送当前 cookie")
    return 0


def service_action(action: str) -> subprocess.CompletedProcess:
    return ssh(f"systemctl {action} tj-lecture", timeout=30)


def fix_scheduled_task() -> subprocess.CompletedProcess:
    """把每小时任务改成用 pythonw 跑本应用 --auto，彻底不再弹终端。"""
    app = str(ROOT / "tjh_app.py")
    ps = f"""
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute '{PYTHONW}' -Argument '"{app}" --auto' -WorkingDirectory '{ROOT}'
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 60)
$settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
"""
    return run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], timeout=60)


def scheduled_task_is_silent() -> bool:
    """当前任务是否已经用 pythonw 运行（读取任务 XML 不需要管理员权限）。"""
    try:
        r = run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"], timeout=20)
    except Exception:
        return False
    return r.returncode == 0 and "pythonw" in (r.stdout or "")


def apply_params(level: str, poll: str, lead: str, interval: str,
                 no_pickup: bool = False) -> subprocess.CompletedProcess:
    lv = int(level)
    if lv not in (0, 1, 2):
        raise ValueError("level 只能是 0/1/2")
    pv, lv2, iv = float(poll), float(lead), float(interval)
    if not (0.2 <= pv <= 600) or not (0 <= lv2 <= 10) or not (0.02 <= iv <= 5):
        raise ValueError("参数超出允许范围")
    flags = f"--level {lv} --poll {pv} --lead {lv2} --interval {iv}"
    if no_pickup:
        flags += " --no-pickup"
    cmd = (
        "sed -i 's#^ExecStart=.*#ExecStart=/usr/bin/python3 /ics2/tj-lecture/watch.py "
        f"{flags}"
        "#' /etc/systemd/system/tj-lecture.service && systemctl daemon-reload && systemctl restart tj-lecture"
    )
    return ssh(cmd, timeout=30)


def validate_skip_text(text: str) -> tuple[bool, str]:
    if len(text) > 20000:
        return False, "名单超过 20000 字符"
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not re.fullmatch(r"[0-9a-fA-F]{32}", s):
            return False, f"第 {i} 行不是 32 位 DataId：{s[:24]}"
    return True, ""


def load_skip_from_server() -> str:
    r = ssh(f"cat {REMOTE_DIR}/skip.txt 2>/dev/null", timeout=20)
    return r.stdout or ""


def save_skip_to_server(text: str) -> subprocess.CompletedProcess:
    ok, why = validate_skip_text(text)
    if not ok:
        raise ValueError(why)
    SKIP.write_text(text, encoding="utf-8")
    return scp(SKIP, f"{REMOTE_DIR}/skip.txt")


def local_cookie_info() -> str:
    if not COOKIE.exists():
        return "（本地还没有 cookie.txt）"
    try:
        head = COOKIE.read_text(encoding="utf-8", errors="replace").strip()
        mtime = datetime.fromtimestamp(COOKIE.stat().st_mtime)
        expire = datetime.fromtimestamp(COOKIE.stat().st_mtime + 86400)
        return f"{session_short(head)} · {mtime:%m-%d %H:%M} 提取 · 约 {expire:%m-%d %H:%M} 到期"
    except OSError as exc:
        return f"读取失败：{exc}"


def _tail(path: Path, n: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except OSError:
        return ""


def status_snapshot() -> dict:
    cmd = (
        "echo STATE=$(systemctl is-active tj-lecture 2>/dev/null); "
        "echo ENABLED=$(systemctl is-enabled tj-lecture 2>/dev/null); "
        f"echo NEED=$(test -f {FLAG} && echo yes || echo no); "
        f"echo RCOOKIE=$(head -c 80 {REMOTE_DIR}/cookie.txt 2>/dev/null); "
        "echo EXEC=$(grep '^ExecStart=' /etc/systemd/system/tj-lecture.service 2>/dev/null); "
        "echo '---LOG---'; "
        f"tail -n 12 {REMOTE_DIR}/watch.log"
    )
    try:
        r = ssh(cmd, timeout=25)
    except subprocess.TimeoutExpired:
        return {"error": "SSH 超时（25 秒）"}
    out = r.stdout or ""
    if not out.strip():
        return {"error": (r.stderr or "SSH 无输出").strip()[:200]}
    data: dict = {}
    log_lines = []
    in_log = False
    for line in out.splitlines():
        if line.strip() == "---LOG---":
            in_log = True
            continue
        if in_log:
            log_lines.append(line)
            continue
        for key in ("STATE", "ENABLED", "NEED", "RCOOKIE", "EXEC"):
            if line.startswith(key + "="):
                data[key] = line.split("=", 1)[1].strip()
    data["RCOOKIE"] = session_short(data.get("RCOOKIE", ""))
    data["LOG"] = "\n".join(log_lines)
    data["LOCAL_COOKIE"] = local_cookie_info()
    data["PUSH_TAIL"] = _tail(PUSH_LOG, 1)
    return data


def remote_trace_data() -> tuple[str, dict]:
    """拉今天的 trace 原文 + watch-state 里的 title 映射。"""
    cmd = (
        "echo '---TRACE---'; "
        f"tail -n 800 {REMOTE_DIR}/traces/$(date +%Y-%m-%d).jsonl 2>/dev/null; "
        "echo '---STATE---'; "
        f"cat {REMOTE_DIR}/watch-state.json 2>/dev/null"
    )
    try:
        r = ssh(cmd, timeout=25)
    except subprocess.TimeoutExpired:
        return "", {}
    out = r.stdout or ""
    trace = out
    titles: dict[str, str] = {}
    if "---STATE---" in trace:
        trace, state_text = trace.split("---STATE---", 1)
        try:
            state = json.loads(state_text)
            for did, rec in (state.get("lectures") or {}).items():
                if isinstance(rec, dict) and rec.get("title"):
                    titles[str(did)] = str(rec["title"])
        except ValueError:
            pass
    if trace.startswith("---TRACE---"):
        trace = trace.split("\n", 1)[1] if "\n" in trace else ""
    return trace.strip(), titles


def parse_trace(raw: str) -> list[dict]:
    records: list[dict] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def group_trace(records: list[dict], titles: dict | None = None) -> list[dict]:
    titles = titles or {}
    groups: dict[str, dict] = {}
    for rec in records:
        did = str(rec.get("data_id") or "")
        if not did:
            continue
        g = groups.setdefault(did, {"data_id": did, "title": titles.get(did, ""), "events": []})
        if rec.get("title"):
            g["title"] = str(rec["title"])
        g["events"].append(rec)
    out = list(groups.values())
    for g in out:
        g["events"].sort(key=lambda x: float(x.get("t") or 0))
        g["last_t"] = float(g["events"][-1].get("t") or 0) if g["events"] else 0.0
    out.sort(key=lambda g: g["last_t"], reverse=True)
    return out


# --------------------------------------------------------------------------- GUI

def run_gui() -> int:
    import tkinter as tk
    from tkinter import ttk, messagebox

    if os.name == "nt":
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    ensure_local_icons()
    root = tk.Tk()
    S = max(1.0, root.winfo_fpixels("1i") / 96.0)

    def px(v: float) -> int:
        return max(1, int(round(v * S)))

    C = {
        "ink": "#0E1720",
        "panel": "#15212D",
        "panel2": "#1B2A38",
        "raised": "#243647",
        "line": "#2A3C4B",
        "paper": "#EAE4D6",
        "muted": "#93A1AE",
        "dim": "#6E7E8C",
        "brass": "#C8A24A",
        "brass_hi": "#E0BC63",
        "red": "#D0533F",
        "red_bg": "#3A2128",
        "red_line": "#6B2E38",
        "green": "#5FA37A",
    }
    F = {
        "display": ("华文中宋", 22),
        "body": ("微软雅黑", 10),
        "body_bold": ("微软雅黑", 10, "bold"),
        "small": ("微软雅黑", 9),
        "section": ("微软雅黑", 10, "bold"),
        "data": ("Cascadia Mono", 9),
    }

    class FlatButton(tk.Button):
        STYLES = {
            "primary": (C["brass"], C["ink"], C["brass_hi"], C["brass_hi"]),
            "secondary": (C["panel2"], C["paper"], C["raised"], C["line"]),
            "ghost": (C["ink"], C["muted"], C["panel"], C["ink"]),
            "danger": (C["panel2"], C["red"], C["red_bg"], C["red_line"]),
        }

        def __init__(self, master, kind: str = "secondary", **kw):
            bg, fg, hover, border = self.STYLES[kind]
            super().__init__(
                master,
                bg=bg, fg=fg, activebackground=hover, activeforeground=fg,
                relief="flat", borderwidth=0, highlightthickness=1,
                highlightbackground=border, highlightcolor=C["brass"],
                font=F["body_bold"], cursor="hand2", padx=px(12), pady=px(7),
                disabledforeground=C["dim"], **kw,
            )
            self._base_bg, self._hover_bg = bg, hover
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)

        def _on_enter(self, _event=None):
            if str(self["state"]) != "disabled":
                self.configure(bg=self._hover_bg)

        def _on_leave(self, _event=None):
            if str(self["state"]) != "disabled":
                self.configure(bg=self._base_bg)

    class Tooltip:
        def __init__(self, widget, text: str):
            self.widget = widget
            self.text = text
            self.tip = None
            self.scheduled = None
            widget.bind("<Enter>", self._schedule, add="+")
            widget.bind("<Leave>", self._hide, add="+")
            widget.bind("<ButtonPress>", self._hide, add="+")

        def _schedule(self, _event=None):
            self.scheduled = self.widget.after(500, self._show)

        def _show(self):
            if self.tip or not self.text:
                return
            x = self.widget.winfo_rootx() + px(14)
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + px(8)
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f"+{x}+{y}")
            tk.Label(
                self.tip, text=self.text, bg=C["paper"], fg=C["ink"],
                font=F["small"], padx=px(9), pady=px(5), justify="left",
                wraplength=px(340), relief="solid", bd=1,
            ).pack()

        def _hide(self, _event=None):
            if self.scheduled:
                self.widget.after_cancel(self.scheduled)
                self.scheduled = None
            if self.tip:
                self.tip.destroy()
                self.tip = None

    root.title("同济讲堂助手")
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    w = min(px(1020), sw - px(40))
    h = min(px(620), sh - px(90))
    root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")
    root.minsize(900, 560)
    root.configure(bg=C["ink"])
    try:
        if ICON_ICO.exists():
            root.iconbitmap(str(ICON_ICO))
    except tk.TclError:
        pass

    def _report_tk_error(exc, val, tb):
        append_log(APP_LOG, f"[x] Tk 回调异常: {exc.__name__}: {val}\n" + "".join(traceback.format_exception(exc, val, tb)))

    root.report_callback_exception = _report_tk_error
    threading.Thread(target=harden_local_cookie, daemon=True).start()
    threading.Thread(target=harden_remote, daemon=True).start()

    q: "queue.Queue[tuple]" = queue.Queue()

    # ---------------------------------------------------------------- 顶部
    header = tk.Frame(root, bg=C["ink"])
    header.pack(fill="x", padx=px(18), pady=(px(14), px(8)))
    if ICON_PNG.exists():
        try:
            _icon = tk.PhotoImage(file=str(ICON_PNG))
            icon_px = max(24, int(52 * S))
            sub = max(1, int(round(_icon.width() / icon_px)))
            root._icon = _icon.subsample(sub, sub)
            tk.Label(header, image=root._icon, bg=C["ink"]).pack(side="left", padx=(0, px(12)))
        except tk.TclError:
            pass
    title_box = tk.Frame(header, bg=C["ink"])
    title_box.pack(side="left")
    tk.Label(title_box, text="同济讲堂助手", bg=C["ink"], fg=C["paper"], font=F["display"]).pack(anchor="w")
    tk.Label(title_box, text="同济高等讲堂 · 报名调度台", bg=C["ink"], fg=C["muted"], font=F["small"]).pack(anchor="w")

    right_top = tk.Frame(header, bg=C["ink"])
    right_top.pack(side="right", anchor="e")
    pill = tk.Label(right_top, text="检查中", bg=C["panel2"], fg=C["muted"], font=F["body_bold"], padx=px(12), pady=px(6))
    pill.pack(side="right")
    tk.Label(right_top, text="F5 刷新", bg=C["ink"], fg=C["dim"], font=F["small"]).pack(side="right", padx=(0, px(12)))

    # ---------------------------------------------------------------- 主体
    body = tk.Frame(root, bg=C["ink"])
    body.pack(fill="both", expand=True, padx=px(18), pady=(0, px(8)))
    left = tk.Frame(body, bg=C["ink"], width=px(322))
    left.pack(side="left", fill="y", padx=(0, px(14)))
    left.pack_propagate(False)

    def section(parent, text: str):
        row = tk.Frame(parent, bg=C["ink"])
        row.pack(fill="x", pady=(px(2), px(6)))
        tk.Frame(row, bg=C["brass"], width=px(3), height=px(16)).pack(side="left", padx=(0, px(8)))
        tk.Label(row, text=text, bg=C["ink"], fg=C["paper"], font=F["section"]).pack(side="left")

    srv_var = tk.StringVar(value="—")
    enabled_var = tk.StringVar(value="—")
    need_var = tk.StringVar(value="—")
    remote_var = tk.StringVar(value="—")
    local_var = tk.StringVar(value="—")
    push_var = tk.StringVar(value="—")
    params_var = tk.StringVar(value="—")

    section(left, "运行状态")

    def ledger(label: str, var: tk.StringVar, wrap: int = 190):
        row = tk.Frame(left, bg=C["ink"])
        row.pack(fill="x", pady=px(3))
        tk.Label(row, text=label, bg=C["ink"], fg=C["muted"], font=F["small"]).pack(side="left", anchor="n")
        tk.Label(row, textvariable=var, bg=C["ink"], fg=C["paper"], font=F["small"],
                 wraplength=px(wrap), justify="right", anchor="e").pack(side="right", anchor="e")
        tk.Frame(left, bg=C["line"], height=1).pack(fill="x")

    ledger("服务器服务", srv_var)
    ledger("待更新标记", need_var)
    ledger("服务器会话", remote_var)
    ledger("本地会话", local_var, 190)
    ledger("上次自动检查", push_var, 190)

    tk.Label(left, text="SSH 主机密钥已固定 · cookie 权限已收紧", bg=C["ink"], fg=C["dim"], font=F["small"]).pack(anchor="w", pady=(px(6), px(14)))

    section(left, "操作")

    def do_auto(force: bool) -> None:
        set_footer("正在续期/推送…")
        worker(do_auto_worker, force)

    def do_force_push() -> None:
        set_footer("正在强制推送…")
        worker(do_force_push_worker)

    def do_refresh_only() -> None:
        set_footer("正在刷新 cookie…")
        worker(do_refresh_only_worker)

    def do_service(action: str) -> None:
        set_footer("正在操作服务…")
        worker(do_service_worker, action)

    def confirm_stop() -> None:
        if messagebox.askyesno("停止守护", "停止服务器上的 tj-lecture 守护？"):
            do_service("stop")

    def do_fix_task() -> None:
        set_footer("正在修复计划任务…")
        worker(do_fix_task_worker)

    def do_read_params() -> None:
        set_footer("正在读取参数…")
        worker(do_read_params_worker)

    def do_apply_params() -> None:
        set_footer("正在应用参数…")
        worker(do_apply_params_worker)

    def do_load_skip() -> None:
        set_footer("正在读取跳过名单…")
        worker(do_load_skip_worker)

    def do_save_skip() -> None:
        text = skip_text.get("1.0", "end").rstrip() + "\n"
        ok, why = validate_skip_text(text)
        if not ok:
            messagebox.showerror("跳过名单", why)
            return
        set_footer("正在保存跳过名单…")
        worker(do_save_skip_worker, text)

    btn_grid = tk.Frame(left, bg=C["ink"])
    btn_grid.pack(fill="x")
    btn_grid.grid_columnconfigure(0, weight=1, uniform="btn")
    btn_grid.grid_columnconfigure(1, weight=1, uniform="btn")
    gap = px(3)

    b_push = FlatButton(btn_grid, kind="primary", text="刷新并推送", command=lambda: do_auto(True))
    b_push.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, px(7)))
    Tooltip(b_push, "从电脑微信的 cookie 库提取新会话，并推送到服务器")

    b_force = FlatButton(btn_grid, text="强制推送", command=do_force_push)
    b_force.grid(row=1, column=0, sticky="ew", padx=(0, gap), pady=(0, px(7)))
    Tooltip(b_force, "不重新提取，直接把本地 cookie.txt 推到服务器")
    b_refresh = FlatButton(btn_grid, text="仅刷新 cookie", command=do_refresh_only)
    b_refresh.grid(row=1, column=1, sticky="ew", padx=(gap, 0), pady=(0, px(7)))
    Tooltip(b_refresh, "只从微信库提取新会话，不推送到服务器")

    b_start = FlatButton(btn_grid, text="启动守护", command=lambda: do_service("start"))
    b_start.grid(row=2, column=0, sticky="ew", padx=(0, gap), pady=(0, px(7)))
    Tooltip(b_start, "在服务器上启动 tj-lecture 守护")
    b_stop = FlatButton(btn_grid, kind="danger", text="停止守护", command=confirm_stop)
    b_stop.grid(row=2, column=1, sticky="ew", padx=(gap, 0), pady=(0, px(7)))
    Tooltip(b_stop, "在服务器上停止 tj-lecture 守护（会先确认）")

    b_fix = FlatButton(btn_grid, kind="ghost", text="修复计划任务（无窗口）", command=do_fix_task)
    b_fix.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, px(7)))
    Tooltip(b_fix, "把每小时自动检查改为 pythonw 运行，不再弹出黑色终端窗口；需要管理员权限")

    def show_help() -> None:
        messagebox.showinfo(
            "按钮说明",
            "刷新并推送：从微信库提取新 cookie 并推送到服务器\n"
            "强制推送：直接推送当前本地 cookie.txt\n"
            "仅刷新 cookie：只提取，不推送\n"
            "启动守护 / 停止守护：控制服务器上的 tj-lecture\n"
            "修复计划任务：把每小时检查改为 pythonw（无窗口）运行，需要管理员\n"
            "打开推送日志：查看 push.log\n"
            "标签页：服务器日志、过程记录 trace、跳过名单、参数",
        )

    b_log = FlatButton(btn_grid, kind="ghost", text="打开推送日志", command=lambda: open_path(PUSH_LOG))
    b_log.grid(row=4, column=0, sticky="ew", padx=(0, gap))
    Tooltip(b_log, "打开 push.log，查看最近一次自动检查/续期的结果")
    b_help = FlatButton(btn_grid, kind="ghost", text="按钮说明", command=show_help)
    b_help.grid(row=4, column=1, sticky="ew", padx=(gap, 0))
    Tooltip(b_help, "查看每个按钮和标签页的作用")

    # ---------------------------------------------------------------- 右侧标签页
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TNotebook", background=C["ink"], borderwidth=0,
                    bordercolor=C["ink"], lightcolor=C["ink"], darkcolor=C["ink"])
    style.configure("TNotebook.Tab", background=C["ink"], foreground=C["muted"],
                    padding=(px(14), px(7)), font=F["body"], borderwidth=0,
                    bordercolor=C["ink"], lightcolor=C["ink"], darkcolor=C["ink"])
    style.map(
        "TNotebook.Tab",
        background=[("selected", C["panel"])],
        foreground=[("selected", C["paper"])],
        focuscolor=[("selected", C["panel"])],
        lightcolor=[("selected", C["panel"])],
        darkcolor=[("selected", C["panel"])],
    )

    right = tk.Frame(body, bg=C["ink"])
    right.pack(side="left", fill="both", expand=True)
    nb = ttk.Notebook(right)
    nb.pack(fill="both", expand=True)

    def tab(title: str):
        frame = tk.Frame(nb, bg=C["panel"])
        nb.add(frame, text=title)
        return frame

    def make_text(parent):
        wrap = tk.Frame(parent, bg=C["panel"])
        wrap.pack(fill="both", expand=True, padx=px(8), pady=(px(8), px(4)))
        txt = tk.Text(
            wrap, bg=C["panel2"], fg=C["paper"], insertbackground=C["paper"],
            relief="flat", font=F["data"], wrap="word", padx=px(10), pady=px(8),
            bd=0, highlightthickness=1, highlightbackground=C["line"],
            highlightcolor=C["line"], spacing1=2,
        )
        sb = tk.Scrollbar(wrap, command=txt.yview, bg=C["panel2"], troughcolor=C["panel"],
                          activebackground=C["muted"], relief="flat", width=px(10))
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        for tag, color in (("bad", C["red"]), ("good", C["green"]), ("dim", C["dim"])):
            txt.tag_configure(tag, foreground=color)
        return txt

    def tab_button_bar(parent):
        bar = tk.Frame(parent, bg=C["panel"])
        bar.pack(fill="x", padx=px(8), pady=(0, px(8)))
        return bar

    log_frame = tab("服务器日志")
    log_text = make_text(log_frame)
    log_text.configure(state="disabled")
    bar = tab_button_bar(log_frame)
    b_log_refresh = FlatButton(bar, kind="ghost", text="刷新日志", command=lambda: refresh_status())
    b_log_refresh.pack(side="left")
    Tooltip(b_log_refresh, "重新拉取服务器最近的 watch.log")

    trace_frame = tab("过程记录")
    trace_state = {"raw": "", "titles": {}, "mode": "cards"}

    trace_toolbar = tk.Frame(trace_frame, bg=C["panel"])
    trace_toolbar.pack(fill="x", padx=px(8), pady=(px(8), 0))
    trace_summary = tk.Label(trace_toolbar, text="每场讲座一张卡片", bg=C["panel"], fg=C["dim"], font=F["small"])
    trace_summary.pack(side="left")

    trace_bar = tk.Frame(trace_frame, bg=C["panel"])
    trace_bar.pack(side="bottom", fill="x", padx=px(8), pady=(0, px(8)))
    b_trace_refresh = FlatButton(trace_bar, kind="ghost", text="刷新记录", command=lambda: refresh_status())
    b_trace_refresh.pack(side="left", padx=(0, 6))
    Tooltip(b_trace_refresh, "重新拉取今天的 traces/YYYY-MM-DD.jsonl")
    b_trace_toggle = FlatButton(trace_bar, kind="ghost", text="查看原始 JSON", command=lambda: toggle_trace_view())
    b_trace_toggle.pack(side="left")
    Tooltip(b_trace_toggle, "在讲座卡片和原始 trace JSON 之间切换")
    tk.Label(trace_bar, text="点「查看原始 JSON」可看完整记录", bg=C["panel"], fg=C["dim"], font=F["small"]).pack(side="left", padx=(10, 0))

    trace_stack = tk.Frame(trace_frame, bg=C["panel"])
    trace_stack.pack(fill="both", expand=True)

    card_wrap = tk.Frame(trace_stack, bg=C["panel"])
    card_wrap.pack(fill="both", expand=True, padx=px(8), pady=(px(6), px(4)))
    card_canvas = tk.Canvas(card_wrap, bg=C["panel"], highlightthickness=0, bd=0)
    card_sb = tk.Scrollbar(card_wrap, command=card_canvas.yview, bg=C["panel2"], troughcolor=C["panel"],
                           activebackground=C["muted"], relief="flat", width=px(10))
    card_canvas.configure(yscrollcommand=card_sb.set)
    card_sb.pack(side="right", fill="y")
    card_canvas.pack(side="left", fill="both", expand=True)
    card_inner = tk.Frame(card_canvas, bg=C["panel"])
    card_window = card_canvas.create_window((0, 0), window=card_inner, anchor="nw")
    card_inner.bind("<Configure>", lambda _e: card_canvas.configure(scrollregion=card_canvas.bbox("all")))
    card_canvas.bind("<Configure>", lambda e: card_canvas.itemconfigure(card_window, width=e.width))

    raw_wrap = tk.Frame(trace_stack, bg=C["panel"])
    trace_raw_text = tk.Text(
        raw_wrap, bg=C["panel2"], fg=C["paper"], insertbackground=C["paper"],
        relief="flat", font=F["data"], wrap="word", padx=px(10), pady=px(8),
        bd=0, highlightthickness=1, highlightbackground=C["line"],
        highlightcolor=C["line"], spacing1=2,
    )
    raw_sb = tk.Scrollbar(raw_wrap, command=trace_raw_text.yview, bg=C["panel2"], troughcolor=C["panel"],
                          activebackground=C["muted"], relief="flat", width=px(10))
    trace_raw_text.configure(yscrollcommand=raw_sb.set)
    raw_sb.pack(side="right", fill="y")
    trace_raw_text.pack(side="left", fill="both", expand=True)
    trace_raw_text.configure(state="disabled")
    for tag, color in (("bad", C["red"]), ("good", C["green"]), ("dim", C["dim"])):
        trace_raw_text.tag_configure(tag, foreground=color)

    def _on_card_wheel(event):
        card_canvas.yview_scroll(int(-event.delta / 120), "units")

    def bind_card_wheel(widget):
        for child in widget.winfo_children():
            child.bind("<MouseWheel>", _on_card_wheel, add="+")
            bind_card_wheel(child)

    def _fmt_ms(value):
        try:
            return f"{float(value):.0f}ms"
        except (TypeError, ValueError):
            return "?"

    RESULT_LABELS = {
        "registered": "报名成功",
        "out_of_scope": "不在范围",
        "full": "已满",
        "business": "业务拒绝",
        "ended": "已结束",
        "timeout": "超时",
        "error": "失败",
        "unknown": "待确认",
        "pending": "已提交待确认",
        "dry_run": "dry-run",
    }

    def trace_status_style(group):
        events = group["events"]
        result = next((e for e in reversed(events) if e.get("event") == "result"), None)
        if result:
            val = str(result.get("result") or "")
            label = RESULT_LABELS.get(val, val or "结果")
            if val == "registered":
                return label, C["green"], C["ink"]
            if val in ("full", "business", "error"):
                return label, C["red"], C["paper"]
            if val in ("timeout", "unknown", "pending"):
                return label, C["brass"], C["ink"]
            return label, C["panel2"], C["muted"]
        if any(e.get("event") == "arm_enter" for e in events):
            return "卡点中", C["brass"], C["ink"]
        if any(e.get("event") in ("prefetch", "warmup") for e in events):
            return "起跑准备", C["brass"], C["ink"]
        if any(e.get("event") == "attempt" for e in events):
            return "尝试中", C["panel2"], C["muted"]
        if any(e.get("event") == "armed" for e in events):
            return "已登记卡点", C["panel2"], C["muted"]
        return "—", C["panel2"], C["muted"]

    def fmt_event_line(e):
        ev = e.get("event")
        ts = str(e.get("ts") or "")
        if ev == "attempt":
            n = e.get("n")
            if e.get("phase") == "set_credentials":
                return f"{ts} #{n} 签凭证失败 {_fmt_ms(e.get('ms'))} {str(e.get('err') or '')[:60]}"
            cached = "cached " if e.get("cached") else ""
            msg = str(e.get("msg") or e.get("err") or "")[:60]
            return f"{ts} #{n} 提交 {cached}{_fmt_ms(e.get('submit_ms'))} {e.get('state') or ''} {msg}".strip()
        if ev == "result":
            label = RESULT_LABELS.get(str(e.get("result")), str(e.get("result")))
            return f"{ts} 结果 {label} ({_fmt_ms(e.get('elapsed_ms'))}) {str(e.get('detail') or '')[:60]}".strip()
        if ev == "prefetch":
            return f"{ts} 预取凭证 {'✓' if e.get('ok') else '✗'} {_fmt_ms(e.get('ms'))}"
        if ev == "warmup":
            return f"{ts} 预热连接 {'✓' if e.get('ok') else '✗'} {_fmt_ms(e.get('ms'))}"
        if ev == "arm_enter":
            return f"{ts} 进入卡点 (+{e.get('wait_s', '?')}s)"
        if ev == "armed":
            return f"{ts} 登记卡点 开放 {e.get('open_at', '?')}"
        if ev == "start":
            return f"{ts} 开始尝试 {e.get('interval')}s/轮"
        if ev == "business_cooldown":
            return f"{ts} 业务拒绝，进入冷却"
        return ""

    def make_trace_card(group):
        events = group["events"]
        label, badge_bg, badge_fg = trace_status_style(group)
        card = tk.Frame(card_inner, bg=C["panel2"], highlightbackground=C["line"], highlightthickness=1)
        card.pack(fill="x", pady=px(5), padx=px(2))
        body = tk.Frame(card, bg=C["panel2"])
        body.pack(fill="x", padx=px(12), pady=px(10))
        top = tk.Frame(body, bg=C["panel2"])
        top.pack(fill="x")
        title = group.get("title") or (group["data_id"][:12] + "…")
        tk.Label(top, text=title, bg=C["panel2"], fg=C["paper"], font=("微软雅黑", 11, "bold"),
                 anchor="w", justify="left", wraplength=px(520)).pack(side="left", fill="x", expand=True)
        tk.Label(top, text=label, bg=badge_bg, fg=badge_fg, font=F["small"],
                 padx=px(8), pady=px(3)).pack(side="right", padx=(px(8), 0))

        open_at = next((str(e.get("open_at")) for e in reversed(events) if e.get("open_at")), "")
        meta = group["data_id"][:12] + "…"
        if open_at:
            meta += f"  ·  开放 {open_at}"
        tk.Label(body, text=meta, bg=C["panel2"], fg=C["muted"], font=F["data"]).pack(anchor="w", pady=(px(5), 0))

        submits = [e for e in events if e.get("event") == "attempt" and e.get("phase") == "submit"]
        setfails = [e for e in events if e.get("event") == "attempt" and e.get("phase") == "set_credentials"]
        cached_n = sum(1 for e in submits if e.get("cached"))
        ms_vals = [e.get("submit_ms") for e in submits if isinstance(e.get("submit_ms"), (int, float))]
        avg_submit = int(sum(ms_vals) / len(ms_vals)) if ms_vals else None
        result = next((e for e in reversed(events) if e.get("event") == "result"), None)
        bits = []
        if submits:
            bits.append(f"提交 {len(submits)} 次")
        if setfails:
            bits.append(f"签凭证失败 {len(setfails)} 次")
        if cached_n:
            bits.append(f"复用凭证 {cached_n} 次")
        if avg_submit is not None:
            bits.append(f"平均提交 {avg_submit}ms")
        if result and isinstance(result.get("elapsed_ms"), (int, float)):
            bits.append(f"总耗时 {result['elapsed_ms'] / 1000:.1f}s")
        if bits:
            tk.Label(body, text=" · ".join(bits), bg=C["panel2"], fg=C["brass"], font=F["small"]).pack(anchor="w", pady=(px(4), 0))

        preps = [e for e in events if e.get("event") in ("prefetch", "warmup")]
        if preps:
            parts = []
            for e in preps[-2:]:
                name = "预取" if e.get("event") == "prefetch" else "预热"
                parts.append(f"{name} {'✓' if e.get('ok') else '✗'} {_fmt_ms(e.get('ms'))}")
            tk.Label(body, text="准备：" + " · ".join(parts), bg=C["panel2"], fg=C["muted"], font=F["data"]).pack(anchor="w", pady=(px(3), 0))

        recent_submits = submits[-3:]
        if not recent_submits:
            recent_submits = [e for e in events if e.get("event") == "attempt"][-3:]
        lines = []
        for e in recent_submits:
            line = fmt_event_line(e)
            if line:
                lines.append(line)
        if result:
            lines.append(fmt_event_line(result))
        elif not lines:
            for e in events[-2:]:
                line = fmt_event_line(e)
                if line:
                    lines.append(line)
        for line in lines[-5:]:
            tk.Label(body, text=mask_secret(line), bg=C["panel2"], fg=C["muted"], font=F["data"],
                     anchor="w", justify="left", wraplength=px(560)).pack(anchor="w", pady=px(1))

    def build_trace_cards(raw, titles=None):
        trace_state["raw"] = raw or ""
        trace_state["titles"] = titles or {}
        records = parse_trace(trace_state["raw"])
        groups = group_trace(records, trace_state["titles"])
        try:
            pos = card_canvas.yview()[0]
        except Exception:
            pos = 0.0
        for child in card_inner.winfo_children():
            child.destroy()
        if not groups:
            tk.Label(card_inner, text="今天还没有过程记录。等服务器进入卡点或抢课，或点「刷新记录」。",
                     bg=C["panel"], fg=C["dim"], font=F["small"], justify="left").pack(padx=px(18), pady=px(40))
            trace_summary.configure(text="今天还没有过程记录")
        else:
            for g in groups[:30]:
                make_trace_card(g)
            if len(groups) > 30:
                tk.Label(card_inner, text=f"只显示最近 30 场，另有 {len(groups) - 30} 场更早记录",
                         bg=C["panel"], fg=C["dim"], font=F["small"]).pack(pady=px(8))
            trace_summary.configure(text=f"今日记录 {len(groups)} 场 · 最近更新 {stamp()}")
        bind_card_wheel(card_inner)
        card_inner.update_idletasks()
        card_canvas.configure(scrollregion=card_canvas.bbox("all"))
        card_canvas.yview_moveto(pos)

    def toggle_trace_view():
        if trace_state["mode"] == "cards":
            card_wrap.pack_forget()
            raw_wrap.pack(fill="both", expand=True, padx=px(8), pady=(px(6), px(4)))
            trace_state["mode"] = "raw"
            b_trace_toggle.configure(text="返回卡片")
        else:
            raw_wrap.pack_forget()
            card_wrap.pack(fill="both", expand=True, padx=px(8), pady=(px(6), px(4)))
            trace_state["mode"] = "cards"
            b_trace_toggle.configure(text="查看原始 JSON")

    skip_frame = tab("跳过名单")
    skip_text = make_text(skip_frame)
    skip_text.configure(highlightcolor=C["brass"])
    bar = tab_button_bar(skip_frame)
    b_load_skip = FlatButton(bar, kind="ghost", text="读取服务器名单", command=do_load_skip)
    b_load_skip.pack(side="left", padx=(0, 6))
    Tooltip(b_load_skip, "从服务器拉取 skip.txt 到编辑框")
    b_save_skip = FlatButton(bar, kind="ghost", text="保存并推送", command=do_save_skip)
    b_save_skip.pack(side="left", padx=(0, 6))
    Tooltip(b_save_skip, "校验后保存到本机并推送到服务器")
    tk.Label(bar, text="每行一个 DataId；# 开头为注释", bg=C["panel"], fg=C["dim"], font=F["small"]).pack(side="left")

    param_frame = tab("参数")

    def entry(parent, var: tk.StringVar, width: int = 12):
        return tk.Entry(
            parent, textvariable=var, width=width, bg=C["panel2"], fg=C["paper"],
            insertbackground=C["paper"], relief="flat", highlightthickness=1,
            highlightbackground=C["line"], highlightcolor=C["brass"],
            font=F["data"],
        )

    level_var = tk.StringVar(value="0")
    tk.Label(param_frame, text="级别", bg=C["panel"], fg=C["muted"], font=F["small"]).grid(row=0, column=0, sticky="e", padx=(10, 6), pady=(10, 6))
    lv = tk.Frame(param_frame, bg=C["panel"])
    lv.grid(row=0, column=1, sticky="w", pady=(10, 6))
    for val, label in (("0", "全部（校级+院级）"), ("1", "校级"), ("2", "院级")):
        tk.Radiobutton(lv, text=label, value=val, variable=level_var, bg=C["panel"], fg=C["paper"],
                       activebackground=C["panel"], activeforeground=C["paper"], selectcolor=C["panel2"],
                       highlightthickness=0, font=F["small"]).pack(side="left", padx=(0, 12))

    poll_var = tk.StringVar(value="1")
    lead_var = tk.StringVar(value="1.0")
    interval_var = tk.StringVar(value="0.05")
    no_pickup_var = tk.BooleanVar(value=False)
    for i, (label, var) in enumerate((("poll（秒）", poll_var), ("lead（提前秒数）", lead_var), ("interval（重试间隔）", interval_var)), start=1):
        tk.Label(param_frame, text=label, bg=C["panel"], fg=C["muted"], font=F["small"]).grid(row=i, column=0, sticky="e", padx=(10, 6), pady=5)
        entry(param_frame, var).grid(row=i, column=1, sticky="w", pady=5)
    tk.Checkbutton(
        param_frame, text="只抢固定开放（不捡漏）", variable=no_pickup_var,
        bg=C["panel"], fg=C["paper"], activebackground=C["panel"],
        activeforeground=C["paper"], selectcolor=C["panel2"],
        highlightthickness=0, font=F["small"],
    ).grid(row=4, column=0, columnspan=2, sticky="w", padx=(10, 6), pady=(8, 6))

    pb = tk.Frame(param_frame, bg=C["panel"])
    pb.grid(row=0, column=2, rowspan=4, sticky="nw", padx=(14, 10), pady=(10, 6))
    b_read_params = FlatButton(pb, kind="ghost", text="读取服务器参数", command=do_read_params)
    b_read_params.pack(fill="x", pady=(0, 6))
    Tooltip(b_read_params, "从服务器 systemd 单元读取当前 level/poll/lead/interval")
    b_apply_params = FlatButton(pb, kind="ghost", text="应用并重启守护", command=do_apply_params)
    b_apply_params.pack(fill="x")
    Tooltip(b_apply_params, "把上面的参数写回 systemd 的 ExecStart，并重启 tj-lecture")
    tk.Label(param_frame, text="参数只影响服务器守护；勾选「只抢固定开放」后不再处理有余位/捡漏。",
             bg=C["panel"], fg=C["dim"], font=F["small"]).grid(row=5, column=0, columnspan=3, sticky="w", padx=10, pady=8)

    # ---------------------------------------------------------------- 操作记录
    activity_box = tk.Frame(root, bg=C["ink"])
    activity_box.pack(fill="x", padx=px(18), pady=(0, px(6)))
    sec = tk.Frame(activity_box, bg=C["ink"])
    sec.pack(fill="x")
    tk.Frame(sec, bg=C["brass"], width=3, height=16).pack(side="left", padx=(0, 8))
    tk.Label(sec, text="操作记录", bg=C["ink"], fg=C["paper"], font=F["section"]).pack(side="left")
    tk.Label(sec, text="本应用的动作会记录在这里，并写入 app.log", bg=C["ink"], fg=C["dim"], font=F["small"]).pack(side="left", padx=(12, 0))
    activity_text = tk.Text(
        activity_box, height=3, bg=C["panel"], fg=C["paper"], relief="flat",
        font=F["data"], wrap="word", padx=px(10), pady=px(6), bd=0,
        highlightthickness=1, highlightbackground=C["line"], highlightcolor=C["line"],
    )
    activity_text.pack(fill="x", pady=(5, 0))
    for tag, color in (("bad", C["red"]), ("good", C["green"]), ("dim", C["dim"])):
        activity_text.tag_configure(tag, foreground=color)
    activity_text.configure(state="disabled")

    footer = tk.Label(root, text="就绪", anchor="w", bg=C["ink"], fg=C["muted"],
                      font=F["small"], padx=px(18), pady=px(4))
    footer.pack(fill="x", side="bottom")

    def set_footer(text: str) -> None:
        footer.configure(text=text)
        root.update_idletasks()

    def append_activity(text: str) -> None:
        text = mask_secret(text)
        append_log(APP_LOG, text)
        tag = ""
        if any(k in text for k in ("[x]", "失败", "异常", "超时")):
            tag = "bad"
        elif any(k in text for k in ("[ok]", "已推送", "成功", "已改为")):
            tag = "good"
        activity_text.configure(state="normal")
        activity_text.insert("end", f"[{datetime.now():%H:%M:%S}] {text}\n", (tag,))
        activity_text.see("end")
        activity_text.configure(state="disabled")
        set_footer(text.splitlines()[0][:120] if text else "就绪")

    def fill_text(widget, text: str, replace: bool = True) -> None:
        text = mask_secret(text)
        widget.configure(state="normal")
        if replace:
            widget.delete("1.0", "end")
        for line in (text or "").splitlines():
            tag = ""
            if any(k in line for k in ("ERROR", "WARNING", "失败", "已满", "业务拒绝", "异常")):
                tag = "bad"
            elif any(k in line for k in ("报名成功", "cookie 已恢复", "已推送")):
                tag = "good"
            elif "心跳" in line:
                tag = "dim"
            widget.insert("end", line + "\n", (tag,))
        widget.see("end")
        widget.configure(state="disabled")

    def open_path(path: Path) -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            append_activity(f"打开失败：{exc}")

    def worker(fn, *args) -> None:
        def target():
            try:
                result = fn(*args)
                q.put(("ok", fn.__name__, result))
            except Exception as exc:  # noqa: BLE001
                q.put(("err", fn.__name__, f"{type(exc).__name__}: {exc}"))
        threading.Thread(target=target, daemon=True).start()

    def refresh_status() -> None:
        set_footer("正在刷新状态…")
        worker(fetch_status_worker)

    def fetch_status_worker():
        return status_snapshot(), remote_trace_data()

    def handle_result(kind, name, result) -> None:
        if kind == "err":
            append_activity(f"[x] {name}: {result}")
            return
        if name == "fetch_status_worker":
            snap, trace_info = result
            if "error" in snap:
                srv_var.set("SSH 不可达")
                pill.configure(text="离线", bg=C["red"], fg=C["paper"])
                append_activity(f"[x] {snap['error']}")
                return
            state = snap.get("STATE", "")
            srv_var.set({"active": "运行中", "inactive": "已停止"}.get(state, state or "—"))
            enabled_var.set({"enabled": "开", "disabled": "关"}.get(snap.get("ENABLED", ""), snap.get("ENABLED", "—")))
            need = snap.get("NEED") == "yes"
            need_var.set("需要新 cookie" if need else "无")
            remote_var.set(snap.get("RCOOKIE", "—"))
            local_var.set(snap.get("LOCAL_COOKIE", "—"))
            push_var.set((snap.get("PUSH_TAIL", "—") or "—")[:80])
            params_var.set((snap.get("EXEC", "—") or "").replace("ExecStart=", "")[:110])
            if need:
                pill.configure(text="需要新 cookie", bg=C["red"], fg=C["paper"])
            elif state == "active":
                pill.configure(text="运行中", bg=C["green"], fg=C["ink"])
            elif state == "inactive":
                pill.configure(text="已停止", bg=C["red"], fg=C["paper"])
            else:
                pill.configure(text="未知", bg=C["panel2"], fg=C["muted"])
            fill_text(log_text, snap.get("LOG", ""))
            trace_raw, trace_titles = trace_info
            build_trace_cards(trace_raw, trace_titles)
            fill_text(trace_raw_text, trace_raw)
            set_footer(f"状态已刷新 {stamp()}")
        elif name == "do_auto_worker":
            append_activity(result)
            refresh_status()
        elif name == "do_force_push_worker":
            append_activity(result)
        elif name == "do_refresh_only_worker":
            append_activity(result)
        elif name == "do_service_worker":
            append_activity(result)
            refresh_status()
        elif name == "do_fix_task_worker":
            append_activity(result)
        elif name == "do_apply_params_worker":
            append_activity(result)
            refresh_status()
        elif name == "do_load_skip_worker":
            skip_text.delete("1.0", "end")
            skip_text.insert("end", result)
            append_activity("已读取服务器跳过名单")
        elif name == "do_save_skip_worker":
            append_activity(result)
        elif name == "do_read_params_worker":
            fill_params(result)
            append_activity("已读取服务器参数")
        else:
            append_activity(str(result))

    def do_auto_worker(force: bool) -> str:
        rc = auto_check(force=force)
        tail = _tail(PUSH_LOG, 4)
        return ("推送完成" if rc == 0 else "推送未完成") + "\n" + tail

    def do_force_push_worker() -> str:
        rc = force_push_existing()
        return ("强制推送完成" if rc == 0 else "强制推送未完成") + "\n" + _tail(PUSH_LOG, 3)

    def do_refresh_only_worker() -> str:
        try:
            r = refresh_cookie()
        except subprocess.TimeoutExpired:
            return "刷新超时"
        text = mask_secret(((r.stdout or "") + (r.stderr or "")).strip())
        return f"刷新退出码 {r.returncode}\n" + "\n".join(text.splitlines()[-8:])

    def do_service_worker(action: str) -> str:
        r = ssh(f"systemctl {action} tj-lecture", timeout=30)
        return f"systemctl {action} → 退出码 {r.returncode} {(r.stderr or '').strip()[:80]}"

    def do_fix_task_worker() -> str:
        if scheduled_task_is_silent():
            return "计划任务已经是 pythonw --auto（无窗口），无需修复"
        r = fix_scheduled_task()
        if r.returncode == 0:
            return "计划任务已改为 pythonw --auto（无窗口）"
        return ("计划任务修复失败：需要管理员权限。请右键应用→以管理员身份运行后再点一次。"
                + ((r.stderr or "") + (r.stdout or "")).strip()[:120])

    def do_apply_params_worker() -> str:
        try:
            r = apply_params(level_var.get(), poll_var.get(), lead_var.get(), interval_var.get(),
                             no_pickup=no_pickup_var.get())
            return f"参数已应用（退出码 {r.returncode}）{(r.stderr or '').strip()[:100]}"
        except Exception as exc:  # noqa: BLE001
            return f"参数无效：{exc}"

    def fill_params(result) -> None:
        if isinstance(result, dict):
            for key, var in (("level", level_var), ("poll", poll_var), ("lead", lead_var), ("interval", interval_var)):
                if key in result:
                    var.set(result[key])
            if "no_pickup" in result:
                no_pickup_var.set(bool(result["no_pickup"]))

    def do_read_params_worker() -> dict:
        r = ssh("grep '^ExecStart=' /etc/systemd/system/tj-lecture.service", timeout=20)
        line = (r.stdout or "").strip()
        out = {}
        for key in ("level", "poll", "lead", "interval"):
            m = re.search(rf"--{key}\s+(\S+)", line)
            if m:
                out[key] = m.group(1)
        out["no_pickup"] = "--no-pickup" in line
        return out

    def do_load_skip_worker() -> str:
        return load_skip_from_server()

    def do_save_skip_worker(text: str) -> str:
        r = save_skip_to_server(text)
        return f"跳过名单已保存（退出码 {r.returncode}）"

    def periodic_refresh() -> None:
        worker(fetch_status_worker)
        root.after(60000, periodic_refresh)

    nb.select(trace_frame)
    root.after(500, lambda: nb.select(trace_frame))
    root.bind("<F5>", lambda _e: refresh_status())
    root.after(200, lambda: None)
    root.after(100, refresh_status)
    root.after(1000, do_read_params)
    root.after(60000, periodic_refresh)

    def drain() -> None:
        try:
            while True:
                kind, name, result = q.get_nowait()
                handle_result(kind, name, result)
        except queue.Empty:
            pass
        root.after(150, drain)

    root.after(150, drain)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--auto" in argv:
        force = "--force" in argv
        try:
            return auto_check(force=force)
        except Exception as exc:  # noqa: BLE001
            append_log(PUSH_LOG, f"[x] 自动检查异常：{type(exc).__name__}: {exc}")
            return 1
    if "--status" in argv:
        snap = status_snapshot()
        for k, v in snap.items():
            if k in ("LOG", "PUSH_TAIL", "LOCAL_COOKIE"):
                continue
            print(f"{k}: {mask_secret(str(v))}")
        print("---- LOCAL ----")
        print(mask_secret(snap.get("LOCAL_COOKIE", "")))
        print("---- LOG ----")
        print(mask_secret(snap.get("LOG", "")))
        return 0
    try:
        return run_gui()
    except Exception:
        import traceback
        append_log(APP_LOG, "[x] GUI 异常:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    raise SystemExit(main())
