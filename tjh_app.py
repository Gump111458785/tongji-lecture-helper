#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同济讲堂助手 —— 把 cookie 续期/推送、守护控制、日志与参数放进一个界面。

直接双击（用 pythonw 启动，不会出现控制台窗口）：
    pythonw.exe tjh_app.py

后台每小时自动检查（计划任务用 pythonw 运行，同样无窗口）：
    pythonw.exe tjh_app.py --auto
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COOKIE = ROOT / "cookie.txt"
PUSH_LOG = ROOT / "push.log"
SKIP = ROOT / "skip.txt"
APP_LOG = ROOT / "app.log"

SSH_HOST = "root@10.30.41.183"
SSH_PORT = "22085"
REMOTE_DIR = "/ics2/tj-lecture"
FLAG = f"{REMOTE_DIR}/NEED_COOKIE"
SSH_OPTS = [
    "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
]
SSH = shutil.which("ssh") or "ssh"
SCP = shutil.which("scp") or "scp"
POWERSHELL = shutil.which("powershell") or "powershell"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
TASK_NAME = "TJLectureCookiePush"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def append_log(path: Path, msg: str) -> None:
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{stamp()} {msg}\n")
    except OSError:
        pass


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
    args = [
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
        "-P", SSH_PORT, str(local), f"{SSH_HOST}:{remote_path}",
    ]
    return run([SCP] + args, timeout=timeout)


def refresh_cookie(timeout: float = 300) -> subprocess.CompletedProcess:
    return run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "refresh-cookie.ps1")],
        timeout=timeout,
    )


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
            append_log(PUSH_LOG, f"    {line[:200]}")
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
    append_log(PUSH_LOG, "[ok] 已推送，服务器守护会在 5 分钟内自动加载")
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


def apply_params(level: str, poll: str, lead: str, interval: str) -> subprocess.CompletedProcess:
    int(level), float(poll), float(lead), float(interval)  # 先校验
    cmd = (
        "sed -i 's#^ExecStart=.*#ExecStart=/usr/bin/python3 /ics2/tj-lecture/watch.py "
        f"--level {int(level)} --poll {float(poll)} --lead {float(lead)} --interval {float(interval)}"
        "#' /etc/systemd/system/tj-lecture.service && systemctl daemon-reload && systemctl restart tj-lecture"
    )
    return ssh(cmd, timeout=30)


def load_skip_from_server() -> str:
    r = ssh(f"cat {REMOTE_DIR}/skip.txt 2>/dev/null", timeout=20)
    return r.stdout or ""


def save_skip_to_server(text: str) -> subprocess.CompletedProcess:
    SKIP.write_text(text, encoding="utf-8")
    return scp(SKIP, f"{REMOTE_DIR}/skip.txt")


def local_cookie_info() -> str:
    if not COOKIE.exists():
        return "（本地还没有 cookie.txt）"
    try:
        head = COOKIE.read_text(encoding="utf-8", errors="replace").strip()
        mtime = datetime.fromtimestamp(COOKIE.stat().st_mtime)
        expire = datetime.fromtimestamp(COOKIE.stat().st_mtime + 86400)
        return f"{head[:44]}… 提取于 {mtime:%m-%d %H:%M}，约 {expire:%m-%d %H:%M} 到期"
    except OSError as exc:
        return f"读取失败：{exc}"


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
    data["LOG"] = "\n".join(log_lines)
    data["LOCAL_COOKIE"] = local_cookie_info()
    data["PUSH_TAIL"] = _tail(PUSH_LOG, 1)
    return data


def _tail(path: Path, n: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except OSError:
        return ""


def remote_trace_tail() -> str:
    cmd = (
        f"tail -n 25 {REMOTE_DIR}/traces/$(date +%Y-%m-%d).jsonl 2>/dev/null "
        "|| echo '今天还没有 trace 记录'"
    )
    try:
        r = ssh(cmd, timeout=20)
    except subprocess.TimeoutExpired:
        return "（SSH 超时）"
    return r.stdout or r.stderr or "（无输出）"


# --------------------------------------------------------------------------- GUI

def run_gui() -> int:
    import tkinter as tk
    from tkinter import ttk, scrolledtext

    root = tk.Tk()
    root.title("同济讲堂助手")
    root.geometry("1000x720")
    root.minsize(860, 600)
    root.option_add("*Font", ("Microsoft YaHei UI", 10))

    q: "queue.Queue[tuple]" = queue.Queue()
    busy = {"n": 0}

    status_vars = {
        "server": tk.StringVar(value="—"),
        "enabled": tk.StringVar(value="—"),
        "need": tk.StringVar(value="—"),
        "remote_cookie": tk.StringVar(value="—"),
        "local_cookie": tk.StringVar(value="—"),
        "push": tk.StringVar(value="—"),
        "params": tk.StringVar(value="—"),
    }

    # ---- 顶部状态
    top = ttk.LabelFrame(root, text="状态", padding=10)
    top.pack(fill="x", padx=10, pady=(10, 4))
    fields = [
        ("服务器服务", "server"), ("开机自启", "enabled"), ("待更新标记", "need"),
        ("服务器 cookie", "remote_cookie"), ("本地会话", "local_cookie"),
        ("上次自动检查", "push"), ("当前参数", "params"),
    ]
    for i, (label, key) in enumerate(fields):
        ttk.Label(top, text=label + "：").grid(row=i // 2, column=(i % 2) * 2, sticky="e", padx=(0, 4), pady=2)
        ttk.Label(top, textvariable=status_vars[key], wraplength=380).grid(
            row=i // 2, column=(i % 2) * 2 + 1, sticky="w", padx=(0, 20), pady=2)

    # ---- 操作按钮
    bar = ttk.Frame(root, padding=(10, 0))
    bar.pack(fill="x")
    buttons = [
        ("刷新状态", lambda: refresh_status()),
        ("刷新并推送", lambda: do_auto(True)),
        ("强制推送", lambda: do_auto(True)),
        ("仅刷新 cookie", lambda: do_refresh_only()),
        ("启动守护", lambda: do_service("start")),
        ("停止守护", lambda: do_service("stop")),
        ("修复计划任务(无窗口)", lambda: do_fix_task()),
    ]
    for text, cb in buttons:
        ttk.Button(bar, text=text, command=cb).pack(side="left", padx=3, pady=4)
    ttk.Button(bar, text="打开推送日志", command=lambda: open_path(PUSH_LOG)).pack(side="right", padx=3)

    # ---- Notebook
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=10, pady=(4, 4))

    def make_text_tab(title: str) -> scrolledtext.ScrolledText:
        frame = ttk.Frame(nb)
        nb.add(frame, text=title)
        text = scrolledtext.ScrolledText(frame, wrap="word", font=("Consolas", 9), state="disabled")
        text.pack(fill="both", expand=True, padx=4, pady=4)
        return text

    log_text = make_text_tab("服务器日志")
    trace_text = make_text_tab("过程记录")
    skip_text = make_text_tab("跳过名单")
    skip_text.configure(state="normal")

    # 参数页
    param_frame = ttk.Frame(nb)
    nb.add(param_frame, text="参数")
    ttk.Label(param_frame, text="级别").grid(row=0, column=0, sticky="e", padx=6, pady=6)
    level_var = tk.StringVar(value="0")
    ttk.Combobox(param_frame, textvariable=level_var, values=["0 全部", "1 校级", "2 院级"],
                 state="readonly", width=10).grid(row=0, column=1, sticky="w")
    ttk.Label(param_frame, text="poll").grid(row=1, column=0, sticky="e", padx=6)
    poll_var = tk.StringVar(value="1")
    ttk.Entry(param_frame, textvariable=poll_var, width=12).grid(row=1, column=1, sticky="w")
    ttk.Label(param_frame, text="lead（提前秒数）").grid(row=2, column=0, sticky="e", padx=6, pady=6)
    lead_var = tk.StringVar(value="1.0")
    ttk.Entry(param_frame, textvariable=lead_var, width=12).grid(row=2, column=1, sticky="w")
    ttk.Label(param_frame, text="interval（重试间隔）").grid(row=3, column=0, sticky="e", padx=6)
    interval_var = tk.StringVar(value="0.1")
    ttk.Entry(param_frame, textvariable=interval_var, width=12).grid(row=3, column=1, sticky="w")
    ttk.Button(param_frame, text="读取服务器参数", command=lambda: do_read_params()).grid(row=0, column=2, padx=8)
    ttk.Button(param_frame, text="应用并重启守护", command=lambda: do_apply_params()).grid(row=1, column=2, padx=8)
    ttk.Label(param_frame, text="注：级别 0=校级+院级；应用会更新 systemd 的 ExecStart 并重启服务。",
              foreground="#555").grid(row=4, column=0, columnspan=3, sticky="w", padx=6, pady=8)

    # 跳过名单按钮
    skip_bar = ttk.Frame(nb)
    nb.add(skip_bar, text="跳过名单操作")
    ttk.Button(skip_bar, text="读取服务器名单", command=lambda: do_load_skip()).pack(side="left", padx=6, pady=8)
    ttk.Button(skip_bar, text="保存并推送", command=lambda: do_save_skip()).pack(side="left", padx=6, pady=8)
    ttk.Label(skip_bar, text="每行一个 DataId；# 开头为注释").pack(side="left", padx=6)

    # ---- 底部状态栏
    footer = ttk.Label(root, text="就绪", anchor="w", relief="sunken", padding=4)
    footer.pack(fill="x", side="bottom")

    def set_footer(text: str) -> None:
        footer.configure(text=text)
        root.update_idletasks()

    def append_text(widget, text: str, replace: bool = False) -> None:
        widget.configure(state="normal")
        if replace:
            widget.delete("1.0", "end")
        widget.insert("end", text.rstrip() + "\n")
        widget.see("end")
        widget.configure(state="disabled")

    def append_activity(text: str) -> None:
        set_footer(text)
        append_log(APP_LOG, text)
        append_text(log_text, f"[{stamp()}] {text}")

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

    def drain() -> None:
        try:
            while True:
                kind, name, result = q.get_nowait()
                handle_result(kind, name, result)
        except queue.Empty:
            pass
        root.after(200, drain)

    def refresh_status() -> None:
        set_footer("正在刷新状态…")
        worker(fetch_status_worker)

    def fetch_status_worker():
        return status_snapshot(), remote_trace_tail()

    def handle_result(kind, name, result) -> None:
        if kind == "err":
            append_activity(f"[x] {name}: {result}")
            return
        if name == "fetch_status_worker":
            snap, trace = result
            if "error" in snap:
                status_vars["server"].set("SSH 不可达")
                append_activity(f"[x] {snap['error']}")
                return
            status_vars["server"].set(snap.get("STATE", "—"))
            status_vars["enabled"].set(snap.get("ENABLED", "—"))
            status_vars["need"].set("⚠ 需要新 cookie" if snap.get("NEED") == "yes" else "无")
            status_vars["remote_cookie"].set(snap.get("RCOOKIE", "—")[:60])
            status_vars["local_cookie"].set(snap.get("LOCAL_COOKIE", "—"))
            status_vars["push"].set(snap.get("PUSH_TAIL", "—"))
            status_vars["params"].set((snap.get("EXEC", "—") or "").replace("ExecStart=", "")[:110])
            append_text(log_text, snap.get("LOG", ""), replace=True)
            append_text(trace_text, trace, replace=True)
            set_footer(f"已刷新（{stamp()}）")
        elif name == "do_auto_worker":
            append_activity(result)
            refresh_status()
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

    def do_auto(force: bool) -> None:
        set_footer("正在续期/推送…")
        worker(do_auto_worker, force)

    def do_auto_worker(force: bool) -> str:
        rc = auto_check(force=force)
        tail = _tail(PUSH_LOG, 4)
        return ("推送完成" if rc == 0 else "推送未完成") + "\n" + tail

    def do_refresh_only() -> None:
        set_footer("正在刷新 cookie…")
        worker(do_refresh_only_worker)

    def do_refresh_only_worker() -> str:
        try:
            r = refresh_cookie()
        except subprocess.TimeoutExpired:
            return "刷新超时"
        text = ((r.stdout or "") + (r.stderr or "")).strip()
        return f"刷新退出码 {r.returncode}\n" + "\n".join(text.splitlines()[-8:])

    def do_service(action: str) -> None:
        set_footer("正在操作服务…")
        worker(do_service_worker, action)

    def do_service_worker(action: str) -> str:
        r = ssh(f"systemctl {action} tj-lecture", timeout=30)
        return f"systemctl {action} → 退出码 {r.returncode} {(r.stderr or '').strip()[:80]}"

    def do_fix_task() -> None:
        set_footer("正在修复计划任务…")
        worker(do_fix_task_worker)

    def do_fix_task_worker() -> str:
        r = fix_scheduled_task()
        if r.returncode == 0:
            return "计划任务已改为 pythonw --auto（无窗口）"
        return ("计划任务修复失败：需要管理员权限。请右键「同济讲堂助手」→ 以管理员身份运行，"
                "再点一次此按钮。" + ((r.stderr or "") + (r.stdout or "")).strip()[:120])

    def do_apply_params() -> None:
        set_footer("正在应用参数…")
        worker(do_apply_params_worker)

    def do_apply_params_worker() -> str:
        try:
            r = apply_params(level_var.get().split()[0], poll_var.get(), lead_var.get(), interval_var.get())
            return f"参数已应用（退出码 {r.returncode}）{(r.stderr or '').strip()[:100]}"
        except Exception as exc:  # noqa: BLE001
            return f"参数无效：{exc}"

    def fill_params(result) -> None:
        if isinstance(result, dict):
            if "level" in result:
                level_var.set(result["level"])
            if "poll" in result:
                poll_var.set(result["poll"])
            if "lead" in result:
                lead_var.set(result["lead"])
            if "interval" in result:
                interval_var.set(result["interval"])

    def do_read_params() -> None:
        set_footer("正在读取参数…")
        worker(do_read_params_worker)

    def do_read_params_worker() -> dict:
        r = ssh("grep '^ExecStart=' /etc/systemd/system/tj-lecture.service", timeout=20)
        line = (r.stdout or "").strip()
        out = {}
        for key in ("level", "poll", "lead", "interval"):
            m = re.search(rf"--{key}\s+(\S+)", line)
            if m:
                out[key] = m.group(1)
        return out

    def do_load_skip() -> None:
        set_footer("正在读取跳过名单…")
        worker(do_load_skip_worker)

    def save_skip() -> None:
        text = skip_text.get("1.0", "end").rstrip() + "\n"
        return text

    def do_save_skip() -> None:
        set_footer("正在保存跳过名单…")
        worker(do_save_skip_worker, save_skip())

    def do_save_skip_worker(text: str) -> str:
        r = save_skip_to_server(text)
        return f"跳过名单已保存（退出码 {r.returncode}）"

    root.after(200, drain)
    root.after(100, refresh_status)
    root.after(1000, do_read_params)  # 启动后读取一次参数

    def periodic_refresh() -> None:
        worker(fetch_status_worker)
        root.after(60000, periodic_refresh)

    root.after(60000, periodic_refresh)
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
            if k == "LOG":
                continue
            print(f"{k}: {v}")
        print("---- LOG ----")
        print(snap.get("LOG", ""))
        return 0
    try:
        return run_gui()
    except Exception:
        import traceback
        append_log(APP_LOG, "[x] GUI 异常:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    raise SystemExit(main())
