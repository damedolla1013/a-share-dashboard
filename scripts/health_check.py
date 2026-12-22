#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每晚体检：不抓数、不写数据，只回答一个问题——**数据是不是最新的**。

为什么需要它
------------
18:00 的定时任务在后台悄悄跑：失败只写日志，任务根本没启动时连日志都没有
（12-18、12-21 两天就是「无日志 = 没跑」，用户到打开页面才发现）。
本脚本计划每晚 21:00 由计划任务 AShareDashboardHealthCheck 调起，
做三层体检，任何一层亮红灯就弹桌面通知：

  ① 数据新鲜度：本地三条序列的最新日期 vs 「应到的最近完整交易日」
     （交易日历走腾讯，不依赖东财，封锁期间也可用）
  ② 今日心跳：今天是交易日且已过 19:00，却找不到今天的刷新日志
     → 18:00 的任务没跑（关机 / 没插电 / 被禁用）
  ③ 日历兜底：腾讯日历也拿不到时，改按「数据日期距今天几个工作日」
     估算（阈值 3 天，给节假日留余量；只在日历不可用时才启用，
     正常情况下节假日不会误报）

产物：logs/status.json（供页面/人工核对），以及落后时的桌面弹窗。

退出码：0 = 一切正常；4 = 数据落后或今日无心跳；5 = 连判断都做不了
（数据文件缺失等，同样弹通知）。

用法
----
    python scripts/health_check.py
"""
from __future__ import annotations

import csv
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

DATA = ROOT / "data"
LOGDIR = ROOT / "logs"
STATUS_JSON = LOGDIR / "status.json"
SERIES = ["hs300_pb_history.csv", "all_a_below_history.csv", "hs300_erp_history.csv"]

# 距 18:00 的刷新留 1 小时缓冲：19:00 之后仍无日志才算「没跑」
HEARTBEAT_HOUR = 19
# 日历不可用时的兜底阈值：数据日期距今天 ≥3 个工作日才报落后（节假日余量）
WEEKDAY_LAG_WARN = 3


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- 基础读取
def _last_cached_date() -> str | None:
    """三条序列共同最新日期（口径与 refresh_job.data_lag 完全一致）。"""
    sets: list[set[str]] = []
    for name in SERIES:
        p = DATA / name
        if not p.exists():
            return None
        ds: set[str] = set()
        with p.open("r", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                d = (r.get("date") or "").strip()
                if d:
                    ds.add(d)
        if not ds:
            return None
        sets.append(ds)
    common = set.intersection(*sets) if sets else set()
    return max(common) if common else None


def _fetch_target_trading_day() -> str | None:
    """最近完整交易日（腾讯日历；拿不到返回 None，绝不抛异常）。"""
    try:
        import build_dashboard as B                      # noqa: F401  仅为取数
        import pb_snapshot as P
        cal = B.fetch_calendar(P)
        return B.last_complete_trading_day(cal)
    except Exception as exc:                             # noqa: BLE001
        log(f"  [体检] 交易日历不可用（{type(exc).__name__}: {str(exc)[:80]}）")
        return None


def _weekdays_between(start: date, end: date) -> int:
    """(start, end] 之间有几个工作日（与 status_line 同口径）。"""
    n = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            n += 1
        cur = cur + timedelta(days=1)
    return n


# ---------------------------------------------------------------- 今日心跳
def _latest_refresh_log() -> tuple[str | None, str | None]:
    """最新的刷新日志（按文件名日期）。返回 (日志日期YYYYMMDD, 结论文字)。"""
    best_name, best_date, verdict = None, None, None
    try:
        for p in LOGDIR.glob("refresh_*.log"):
            m = re.search(r"refresh_(\d{8})\.log$", p.name)
            if not m:
                continue
            d = m.group(1)
            if best_date is None or d > best_date:
                best_date, best_name = d, p.name
    except OSError:
        return None, None
    if best_name:
        try:
            tail = (LOGDIR / best_name).read_text(
                encoding="utf-8", errors="replace")[-4000:]
            # refresh_only.bat 的收尾行：[OK] / [ERROR] ... code N
            errs = re.findall(r"\[ERROR\] refresh_job\.py exited with code (\d+)", tail)
            if errs:
                verdict = f"exit {errs[-1]}"
            elif "[OK] refresh finished successfully" in tail:
                verdict = "ok"
            else:
                verdict = "interrupted"
        except OSError:
            pass
    return best_date, verdict


# ---------------------------------------------------------------- 主流程
def main() -> int:
    now = datetime.now()
    today = now.strftime("%Y%m%d")
    problems: list[str] = []

    cached = _last_cached_date()
    if cached is None:
        log("[严重] 读不到三条历史序列，无法判断数据新鲜度")
        _write_status(now, None, None, False, "数据文件缺失或为空", problems)
        _toast("择时看板 · 体检异常", "读不到本地数据文件，请打开 启动.bat 检查。")
        return 5

    target = _fetch_target_trading_day()
    calendar_ok = target is not None
    behind = False
    if calendar_ok:
        if cached < (target or ""):
            behind = True
            problems.append(f"数据停在 {cached}，应到 {target}")
            log(f"[落后] 数据停在 {cached}，应到 {target}")
        else:
            log(f"[正常] 数据 {cached} 已达最近完整交易日 {target}")
    else:
        # 日历不可用 → 工作日估算兜底（只在今天也拿不到日历时启用）
        try:
            lag = _weekdays_between(date.fromisoformat(cached), now.date())
        except ValueError:
            lag = 0
        if lag >= WEEKDAY_LAG_WARN:
            behind = True
            problems.append(f"数据停在 {cached}（约落后 {lag} 个工作日，日历不可用仅估算）")
            log(f"[疑似落后] 数据停在 {cached}，工作日估算落后 {lag} 天")
        else:
            log(f"[正常·估算] 数据 {cached}，日历不可用，工作日估算落后 {lag} 天")

    # ② 今日心跳：交易日（日历里有今天）且已过 19:00，却没有今天的日志
    log_date, verdict = _latest_refresh_log()
    no_heartbeat = False
    if now.hour >= HEARTBEAT_HOUR:
        if calendar_ok:
            is_trading_today = _is_today_trading()
            if is_trading_today and log_date != today:
                no_heartbeat = True
                problems.append(f"今天没有刷新日志（最新日志 {log_date or '无'}）——18:00 任务可能没跑")
                log(f"[心跳缺失] 今天无刷新日志，最新为 {log_date or '无'}（结论 {verdict or '未知'}）")
            else:
                log(f"[心跳正常] 最新刷新日志 {log_date}（{verdict or '未知'}）")
        else:
            log(f"[心跳·跳过] 日历不可用，无法确认今天是否交易日（最新日志 {log_date or '无'}）")

    ok = (not behind) and (not no_heartbeat)
    msg = "；".join(problems) if problems else "数据正常"
    _write_status(now, cached, target, ok, msg, problems,
                  last_log=(log_date or ""), last_result=(verdict or ""))

    if not ok:
        log(f"[通知] {msg}")
        _toast("择时看板 · 数据没更新", msg + "。明早可双击 启动.bat 手动刷新确认。")
        return 4
    log("[OK] 体检通过")
    return 0


def _is_today_trading() -> bool:
    """今天是否交易日（仅当日历可用时调用）。"""
    try:
        import build_dashboard as B
        import pb_snapshot as P
        cal = B.fetch_calendar(P)
        return B.today_cn() in cal
    except Exception:                                    # noqa: BLE001
        return False


def _write_status(now: datetime, cached, target, ok, msg, problems,
                  last_log="", last_result="") -> None:
    try:
        LOGDIR.mkdir(exist_ok=True)
        STATUS_JSON.write_text(json.dumps({
            "time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "ok": ok,
            "dataDate": cached,
            "targetDate": target,
            "message": msg,
            "problems": problems,
            "lastRefreshLog": last_log,
            "lastRefreshResult": last_result,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        log(f"  [体检] status.json 写入失败：{exc}")


def _toast(title: str, msg: str) -> None:
    try:
        import notify
        notify.toast(title, msg, log=log)
    except Exception as exc:                             # noqa: BLE001
        log(f"  [体检] 通知失败（{type(exc).__name__}: {str(exc)[:80]}）")


if __name__ == "__main__":
    raise SystemExit(main())
