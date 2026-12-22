#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同济高等讲堂 · 常驻自动报名守护进程

策略
----
* 每 `--poll` 秒拉一次「有余位」列表：正在报名的直接抢；已报满的讲座一旦有人
  取消，会重新出现在这个列表里，于是被顺手捡漏。
* 每 `--slow-poll` 秒拉一次「未开始报名」列表；进入 `--arm` 秒窗口后按服务端
  时钟准点提交。
* 服务端若返回「不在当前讲座报名范围内」（院级讲座限定本院、或不在名单），
  该讲座直接标记 `out_of_scope` 永久跳过，不再浪费请求。
* 状态写进 `watch-state.json`，重启不重复报名。
* 凭证失效时调用 refresh-cookie.ps1 自动续期。

用法
----
    watch.cmd                      # 常驻
    watch.cmd --once --dry-run     # 只跑一轮，不提交，看会抢什么
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import queue
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tjh import (  # noqa: E402
    BASE,
    CN_TZ,
    DONE_WORDS,
    ENDED_WORDS,
    FULL_WORDS,
    LIST_WORDS,
    NOT_START_WORDS,
    ApiError,
    TjLecture,
    TokenExpired,
    parse_time,
)

STATE_FILE = ROOT / "watch-state.json"
LOG_FILE = ROOT / "watch.log"
SKIP_FILE = ROOT / "skip.txt"
COOKIE_FILE = ROOT / "cookie.txt"
NEED_FLAG = ROOT / "NEED_COOKIE"
TRACE_DIR = ROOT / "traces"
LOG_MAX_BYTES = 2_000_000
LOG_KEEP_LINES = 3000
IS_WINDOWS = sys.platform == "win32"

TERMINAL = {"registered", "out_of_scope", "ended", "no_qualification", "cancelled"}
SCOPE_WORDS = ("不在当前讲座报名范围内", "不在报名范围", "无报名资格", "不具备", "不在名单")
# 出现这些字样说明登录态没了（401 nologin），必须走续期，不能当普通网络错误重试
AUTH_HINTS = ("401", "nologin", "未登录", "登录超时", "登录态失效")

log = logging.getLogger("watch")
TRACE_LOCK = threading.Lock()


def trace(event: str, **fields) -> None:
    """按天把每个动作写进 traces/YYYY-MM-DD.jsonl，用于事后逐轮分析卡点效率。"""
    try:
        TRACE_DIR.mkdir(exist_ok=True)
        day = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        rec = {
            "t": round(time.time(), 3),
            "ts": datetime.now(CN_TZ).strftime("%H:%M:%S.%f")[:-3],
            "event": event,
        }
        rec.update(fields)
        with TRACE_LOCK:
            with (TRACE_DIR / f"{day}.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def trim_log() -> None:
    """日志超过 2MB 就只保留最近 3000 行，避免长期跑把盘塞满。"""
    try:
        if not LOG_FILE.exists() or LOG_FILE.stat().st_size <= LOG_MAX_BYTES:
            return
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = lines[-LOG_KEEP_LINES:]
        LOG_FILE.write_text("\n".join(tail) + "\n", encoding="utf-8")
    except OSError:
        pass


def setup_logging() -> None:
    trim_log()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(fmt)
    handlers = [fh]
    # systemd 服务已经用 StandardOutput 重定向；控制台再写一份会让 stdout.log
    # 无限增长（曾涨到 45MB）。服务模式下只写 watch.log，本地手动运行才保留控制台。
    if not os.environ.get("INVOCATION_ID"):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        handlers.append(sh)
    log.setLevel(logging.INFO)
    log.handlers = handlers


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("状态文件损坏，重新开始")
    return {"lectures": {}, "counters": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def acquire_single_instance():
    """文件锁保证只有一个实例（进程退出时锁自动释放）。"""
    fh = open(ROOT / "watch.lock", "a+")
    if IS_WINDOWS:
        try:
            import msvcrt
        except ImportError:
            return fh
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("已有 watch.py 实例在运行，本次退出", file=sys.stderr)
            raise SystemExit(0)
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("已有 watch.py 实例在运行，本次退出", file=sys.stderr)
            raise SystemExit(0)
    return fh


def read_credential(name: str, env_name: str) -> str:
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    path = ROOT / name
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return ""


def make_api(args: argparse.Namespace) -> TjLecture:
    token = read_credential("token.txt", "TJH_TOKEN")
    cookie = read_credential("cookie.txt", "TJH_COOKIE")
    if not token and not cookie:
        raise SystemExit("× 没有凭证：先跑 refresh-cookie.ps1 或填写 cookie.txt")
    api = TjLecture(token=token, cookie=cookie, ua=args.ua or "", verbose=args.verbose)
    # 双保险：即使环境里存在 HTTP(S)_PROXY，也强制直连
    api.session.trust_env = False
    api.session.proxies = {}
    return api


def fetch_all(
    api: TjLecture,
    status: int,
    time_filter: int,
    class_level: int = 0,
    max_pages: int = 12,
) -> list[dict]:
    rows: list[dict] = []
    page = 1
    while True:
        payload = api.list_lectures(
            page=page,
            page_size=50,
            status=status,
            time_filter=time_filter,
            class_level=class_level,
        )
        data = payload.get("data") or {}
        batch = data.get("row") or []
        rows.extend(batch)
        total = int(data.get("totalPage") or 1)
        if page >= total or page >= max_pages or not batch:
            break
        page += 1
    return rows


def is_scope_error(text: str) -> bool:
    return any(word in text for word in SCOPE_WORDS)


def is_auth_error(text: str) -> bool:
    return any(hint in text for hint in AUTH_HINTS)


def refresh_detail(api: TjLecture, data_id: str) -> None:
    """重新拉一次详情页（对应前端的"退出详情页再重进"）。

    站点的报名上下文绑定在"进入详情页"这个动作上；一次提交失败后，
    必须重新进入详情页才能再次报名，否则会一直返回
    "报名失败！请重新进入详情页"。
    """
    try:
        api.detail(data_id)
    except TokenExpired:
        raise
    except (ApiError, OSError):
        pass


def _grab_impl(
    api: TjLecture,
    data_id: str,
    args: argparse.Namespace,
    target_ts: float | None = None,
) -> tuple[str, str]:
    """抢一场讲座。返回 (结果, 说明)。

    结果: registered / out_of_scope / full / ended / not_open / error / timeout / dry_run
    """
    prefetched_code: str | None = None
    prefetched_until = 0.0

    def _delta(ts: float) -> float | None:
        """相对卡点目标的毫秒数（负数=提前），用于事后优化时间线。"""
        if target_ts is None:
            return None
        return round((ts - target_ts) * 1000, 1)

    if target_ts is not None:
        warmed = False
        while True:
            remain = target_ts - api.now()
            if remain <= 0:
                break
            # 卡点起跑前 2.5 秒先签好凭证。凭证实测至少 77 秒有效、失败提交后
            # 仍可复用；这样开放瞬间的提交省掉 SetCredentials 的 100–800ms。
            if prefetched_code is None and remain <= 2.5:
                t_pf = time.time()
                try:
                    prefetched_code = api.set_credentials(data_id)
                    prefetched_until = api.now() + 5.0
                    trace(
                        "prefetch",
                        data_id=data_id,
                        ok=True,
                        ms=round((time.time() - t_pf) * 1000, 1),
                        delta_ms=_delta(t_pf),
                        valid_until_ms=_delta(prefetched_until),
                    )
                except TokenExpired:
                    raise
                except ApiError as exc:
                    # 用空串标记"本次已尝试预取"，否则每轮都会重试
                    prefetched_code = ""
                    trace(
                        "prefetch",
                        data_id=data_id,
                        ok=False,
                        ms=round((time.time() - t_pf) * 1000, 1),
                        delta_ms=_delta(t_pf),
                        err=str(exc)[:200],
                    )
                continue
            # 起跑前 1.5 秒发一个 HEAD，把 TCP/TLS 连接预热好，
            # 避免等待 165 秒后第一次提交还要重新握手
            if not warmed and remain <= 1.5:
                t_w = time.time()
                ok = False
                try:
                    api.session.head(BASE + "/", timeout=2)
                    ok = True
                except Exception:
                    pass
                trace(
                    "warmup",
                    data_id=data_id,
                    ok=ok,
                    ms=round((time.time() - t_w) * 1000, 1),
                    delta_ms=_delta(t_w),
                    offset=round(api.offset, 3),
                )
                warmed = True
                continue
            # 不要在整段 remain 上睡过去，否则会跳过预热/预取时刻
            if prefetched_code is None:
                threshold = 2.5
            elif not warmed:
                threshold = 1.5
            else:
                threshold = 0.0
            if threshold and remain > threshold:
                time.sleep(max(0.01, min(remain - threshold + 0.01, 30.0)))
            else:
                time.sleep(min(remain, 30.0))
    trace(
        "start",
        data_id=data_id,
        target_ts=target_ts,
        delta_ms=_delta(time.time()),
        offset=round(api.offset, 3),
        interval=args.interval,
        patience=args.patience,
    )
    deadline = api.now() + (args.patience if target_ts is not None else args.now_patience)
    attempt = 0
    soft_fail = 0
    # 卡点场景要一直试到 patience 用完；普通捡漏限制次数，避免空转
    soft_cap = 200 if target_ts is not None else 12
    while api.now() < deadline:
        attempt += 1
        # 卡点窗口内：优先复用 2.5 秒前预取的凭证，省掉一次 SetCredentials 往返；
        # 超过 5 秒就重新签，避免拿过期 code 反复试。
        cached = bool(target_ts is not None and prefetched_code and api.now() < prefetched_until)
        t0 = time.time()
        if cached:
            code = prefetched_code or ""
        else:
            try:
                code = api.set_credentials(data_id)
            except TokenExpired:
                raise
            except ApiError as exc:
                text = str(exc)
                trace(
                    "attempt",
                    data_id=data_id,
                    n=attempt,
                    phase="set_credentials",
                    ok=False,
                    ms=round((time.time() - t0) * 1000, 1),
                    delta_ms=_delta(t0),
                    err=text[:220],
                    offset=round(api.offset, 3),
                )
                if is_scope_error(text):
                    return "out_of_scope", text
                # status 8 / "已提交报名，等待结果"：服务端已有待定报名，别再重试
                if "已提交" in text or "'status': 8" in text:
                    return "pending", text
                # status 9 / "已报名"：这场本来就报过了
                if "'status': 9" in text or "已报名" in text:
                    return "registered", text
                # "当前讲座已报满"（status 10）等：确实没位了，别再空转
                if any(w in text for w in FULL_WORDS) or "'status': 10" in text:
                    return "full", text
                if any(w in text for w in NOT_START_WORDS):
                    time.sleep(args.interval)
                    continue
                # 开放瞬间的通用拒绝：继续试，别放弃
                if "重新进入详情页" in text:
                    # 开放前被拒是预期（还没到时间）；不要重进详情页，也不要丢预取 code
                    if target_ts is not None and api.now() < target_ts + args.lead:
                        time.sleep(args.interval)
                        continue
                    soft_fail += 1
                    # 站点要求"退出详情页重进"才能再次报名：这里重新拉一次详情，
                    # 让服务端重建报名上下文，否则会一直在同一个失效状态里打转
                    refresh_detail(api, data_id)
                    prefetched_code = None
                    prefetched_until = 0.0
                    # 非卡点场景：这种"业务拒绝"说明状态已过期，试 3 次就冷却
                    if target_ts is None and soft_fail >= 3:
                        return "business", text
                    if soft_fail >= soft_cap:
                        return "error", text
                    time.sleep(args.interval)
                    continue
                log.warning("取报名凭证失败（第 %d 次）：%s", attempt, text)
                return "error", text

            if target_ts is not None:
                # 本轮自己签的 code 也供紧随其后的重试复用
                prefetched_code = code
                prefetched_until = api.now() + 5.0

        if args.dry_run:
            trace("attempt", data_id=data_id, n=attempt, phase="dry_run",
                  ok=True, ms=round((time.time() - t0) * 1000, 1))
            return "dry_run", f"第 {attempt} 次：拿到报名凭证，dry-run 未提交"

        t1 = time.time()
        try:
            resp = api.signup_with_code(code)
        except TokenExpired:
            raise
        except ApiError as exc:
            trace(
                "attempt",
                data_id=data_id,
                n=attempt,
                phase="submit",
                ok=False,
                set_ms=round((t1 - t0) * 1000, 1),
                submit_ms=round((time.time() - t1) * 1000, 1),
                delta_ms=_delta(t0),
                done_delta_ms=_delta(time.time()),
                cached=cached,
                err=str(exc)[:220],
            )
            return "error", str(exc)

        state = resp.get("state")
        msg = str(resp.get("msg") or "")
        trace(
            "attempt",
            data_id=data_id,
            n=attempt,
            phase="submit",
            ok=(state == "success"),
            set_ms=round((t1 - t0) * 1000, 1),
            submit_ms=round((time.time() - t1) * 1000, 1),
            delta_ms=_delta(t0),
            done_delta_ms=_delta(time.time()),
            cached=cached,
            state=state,
            msg=msg[:200],
            offset=round(api.offset, 3),
        )
        if state == "success":
            ok, text = api.wait_signup_result(data_id)
            return ("registered" if ok else "unknown"), text
        if any(w in msg for w in DONE_WORDS):
            return "registered", msg
        if any(w in msg for w in LIST_WORDS):
            return "out_of_scope", msg
        if any(w in msg for w in FULL_WORDS):
            return "full", msg
        # "报名失败！请重新进入详情页" 在开放瞬间是"还差一点 / 凭证刚失效"的通用拒绝，
        # 不能当作已满直接放弃——2026-12-03 09:00 那场就是因为早了 20ms 被这句拒绝，
        # 结果脚本直接停手，名额随即被抢光。这里要一直重试到 patience 用完。
        if "重新进入详情页" in msg:
            # 开放前被拒是预期（还没到时间）；保留预取 code，省掉重进详情页的往返
            if target_ts is not None and api.now() < target_ts + args.lead:
                time.sleep(args.interval)
                continue
            soft_fail += 1
            # 同样要"重进详情页"才能再报；重进后旧 code 作废
            refresh_detail(api, data_id)
            prefetched_code = None
            prefetched_until = 0.0
            if target_ts is None and soft_fail >= 3:
                return "business", msg
            if soft_fail >= soft_cap:
                return "error", msg
            time.sleep(args.interval)
            continue
        if any(w in msg for w in ENDED_WORDS):
            return "ended", msg
        if any(w in msg for w in NOT_START_WORDS):
            time.sleep(args.interval)
            continue
        return "error", msg or str(resp)

    return "timeout", f"共尝试 {attempt} 次仍未成功"


def grab(
    api: TjLecture,
    data_id: str,
    args: argparse.Namespace,
    target_ts: float | None = None,
) -> tuple[str, str]:
    t_start = time.time()
    try:
        result, detail = _grab_impl(api, data_id, args, target_ts=target_ts)
    except Exception as exc:
        trace(
            "result",
            data_id=data_id,
            result="exception",
            detail=str(exc)[:200],
            elapsed_ms=round((time.time() - t_start) * 1000, 1),
            target_ts=target_ts,
            delta_ms=(round((time.time() - target_ts) * 1000, 1) if target_ts is not None else None),
        )
        raise
    trace(
        "result",
        data_id=data_id,
        result=result,
        detail=detail[:200],
        elapsed_ms=round((time.time() - t_start) * 1000, 1),
        target_ts=target_ts,
        delta_ms=(round((time.time() - target_ts) * 1000, 1) if target_ts is not None else None),
    )
    return result, detail


def load_skip() -> set[str]:
    """skip.txt：一行一个 DataId，# 开头为注释。取消过的场次写进来就不会再抢。"""
    if not SKIP_FILE.exists():
        return set()
    ids = set()
    for line in SKIP_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            ids.add(line)
    return ids


SKIPS: set[str] = set()
SKIP_MTIME = 0.0
CARD_ACTIVE: set[str] = set()
CARD_RESULTS: "queue.Queue[tuple]" = queue.Queue()


def refresh_skips() -> None:
    """skip.txt 改了就重新加载，不用重启。"""
    global SKIPS, SKIP_MTIME
    try:
        mtime = SKIP_FILE.stat().st_mtime
    except OSError:
        SKIPS = set()
        return
    if mtime != SKIP_MTIME:
        SKIP_MTIME = mtime
        SKIPS = load_skip()
        log.info("skip.txt 已加载 %d 条", len(SKIPS))


def apply_result(state: dict, args: argparse.Namespace, data_id: str, title: str,
                 result: str, detail: str) -> None:
    entry = state["lectures"].setdefault(data_id, {"title": title})
    entry["title"] = title
    entry["detail"] = detail[:300]
    entry["at"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    entry["last_try"] = time.time()

    if result == "pending":
        # 服务端说"已提交报名，等待结果"：视为已报名，等复核确认
        entry["result"] = "registered"
        entry.pop("last_try", None)
        entry.pop("full_count", None)
        entry.pop("business_count", None)
        entry["verify_at"] = time.time() + args.verify_after
        today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        counters = state.setdefault("counters", {})
        counters[today] = counters.get(today, 0) + 1
        log.info("已提交（等待结果）：《%s》（%s）", title, detail[:120])
    elif result in ("registered",):
        entry["result"] = "registered"
        entry.pop("last_try", None)
        entry.pop("full_count", None)
        entry.pop("business_count", None)
        entry["verify_at"] = time.time() + args.verify_after
        today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        counters = state.setdefault("counters", {})
        counters[today] = counters.get(today, 0) + 1
        log.info("√ 报名成功：《%s》（%s）", title, detail)
    elif result == "out_of_scope":
        entry["result"] = "out_of_scope"
        entry.pop("last_try", None)
        entry.pop("business_count", None)
        log.info("跳过《%s》：不在报名范围（%s）", title, detail)
    elif result == "ended":
        entry["result"] = "ended"
        entry.pop("last_try", None)
        entry.pop("business_count", None)
        log.info("跳过《%s》：报名已结束", title)
    elif result == "dry_run":
        entry["result"] = "dry_run"
        log.info("（dry-run）《%s》：%s", title, detail)
    elif result == "business":
        entry["result"] = "business"
        entry["last_try"] = time.time()
        entry.pop("full_count", None)
        biz = int(entry.get("business_count") or 0) + 1
        entry["business_count"] = biz
        wait = min(5 * (2 ** min(biz - 1, 3)), 30)
        log.info("《%s》业务拒绝（列表状态已过期），%d 秒后再看", title, wait)
        trace("business_cooldown", data_id=data_id, title=title, wait=wait)
    elif result == "full":
        entry["result"] = "full"
        entry.pop("business_count", None)
        full_count = int(entry.get("full_count") or 0)
        # 记下连续"已满"次数，让下一次尝试逐级退避（5s→10s→…→60s）
        entry["full_count"] = full_count + 1
        entry["last_try"] = time.time()
        log.info("《%s》已满（连续 %d 次），%.0fs 后再试", title, full_count + 1,
                 min(5 * (2 ** min(full_count + 1, 4)), 60))
    else:
        entry["result"] = result
        log.info("《%s》本次未成功：%s（%s）", title, result, detail)

    save_state(state)


def handle_row(api: TjLecture, row: dict, args: argparse.Namespace, state: dict,
               due: list | None = None) -> None:
    data_id = str(row.get("DataId"))
    title = row.get("Cathedra") or ""
    status = row.get("LectureHallStatus")
    rec = state["lectures"].get(data_id) or {}

    if data_id in SKIPS:
        return
    if data_id in CARD_ACTIVE:
        return
    # 级别过滤兜底：列表行若带 ClassLevel，直接按它判断，防止接口忽略筛选参数
    level = row.get("ClassLevel")
    if args.level and level is not None:
        try:
            if int(level) != args.level:
                return
        except (TypeError, ValueError):
            pass
    if rec.get("result") in TERMINAL:
        return
    # 反复"已满"的场次会一直挂在「有余位」列表里，退避时间逐次拉长，
    # 避免每秒空刷（2026-12-02 10:00 那场就刷了 20 分钟）
    # 「有余位」的场次每秒都试一次（主循环 1 秒一轮）；退避只用于冷场
    # 连续失败后的冷却，避免"已满"计数把它拖成几十秒才动一次
    gap = 1.0 if status == 1 else args.retry_gap
    if rec.get("result") == "business":
        # 业务拒绝（列表状态过期）：首次 5 秒后再试，之后 10/20/30 秒退避。
        # 不要一上来就冷却 30 秒——捡漏时名额可能下一分钟就来。
        n = max(1, int(rec.get("business_count") or 1))
        gap = min(5 * (2 ** min(n - 1, 3)), 30)
    if time.time() - float(rec.get("last_try") or 0) < gap:
        return

    target_ts = None
    if status == 1:
        today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        used = state.get("counters", {}).get(today, 0)
        if args.max_per_day and used >= args.max_per_day:
            log.info("今日已报 %d 场，达上限，跳过《%s》", used, title)
            return
        if rec.get("result") == "full":
            log.info("捡漏命中：《%s》%s 刚放出名额，立刻抢", title, data_id)
        else:
            log.info("发现开放报名：《%s》%s", title, data_id)
    elif status == 3:
        open_at = parse_time(row.get("TimeSigningUp"))
        if not open_at:
            return
        wait = (open_at - datetime.now(CN_TZ)).total_seconds()
        if wait > args.arm:
            prev_open = rec.get("open_at")
            rec.update({"title": title, "open_at": open_at.strftime("%Y-%m-%d %H:%M:%S")})
            state["lectures"][data_id] = rec
            if prev_open != rec["open_at"]:
                log.info("登记卡点：《%s》%s 报名开放 %s", title, data_id, rec["open_at"])
                trace("armed", data_id=data_id, title=title, open_at=rec["open_at"])
            save_state(state)
            return
        if wait < -args.patience:
            return
        log.info(
            "进入卡点：《%s》%s（报名开放 %s，%+.0fs）",
            title, data_id, open_at.strftime("%Y-%m-%d %H:%M:%S"), wait,
        )
        trace("arm_enter", data_id=data_id, title=title,
              open_at=open_at.strftime("%Y-%m-%d %H:%M:%S"), wait_s=round(wait, 3))
        if due is not None:
            due.append({
                "data_id": data_id,
                "title": title,
                "target_ts": open_at.timestamp() - args.lead,
            })
            return
        target_ts = open_at.timestamp() - args.lead
    else:
        return

    result, detail = grab(api, data_id, args, target_ts=target_ts)
    apply_result(state, args, data_id, title, result, detail)


def _card_worker(task: dict, api_obj: TjLecture, args: argparse.Namespace) -> None:
    target = task["target_ts"]
    trace(
        "worker_start",
        data_id=task["data_id"],
        title=task.get("title", ""),
        target_ts=target,
        delta_ms=round((time.time() - target) * 1000, 1),
        api_ms=task.get("api_ms"),
        offset=round(getattr(api_obj, "offset", 0.0), 3),
    )
    try:
        r, d = grab(api_obj, task["data_id"], args, target_ts=target)
    except Exception as exc:  # noqa: BLE001
        r, d = "error", f"并发卡点异常：{exc}"
    CARD_RESULTS.put((task, r, d))


def start_card_batch(due: list[dict], args: argparse.Namespace, state: dict) -> int:
    """为到点的卡点启动后台线程；主循环继续跑，相邻开放时间也不会被阻塞。"""
    if not due:
        return 0
    started = 0
    started_tasks = []
    for task in due:
        did = task["data_id"]
        if did in CARD_ACTIVE:
            continue
        t_api = time.time()
        try:
            api_obj = make_api(args)
            api_obj.sync_time()
        except Exception as exc:  # noqa: BLE001
            log.warning("卡点并发：%s 创建连接失败：%s", task["title"], exc)
            apply_result(state, args, did, task["title"], "error", f"创建连接失败：{exc}")
            continue
        task_info = dict(task)
        task_info["api_ms"] = round((time.time() - t_api) * 1000, 1)
        CARD_ACTIVE.add(did)
        t = threading.Thread(target=_card_worker, args=(task_info, api_obj, args), daemon=True)
        t.start()
        started += 1
        started_tasks.append({
            "data_id": did,
            "title": task.get("title", ""),
            "target_ts": task["target_ts"],
            "api_ms": task_info["api_ms"],
        })
    if started:
        log.info("卡点并发：%d 场进入窗口（后台线程）", started)
        trace("batch_start", count=started, tasks=started_tasks)
    return started


def drain_card_results(state: dict, args: argparse.Namespace) -> None:
    while True:
        try:
            task, result, detail = CARD_RESULTS.get_nowait()
        except queue.Empty:
            return
        CARD_ACTIVE.discard(task["data_id"])
        apply_result(state, args, task["data_id"], task["title"], result, detail)


def cookie_db_signature() -> float:
    """微信 cookie 库的最后修改时间，用来判断"用户是否在微信里重新登录过"。"""
    base = Path(os.environ.get("APPDATA", "")) / "Tencent/xwechat/radium/web/profiles"
    latest = 0.0
    try:
        for path in base.glob("*/Network/Cookies"):
            latest = max(latest, path.stat().st_mtime)
    except OSError:
        pass
    return latest


def credential_signature() -> float:
    """Windows 看微信 cookie 库，Linux 看 cookie.txt 的修改时间。"""
    if IS_WINDOWS:
        return cookie_db_signature()
    try:
        return COOKIE_FILE.stat().st_mtime
    except OSError:
        return 0.0


def verify_registrations(api: TjLecture, state: dict) -> None:
    """报名成功后隔一段时间复核，抓"当时成功、后来被回滚"的假成功。"""
    now = time.time()
    changed = False
    for data_id, rec in list(state["lectures"].items()):
        if rec.get("result") != "registered" or not rec.get("verify_at"):
            continue
        if now < rec["verify_at"]:
            continue
        rec.pop("verify_at", None)
        try:
            result = api.signup_result(data_id)
        except TokenExpired:
            raise
        except (ApiError, OSError) as exc:
            log.warning("复核《%s》失败，稍后再试：%s", rec.get("title"), exc)
            rec["verify_at"] = time.time() + 600
            changed = True
            continue
        st = result.get("state")
        if st == 1:
            log.info("复核通过：《%s》仍有效（报名时间 %s）", rec.get("title"), result.get("signUpTime"))
        elif st == -1:
            # 可能是你手动取消的；只记录，绝不重新抢回来
            log.warning(
                "《%s》已不在报名状态（state=%s），记为已取消，不再重抢",
                rec.get("title"), st,
            )
            rec["result"] = "cancelled"
            rec["detail"] = f"复核 state={st}"
            rec.pop("last_try", None)
            today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
            counters = state.setdefault("counters", {})
            if counters.get(today, 0) > 0:
                counters[today] -= 1
        else:
            # 服务端还在处理（如 state=0），别急着判死，过 10 分钟再查
            log.info("《%s》仍在处理中（state=%s），10 分钟后再复核", rec.get("title"), st)
            rec["verify_at"] = time.time() + 600
        changed = True
    if changed:
        save_state(state)


def refresh_cookie() -> bool:
    script = ROOT / "refresh-cookie.ps1"
    if not script.exists():
        log.error("找不到 refresh-cookie.ps1，无法自动续期")
        return False
    log.warning("凭证失效，尝试从微信本地库自动续期 ...")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("续期脚本执行失败：%s", exc)
        return False
    if proc.returncode == 0:
        log.info("√ 续期成功")
        return True
    log.error("续期失败（退出码 %s）：%s", proc.returncode, (proc.stdout or "")[-500:])
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同济高等讲堂常驻自动报名")
    parser.add_argument("--poll", type=float, default=1.0, help="健康时的轮询间隔（快档）")
    parser.add_argument("--poll-slow", type=float, default=5.0, help="被限流后的轮询间隔（慢档）")
    parser.add_argument("--probe-after", type=float, default=1800.0, help="慢档持续多少秒后试探提速")
    parser.add_argument("--slow-poll", type=float, default=600.0, help="拉「未开始」列表间隔")
    parser.add_argument("--level", type=int, default=2, help="只抢某级别：0 全部 / 1 校级 / 2 院级（默认只抢院级）")
    parser.add_argument("--arm", type=float, default=180.0, help="开放前多少秒进入卡点")
    parser.add_argument("--lead", type=float, default=1.0,
                        help="提前多少秒开始提交（抵消 Date 头秒级精度的校准误差）")
    parser.add_argument("--patience", type=float, default=180.0, help="卡点后最多坚持秒数")
    parser.add_argument("--now-patience", type=float, default=20.0, help="已开放讲座单次尝试的坚持秒数")
    parser.add_argument("--interval", type=float, default=0.05,
                        help="两次报名尝试之间的睡眠秒数（卡点抢票用）")
    parser.add_argument("--no-pickup", action="store_true",
                        help="不捡漏：不拉取/不处理有余位列表，只做固定开放卡点")
    parser.add_argument("--retry-gap", type=float, default=300.0, help="同一讲座两次尝试的最小间隔")
    parser.add_argument("--max-per-day", type=int, default=0, help="每天最多报名场次，0 不限")
    parser.add_argument("--heartbeat", type=float, default=600.0, help="心跳日志间隔秒数")
    parser.add_argument("--verify-after", type=float, default=600.0, help="报名成功后多少秒复核一次")
    parser.add_argument("--session-ttl", type=float, default=1800.0, help="多少秒重建一次连接，0 不重建")
    parser.add_argument("--ua", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    # 强制直连：隧道/反串常会往环境里塞代理变量，这里全部清掉，
    # 保证本进程和它拉起的子进程都只走直连
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        os.environ.pop(var, None)

    setup_logging()
    _lock = acquire_single_instance()
    state = load_state()
    refresh_skips()
    api: TjLecture | None = None
    next_slow = 0.0
    last_beat = time.time()
    polls = 0
    fail_streak = 0
    last_refresh = 0.0
    db_sig = 0.0
    refresh_fails = 0
    api_born = 0.0
    # 自适应：健康时快档，被限流自动降慢档，隔一段时间再试探提速
    fast_mode = True
    degraded_until = 0.0
    probe_wait = args.probe_after
    fast_since = 0.0

    log.info(
        "守护启动：poll=%.0fs(慢档%.0fs) slow-poll=%.0fs arm=%.0fs dry-run=%s no-pickup=%s",
        args.poll, args.poll_slow, args.slow_poll, args.arm, args.dry_run, args.no_pickup,
    )
    log.info("直连模式：已清除代理环境变量，trust_env=False")
    trace("config", poll=args.poll, poll_slow=args.poll_slow, slow_poll=args.slow_poll,
          arm=args.arm, lead=args.lead, patience=args.patience, interval=args.interval,
          level=args.level, once=args.once, no_pickup=args.no_pickup)

    while True:
        cycle_start = time.time()
        try:
            drain_card_results(state, args)
            refresh_skips()
            if api is None:
                api = make_api(args)
                api.sync_time()
                api_born = time.time()
            elif args.session_ttl and time.time() - api_born > args.session_ttl:
                # 定期换新连接，避免长期复用被服务端掐断的 socket
                api = make_api(args)
                api.sync_time()
                api_born = time.time()

            # 有余位：捡漏。--no-pickup 时整段跳过，只看固定开放卡点
            if not args.no_pickup:
                open_rows = fetch_all(api, status=1, time_filter=0, class_level=args.level)
                open_ids = {str(r.get("DataId")) for r in open_rows}
                for row in open_rows:
                    handle_row(api, row, args, state)

                # 不在「有余位」列表里的场次说明确实满了；等它下次重新出现，
                # 就是新的放号机会，把退避计数清零，别拿旧账拖慢捡漏
                for did, rec in state["lectures"].items():
                    if did in open_ids:
                        continue
                    if rec.get("full_count"):
                        rec["full_count"] = 0
                    if rec.get("business_count"):
                        rec["business_count"] = 0

            # 未开始：登记卡点（同样只登记目标级别）
            if time.time() >= next_slow:
                due: list[dict] = []
                for row in fetch_all(api, status=3, time_filter=0, class_level=args.level):
                    handle_row(api, row, args, state, due=due)
                next_slow = time.time() + args.slow_poll
                if due:
                    start_card_batch(due, args, state)
                # 如果已登记的场次马上要开放，把下一次「未开始」扫描提前到卡点窗口内。
                # 注意唤醒点必须落在 open-arm 之后：如果把扫描排在 open-arm-5，
                # 那时 wait 还大于 arm，只登记不卡点，之后 next_slow 推到 +600s，
                # 整段窗口就错过了（2026-12-02 14:00 那场就是这么丢的）。
                for rec in state["lectures"].values():
                    if rec.get("result") in TERMINAL or not rec.get("open_at"):
                        continue
                    t = parse_time(rec["open_at"])
                    if not t:
                        continue
                    wake = t.timestamp() - args.arm + 15
                    if time.time() < wake < next_slow:
                        next_slow = wake
                        log.info(
                            "卡点唤醒：%s 将于 %s 扫描并进入卡点",
                            rec.get("title"),
                            datetime.fromtimestamp(wake, CN_TZ).strftime("%m-%d %H:%M:%S"),
                        )
                        trace(
                            "wake",
                            title=rec.get("title"),
                            wake=datetime.fromtimestamp(wake, CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                        )

            # 复核已报名的讲座，抓"当时成功、后来回滚"的假成功
            verify_registrations(api, state)

            # 认证恢复正常就把"待更新"标记清掉，PC 端据此判断要不要推送
            if NEED_FLAG.exists():
                try:
                    NEED_FLAG.unlink()
                    log.info("cookie 已恢复，清除待更新标记")
                except OSError:
                    pass

            fail_streak = 0
            if not fast_mode and time.time() >= degraded_until:
                fast_mode = True
                fast_since = time.time()
                log.info("慢档已跑满 %.0f 分钟，试探恢复快档 %.0fs", probe_wait / 60, args.poll)

            if args.once:
                log.info("单轮结束")
                return 0

            polls += 1
            if time.time() - last_beat >= args.heartbeat:
                today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
                log.info(
                    "心跳：轮询 %d 次，今日已报 %d 场，跟踪 %d 场",
                    polls, state.get("counters", {}).get(today, 0), len(state["lectures"]),
                )
                last_beat = time.time()

        except (TokenExpired, ApiError, OSError) as exc:
            text = str(exc)
            if isinstance(exc, TokenExpired) or is_auth_error(text):
                api = None
                try:
                    NEED_FLAG.write_text(
                        datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8"
                    )
                except OSError:
                    pass
                sig = credential_signature()
                db_changed = (not db_sig) or abs(sig - db_sig) >= 1
                wait_s = min(300 * (2 ** min(refresh_fails, 3)), 2400)

                if not IS_WINDOWS:
                    # 服务器上没有微信：等外面把新的 cookie.txt 传上来
                    if not db_changed:
                        log.info(
                            "登录态失效，等待更新 cookie.txt（每 %d 分钟检查一次）",
                            wait_s // 60,
                        )
                        time.sleep(wait_s)
                        continue
                    db_sig = sig
                    refresh_fails = 0
                    fail_streak = 0
                    log.info("检测到 cookie.txt 已更新，重新加载")
                    continue

                if not db_changed:
                    # 微信库没动说明你还没重新登录，安静等着，不刷屏
                    log.info(
                        "登录态失效，等你用电脑微信打开一次讲座页（%d 分钟后再检查）",
                        wait_s // 60,
                    )
                    time.sleep(wait_s)
                    continue
                db_sig = sig
                last_refresh = time.time()
                if refresh_cookie():
                    refresh_fails = 0
                    fail_streak = 0
                    log.info("续期成功，恢复轮询")
                else:
                    refresh_fails += 1
                    log.error(
                        "续期失败（连续 %d 次）：用电脑微信打开 "
                        "https://lecture.tongji.edu.cn/wxpage/index 一次，让它自动重新登录；"
                        "%d 分钟后自动再试",
                        refresh_fails, wait_s // 60,
                    )
                    time.sleep(wait_s)
                continue

            fail_streak += 1
            if fail_streak >= 3 and fast_mode:
                fast_mode = False
                degraded_until = time.time() + probe_wait
                log.warning(
                    "连续失败，判定被限流：降到慢档 %.0fs，%.0f 分钟后再试探快档",
                    args.poll_slow, probe_wait / 60,
                )
                if fast_since and time.time() - fast_since < probe_wait:
                    probe_wait = min(probe_wait * 2, 14400)
                    log.info("提速不久又被限流，下次试探间隔延长到 %.0f 分钟", probe_wait / 60)
            elif not fast_mode:
                # 慢档里又失败，说明封禁还没过，把试探时间往后推
                degraded_until = time.time() + probe_wait
            # 连续连接失败多半是被限流，退避逐步拉长到 10 分钟，让封禁过期
            delay = min(max(args.poll, 1.0) * (2 ** min(fail_streak, 8)), 600.0)
            jitter = random.uniform(0, 5)
            if next_slow:
                wake_in = next_slow - time.time()
                if wake_in <= 0.2:
                    delay, jitter = 0.2, 0.0
                elif wake_in < delay:
                    delay, jitter = max(0.2, wake_in - 0.1), 0.0
            hint = "（疑似被限流，先冷静一会儿）" if fail_streak >= 5 else ""
            log.warning(
                "循环出错（连续 %d 次）%s：%s，%.0fs 后重试",
                fail_streak, hint, text[:150], delay,
            )
            # 连接被重置时，连接池里可能全是坏 socket；丢弃 session 下一轮重连
            api = None
            time.sleep(delay + jitter)
            continue

        interval = args.poll if (args.no_pickup or fast_mode) else args.poll_slow
        elapsed = time.time() - cycle_start
        sleep_for = max(0.2, interval - elapsed)
        jitter = random.uniform(0, min(0.3, interval * 0.2))
        # 睡眠不能越过下一个「未开始」扫描的唤醒点，否则 poll=100s 时卡点会迟到
        if next_slow:
            wake_in = next_slow - time.time()
            if wake_in <= 0.2:
                sleep_for, jitter = 0.2, 0.0
            elif wake_in < sleep_for:
                sleep_for, jitter = max(0.2, wake_in - 0.1), 0.0
        time.sleep(sleep_for + jitter)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log.info("收到中断，退出")
        raise SystemExit(0)
