#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A 股估值看板 · 生成自包含 HTML
================================================
输出 择时-评估体系(权益).html：数据、规则、图表全部内嵌，双击即可在浏览器打开，
不需要联网，也不需要起本地服务器（file:// 下无法 fetch 本地 CSV，故内嵌）。

用法：
    python scripts/build_dashboard.py            # 用最近一次记录的读数
    python scripts/build_dashboard.py --live      # 先实时跑一次快照（约 100s）
    python scripts/build_dashboard.py -o out.html
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo
import time

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
sys.path.insert(0, str(ROOT / "scripts"))

# A 股 15:00 收盘，但东财的数据要到收盘后才最终结算。
# 统一以 18:00 为界：18:00 之后的快照才视为「当日收盘数据」写入序列；
# 18:00 之前一律不把当天纳入统计，避免用盘中价冒充收盘价污染分位基准。
MARKET_CLOSE = dtime(18, 0)


# ---------------------------------------------------------------- 北京时间
# 全流程统一用北京时间，与运行环境的系统时区彻底解耦。
#
# 为什么必须这么做：GitHub Actions 的 runner 默认是 UTC，而本工作流的 cron
# 是「UTC 10:30」＝ 北京 18:30。如果拿系统本地时间判断「是否已过 18:00
# 收盘口径」，在 CI 上 datetime.now() 返回的是 10:30 < 18:00 → 永远判定
# 「今天尚未收盘」→ 每天跳过抓取 → 数据永远停在最后一次本地更新的日期，
# 而且任务显示绿色「成功」，极难察觉。
def _cn_tz():
    """北京时间时区。优先 zoneinfo；Windows 若缺 tzdata 则退化为固定
    UTC+8——中国自 1991 年起不再使用夏令时，固定偏移与 IANA 数据完全等价。"""
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return timezone(timedelta(hours=8))


CN_TZ = _cn_tz()


def now_cn() -> datetime:
    """当前北京时间（返回 naive，便于与 MARKET_CLOSE 等纯时间直接比较）。"""
    return datetime.now(CN_TZ).replace(tzinfo=None)


def today_cn() -> str:
    """当前北京日期，格式 YYYY-MM-DD。"""
    return now_cn().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 数据准备
def load_csv_map(path: Path, col: str) -> dict[str, float]:
    if not path.exists():
        return {}
    out: dict[str, float] = {}
    with path.open("r", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            try:
                out[r["date"]] = float(r[col])
            except (KeyError, TypeError, ValueError):
                continue
    return out


# ---------------------------------------------------------------- 上证指数（000001.SH）
# 只做展示：走势图 + 当前点位/涨跌 + 年化收益率表；不参与三票分档。
SSE_CSV = DATA / "sse_index_history.csv"
SSE_CODE = "sh000001"


def _sse_fetch(start: str, end: str) -> dict[str, float]:
    """腾讯 ifzq 日线。上证是价格指数，不存在复权问题。"""
    import requests
    import pb_snapshot as P

    resp = requests.get(P.TX_KLINE,
                        params={"param": f"{SSE_CODE},day,{start},{end},2000"},
                        headers={"User-Agent": P.UA}, timeout=20)
    blob = (resp.json().get("data") or {}).get(SSE_CODE) or {}
    out: dict[str, float] = {}
    for row in blob.get("day") or []:
        if len(row) >= 3:
            try:
                out[row[0]] = float(row[2])          # [date, open, close, high, low, vol]
            except (TypeError, ValueError):
                continue
    return out


def load_sse_close(target_last: str | None = None) -> dict[str, float]:
    """{日期: 收盘点位}。优先本地缓存，落后于最新交易日时增量补抓。"""
    cached: dict[str, float] = {}
    if SSE_CSV.exists():
        with SSE_CSV.open("r", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                d = (r.get("date") or "").strip()
                try:
                    v = float(r.get("close"))
                except (TypeError, ValueError):
                    continue
                if d:
                    cached[d] = v

    fresh: dict[str, float] = {}
    if not cached or (target_last and max(cached) < target_last):
        try:
            if cached:
                # 已有历史：只补最后一段（接口每次最多 2000 条）
                beg = (datetime.strptime(max(cached), "%Y-%m-%d")
                       - timedelta(days=10)).strftime("%Y-%m-%d")
                fresh.update(_sse_fetch(beg, today_cn()))
            else:
                # 首次：两段拼出 2016 年至今（单次拿不下十年）
                fresh.update(_sse_fetch("2016-08-01", "2019-01-31"))
                fresh.update(_sse_fetch("2018-09-01", today_cn()))
        except Exception as exc:                     # noqa: BLE001
            print(f"  [上证] 抓取失败（{type(exc).__name__}: {str(exc)[:80]}）", flush=True)

    # 只收「已收盘」的交易日。腾讯日线在盘中也带当天那根未完成 K 线；
    # 若把它写进 CSV，明天 max(cached) 已等于今天，增量判断 (max < target_last)
    # 就不再触发重抓，盘中价会被永久当成收盘价（12-22 14:42 就这么写进了 3602.75）。
    if fresh:
        if target_last:
            cutoff = target_last
        elif now_cn().time() >= MARKET_CLOSE:
            cutoff = today_cn()
        else:
            cutoff = (now_cn().date() - timedelta(days=1)).strftime("%Y-%m-%d")
        dropped = [d for d in fresh if d > cutoff]
        if dropped:
            fresh = {d: v for d, v in fresh.items() if d <= cutoff}
            print(f"  [上证] 丢弃未收盘交易日 {dropped}", flush=True)

    if fresh:
        cached.update(fresh)
        DATA.mkdir(parents=True, exist_ok=True)
        with SSE_CSV.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "close"])
            for d in sorted(cached):
                w.writerow([d, f"{cached[d]:.2f}"])
        print(f"  [上证] {SSE_CSV.name}：{min(cached)} ~ {max(cached)}（{len(cached)} 条）", flush=True)
    return cached


def build_sse_block(dates: list[str], close: dict[str, float]) -> dict:
    """把点位对齐到主序列，并算当日涨跌 + 分年度 / 分区间年化。"""
    if not close:
        return {}
    vals: list[float] = []
    last = None
    for d in dates:
        v = close.get(d)
        if v is None:
            v = last                                  # 停牌/缺日沿用前值，避免断点
        last = v
        vals.append(v if v is not None else 0.0)
    if not vals or not vals[-1]:
        return {}

    prev = next((v for v in reversed(vals[:-1]) if v), None)
    chg = (vals[-1] / prev - 1) if prev else None

    # 分年度：以上一年最后一个交易日收盘为基数
    years: dict[str, list[float]] = {}
    for d, v in zip(dates, vals):
        years.setdefault(d[:4], []).append(v)
    y_rows = []
    base = None
    for y in sorted(years):
        arr = years[y]
        s = base if base else arr[0]
        e = arr[-1]
        y_rows.append({
            "year": y,
            "start": round(s, 2),
            "end": round(e, 2),
            "chg": (e / s - 1) if s else 0.0,
            "days": len(arr),
            "partial": len(arr) < 200,                # 数据起点那一年，不满一个完整年度
            "ytd": y == dates[-1][:4],                # 今年：今年以来，尚未满一年
        })
        base = e

    # 分区间年化（CAGR）：从 now-N 年对应的交易日算起
    last_d = dates[-1]
    last_dt = datetime.strptime(last_d, "%Y-%m-%d")
    ranges = []
    for label, n in (("近 1 年", 1), ("近 3 年", 3), ("近 5 年", 5), ("近 10 年", 10)):
        beg_target = (last_dt - timedelta(days=int(365.25 * n))).strftime("%Y-%m-%d")
        i = next((k for k, d in enumerate(dates) if d >= beg_target), 0)
        s = vals[i - 1] if i > 0 else vals[0]
        span = (last_dt - datetime.strptime(dates[i], "%Y-%m-%d")).days / 365.25
        e = vals[-1]
        ranges.append({
            "label": label,
            "start": round(s, 2),
            "end": round(e, 2),
            "chg": (e / s - 1) if s else 0.0,
            "years": round(span, 2),
            "cagr": ((e / s) ** (1 / span) - 1) if (s and span > 0.2) else 0.0,
        })

    return {"values": [round(v, 2) for v in vals], "last": round(vals[-1], 2),
            "chg": chg, "date": last_d, "years": y_rows, "ranges": ranges}


def _last_cached_date() -> str | None:
    """本地三条序列的共同最新日期（PB ∩ 破净率 ∩ ERP，取交集末日）。

    只以加权PB 为准会有盲区：PB 已到今日、破净率还停在昨日时，会被判成
    「已是最新」而跳过抓取，页面 asOf 就只能停在昨天（12-04 就是这么丢的）。
    取交集后，任何一条序列缺口都会触发刷新。
    """
    sets: list[set[str]] = []
    for name in ("hs300_pb_history.csv", "all_a_below_history.csv", "hs300_erp_history.csv"):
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
    common = set.intersection(*sets)
    return max(common) if common else None


def fetch_calendar(P, days: int = 45) -> list[str]:
    """取最近 N 天的交易日列表（含当日，当日可能是未完成的盘中 bar）。"""
    beg = (now_cn().date() - timedelta(days=days)).strftime("%Y%m%d")
    try:
        return P.fetch_trading_calendar(beg)
    except Exception:
        return []


def wait_until_close_ready(cal: list[str]) -> bool:
    """在 17:50~18:00 的边界窗口等待到 18:00。返回是否真的等了。

    计划任务标称 18:00 触发，但系统时钟/调度可能提前几十秒触发，
    那样会判定「尚未到 18:00」而跳过当天，整整一天的数据就丢了。
    这里做一个最长 10 分钟的等待来消除竞态；其余时段不做等待。
    """
    if not cal:
        return False
    today = today_cn()
    if today not in cal:
        return False
    now = now_cn()
    if now.time() >= MARKET_CLOSE:
        return False
    wait = (datetime.combine(now.date(), MARKET_CLOSE) - now).total_seconds()
    if 0 < wait <= 600:
        print(f"  距 18:00 收盘口径还有 {wait:.0f} 秒，等待数据结算后再取数 …", flush=True)
        time.sleep(wait + 3)
        return True
    return False


def last_complete_trading_day(cal: list[str]) -> str | None:
    """最近一个「已完成」的交易日。

    18:00 之前当日 K 线尚未定稿（盘中半成品），必须剔除，否则会把盘中价
    当成收盘价写进历史序列，永久污染分位基准。
    """
    if not cal:
        return None
    today = today_cn()
    if cal[-1] == today and now_cn().time() < MARKET_CLOSE:
        cal = [d for d in cal if d < today]
    return cal[-1] if cal else None


def latest_trading_day(P) -> str | None:
    """兼容旧调用：返回最近一个已完成交易日。"""
    return last_complete_trading_day(fetch_calendar(P))


def _upsert_rows(path: Path, fieldnames: list[str], row: dict) -> None:
    """按 date 主键 upsert 一行；同日重复运行会覆盖，不会产生重复行。"""
    rows: dict[str, dict] = {}
    if path.exists():
        with path.open("r", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                d = (r.get("date") or "").strip()
                if d:
                    rows[d] = r
    rows[row["date"]] = row
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for d in sorted(rows):
            w.writerow({k: rows[d].get(k, "") for k in fieldnames})


def _window_pct(dates: list[str], vals: list[float], i: int, years: int) -> tuple[float, int]:
    """第 i 天在滚动窗口内的分位（口径与页面 JS 完全一致：不含当日，<= 计为低于）。"""
    beg = (datetime.strptime(dates[i], "%Y-%m-%d")
           - timedelta(days=365 * years)).strftime("%Y-%m-%d")
    cur = vals[i]
    n = le = 0
    for k in range(i):
        if dates[k] >= beg:
            n += 1
            if vals[k] <= cur:
                le += 1
    return (le / n * 100 if n else float("nan")), n


def compute_decision(P, dates: list[str], pb: list[float], below: list[float],
                     erp: list[float], tier_daily: list[int], i: int,
                     cap: float) -> dict:
    """按主口径 5 年窗口算出第 i 天的档位、票数与目标仓位。

    只看行情：不再产出「实际仓位 / 偏离 / 步长 / 动作」，个人仓位不进本页。
    规则与页面 JS 一一对应，改动时两边必须同步。
    """
    p_pb, n_pb = _window_pct(dates, pb, i, 5)
    p_below, _ = _window_pct(dates, below, i, 5)
    p_erp, _ = _window_pct(dates, erp, i, 5)

    tier = tier_daily[i]
    votes = sum([p_pb < P.VOTE_LINES["pb"],
                 p_below > P.VOTE_LINES["below"],
                 p_erp > P.VOTE_LINES["erp"]])

    lo, hi = P.TIER_POS[tier]
    if votes >= 3:
        table_target, vote_rule = hi, "3 票 → 该档上限"
    elif votes == 2:
        table_target, vote_rule = (lo + hi) / 2, "2 票 → 该档中值"
    elif votes == 1:
        table_target, vote_rule = lo, "1 票 → 该档下限"
    elif tier < 5:
        table_target, vote_rule = P.TIER_POS[tier + 1][0], "0 票 → 降一档取下限"
    else:
        table_target, vote_rule = lo, "0 票 → 已在最低档"

    target = min(table_target, cap)

    return {
        "date": dates[i],
        "pb": round(pb[i], 4),
        "below": round(below[i], 2),
        "erp": round(erp[i], 2),
        "pb_pctl_5y": round(p_pb, 1),
        "below_pctl_5y": round(p_below, 1),
        "erp_pctl_5y": round(p_erp, 1),
        "window_n": n_pb,
        "tier": tier,
        "label": P.RULES[tier - 1]["label"],
        "votes": votes,
        "vote_rule": vote_rule,
        "target": round(target, 1),
        "cap": cap,
    }


def _calendar_for_gaps(P=None, lookback_days: int = 420) -> list[str]:
    """补数用交易日历：先用 akshare 全历史，缺包/失败退回腾讯K线日历。

    为什么要退路：环境重置会把 akshare 清掉（12-08、12-22 两次）。补数一旦只能
    依赖 akshare，漏掉一天后就永远补不回来，页面卡在旧日期还报 [OK]。
    腾讯日历（fetch_trading_calendar）只依赖 requests，回看 420 天足够覆盖尾部空洞；
    更早的历史空洞在首次全量校准时已不存在。
    """
    try:
        import akshare as ak
        cal = [str(x) for x in ak.calendar_trade_date_hist_sina()["trade_date"].tolist()]
        return [d for d in cal if d <= today_cn()]
    except Exception as exc:                       # noqa: BLE001
        print(f"  [补数] akshare 交易日历不可用（{type(exc).__name__}: {str(exc)[:60]}），改走腾讯K线日历", flush=True)
    if P is None:
        import pb_snapshot as P
    beg = (now_cn().date() - timedelta(days=lookback_days)).strftime("%Y%m%d")
    cal = P.fetch_trading_calendar(beg)
    return [d for d in cal if d <= today_cn()]


def detect_gaps(P=None) -> list[str]:
    """检测三条序列相对交易日历的空洞（返回需补的交易日列表）。

    交易日来源：akshare 新浪日历优先，缺包时退回腾讯K线日历（非东财，
    封锁期间也能用）；18:00 前的当天视为盘中、不计入缺失
    （与 last_complete_trading_day 同口径）。
    """
    cal = _calendar_for_gaps(P)
    today = today_cn()
    if today in cal and now_cn().time() < MARKET_CLOSE:
        cal = [d for d in cal if d < today]
    cal = [d for d in cal if d <= today]

    files = ["hs300_pb_history.csv", "all_a_below_history.csv", "hs300_erp_history.csv"]
    sets = []
    for f in files:
        path = DATA / f
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8-sig") as fh:
            sets.append({r["date"] for r in csv.DictReader(fh)})
    start = max(min(x) for x in sets)
    relevant = [d for d in cal if d >= start]
    return [d for d in relevant if any(d not in x for x in sets)]


def backfill_gaps(P, missing: list[str]) -> int:
    """重建缺失日的 PB/ERP/破净率；只补缺失日，已有点一条不动。

    用中证成分股 + 腾讯快照拿当前股本，push2his K线 + 财报 BPS 回溯
    历史价格/净资产，重算后只 upsert 缺失的那几天。
    返回成功补入的天数。失败抛异常，由调用方捕获并次日重试。
    """
    if not missing:
        return 0
    print(f"  [补数] 检测到 {len(missing)} 个空洞：{missing[:5]}…", flush=True)
    # K线可用性探测：东财 push2his 或 腾讯 ifzq 任一通即可补数。
    # 腾讯K线已做降级（pb_snapshot._pick_kline_source），这里只需确认至少一路可用。
    src = P._pick_kline_source()
    if src == "tx":
        # 再快速确认腾讯K线真能取到目标日收盘价
        probe = P._tx_kline("sh600519", missing[0].replace("-", "")[:8])
        if not probe:
            print("  [补数] 腾讯K线探测失败，跳过补数，明日自动重试", flush=True)
            return 0
        print(f"  [补数] 使用腾讯K线（东财被封），目标日样本 {len(probe)} 条", flush=True)
    else:
        print("  [补数] 使用东财 push2his K线", flush=True)
    hs_stocks = P.fetch_hs300_tencent()
    hs_codes = {s.code for s in hs_stocks}
    years = max(1, (now_cn().date() - datetime.strptime(missing[0], "%Y-%m-%d").date()).days // 365 + 1)

    # --- 破净率：乐咕全历史（1 次请求，不依赖东财全A clist）---
    below_map = {}
    try:
        below_map = P.fetch_below_legulegu_series()
    except Exception as be:
        print(f"  [补数] 乐咕破净率全历史失败（{type(be).__name__}）", flush=True)

    # --- PB / ERP：用沪深300成分股 + K线 + 财报重建（只依赖 push2his，已探测通）---
    # 不再调 P.fetch(FS_ALL_A) —— 全A clist 是被封接口，且破净率已由乐咕提供。
    # 东财财务接口被封时：缺口全在近 90 天内才允许用「当前 PB/PE 推算」顶上
    # （财报一季度才更新，近期精度足够）；更早的缺口宁可不补、明天再试。
    today_d = now_cn().date()
    allow_proxy = all(
        (today_d - datetime.strptime(m, "%Y-%m-%d").date()).days <= 90
        for m in missing)
    rows = P.build_history(hs_stocks, years, verbose=True, allow_proxy=allow_proxy)
    pb_map = {r["date"]: r for r in rows}
    erp_map = {}
    try:
        _, er = P.build_extra_history(hs_stocks, hs_codes, years=years, verbose=True,
                                      allow_proxy=allow_proxy)
        erp_map = {r["date"]: r for r in er}
    except Exception as ee:
        print(f"  [补数] ERP 重建失败（{type(ee).__name__}: {str(ee)[:100]}）", flush=True)
    if P.fin_dead() and not allow_proxy:
        print("  [补数] 东财财务接口不可用且缺口超过 90 天，无法用推算口径，"
              "本次不补，明日自动重试", flush=True)

    n_done = 0
    for day in missing:
        r = pb_map.get(day)
        if not r:
            continue
        _upsert_rows(DATA / "hs300_pb_history.csv",
                     ["date", "weighted_pb", "n", "sum_mcap", "sum_equity"],
                     {"date": day, "weighted_pb": round(r["weighted_pb"], 6),
                      "n": r["n"], "sum_mcap": round(r["sum_mcap"], 2),
                      "sum_equity": round(r["sum_equity"], 2)})
        br = below_map.get(day)
        if br:
            _upsert_rows(DATA / "all_a_below_history.csv",
                         ["date", "below_pct", "n", "n_below"],
                         {"date": day, "below_pct": round(br["below_pct"], 4),
                          "n": br["n"], "n_below": br["n_below"]})
        er = erp_map.get(day)
        if er:
            _upsert_rows(DATA / "hs300_erp_history.csv",
                         ["date", "ey", "y10", "erp", "n", "pe"], er)
        n_done += 1
    print(f"  [补数] 完成 {n_done}/{len(missing)} 天", flush=True)
    return n_done


def _refresh(P, cal: list[str]) -> dict:
    """抓一次实时快照，并把结果增量写入三条历史序列。"""
    # 注意：不要为了提速把请求间隔压到 0.3s。
    # 沪深300 快照仍走东财（3 页，实测稳定）；破净率已改走乐咕（1 次请求），
    # 不再翻东财全A 60 页，从根上避开请求数风控。
    old_interval = getattr(P, "REQUEST_INTERVAL", 1.0)
    old_batch = getattr(P, "BATCH_INTERVAL", 1.5)
    P.REQUEST_INTERVAL = max(old_interval, 1.0)
    P.BATCH_INTERVAL = max(old_batch, 1.5)
    try:
        print("  拉取沪深300 快照（腾讯主源）+ 乐咕破净率 …", flush=True)
        # 腾讯为主源（0.05s/300只，无请求数风控）；失败降级东财 clist。
        try:
            hs_stocks = P.fetch_hs300_tencent()
        except Exception as te:
            print(f"  [降级] 腾讯取数失败（{type(te).__name__}: {str(te)[:100]}），改走东财 clist …", flush=True)
            hs_stocks = P.fetch(P.FS_HS300, "沪深300")
        tb = P.fetch_treasury()
        # 东财恢复时，顺手把此前用新浪/本地沿用顶替的 10Y 改回东财口径
        try:
            P.reconcile_y10_fallbacks()
        except Exception as rexc:                       # noqa: BLE001
            print(f"  [国债校正] 跳过（{type(rexc).__name__}: {str(rexc)[:60]}）", flush=True)
        hs_c = P.compute(hs_stocks, "沪深300")
        # 破净率：优先腾讯批量自算（全A 实时快照，当天即可得，不受乐咕「次日更新」限制）；
        # 腾讯失败时才降级乐咕（乐咕须已更新到目标交易日，否则抛错拒绝写旧数据）。
        _target = last_complete_trading_day(cal) or tb["date"]
        try:
            all_c = P.fetch_below_tencent()
        except Exception as bte:
            print(f"  [降级] 腾讯破净率失败（{type(bte).__name__}: {str(bte)[:80]}），改用乐咕 …", flush=True)
            all_c = P.fetch_below_legulegu(_target)
        ttm = P.compute_erp_ttm(hs_stocks)
        ey = ttm["ey"] if ttm else hs_c["earnings_yield"]
    finally:
        P.REQUEST_INTERVAL = old_interval
        P.BATCH_INTERVAL = old_batch

    day = last_complete_trading_day(cal) or tb["date"]
    today = today_cn()
    intraday = day != today

    if intraday:
        # 当前快照对应的是「今天盘中」，而序列里最后一个完整交易日是 day。
        # 两者不是同一根 K 线，绝不能把盘中价写到 day 那行去覆盖收盘价。
        # 这里只把盘中值作为「试算读数」返回，不碰历史序列。
        print(f"  [注意] 当前是 {today} 盘中（{now_cn().strftime('%H:%M')}），"
              f"快照不写入历史序列（最近完整交易日为 {day}）")
    else:
        # 口径提示：历史序列是「回溯法」（BPS 45 天滞后），快照是东财实时 PB，
        # 同一日两者可能有零点几个点差异。差异偏大时提示，便于判断是否需重建序列。
        old_pb = None
        try:
            for r in P.load_history():
                if r["date"] == day:
                    old_pb = r["weighted_pb"]
                    break
        except Exception:
            pass
        if old_pb:
            diff = (hs_c["weighted_pb"] - old_pb) / old_pb * 100
            if abs(diff) >= 0.5:
                print(f"  [提示] {day} 快照 PB={hs_c['weighted_pb']:.4f} 与序列回溯值 "
                      f"{old_pb:.4f} 相差 {diff:+.2f}%（两种口径），已用快照值覆盖")

        _upsert_rows(
            DATA / "hs300_pb_history.csv",
            ["date", "weighted_pb", "n", "sum_mcap", "sum_equity"],
            {"date": day, "weighted_pb": round(hs_c["weighted_pb"], 6),
             "n": hs_c["valid"], "sum_mcap": round(hs_c["sum_mcap"], 2),
             "sum_equity": round(hs_c["sum_equity"], 2)},
        )
        _upsert_rows(
            DATA / "all_a_below_history.csv",
            ["date", "below_pct", "n", "n_below"],
            {"date": day, "below_pct": round(all_c["below_pct"], 4),
             "n": all_c["valid"], "n_below": all_c["below_count"]},
        )
        _upsert_rows(
            DATA / "hs300_erp_history.csv",
            ["date", "ey", "y10", "erp", "n", "pe"],
            {"date": day, "ey": round(ey, 4), "y10": round(tb["y10"], 4),
             "erp": round(ey - tb["y10"], 4),
             "n": (ttm.get("n", 0) if ttm else 0),
             "pe": round(ttm["pe"], 4) if ttm else round(hs_c["integral_pe"], 4)},
        )
        if tb.get("src") not in (None, "eastmoney"):
            # 记下来，等东财恢复后由 reconcile_y10_fallbacks 校正回主源口径
            P.mark_y10_fallback(day, tb["src"])
            print(f"  [国债] {day} 的 10Y 来自备用源「{tb['src']}」，已登记待校正", flush=True)
        print(f"  已写入序列：{day}  PB={hs_c['weighted_pb']:.4f}  "
              f"破净率={all_c['below_pct']:.2f}%  ERP={ey - tb['y10']:.2f}%")

    return {"pb": round(hs_c["weighted_pb"], 4),
            "below": round(all_c["below_pct"], 2),
            "erp": round(ey - tb["y10"], 2),
            "ey": round(ey, 2), "y10": tb["y10"],
            "intraday": intraday,
            "src": (f"盘中快照 {today} {now_cn().strftime('%H:%M')}（未入库）"
                    if intraday else f"实时刷新 {day}"),
            "date": day if not intraday else today}


def _weekday_lag_since(d: str) -> int:
    """序列末日距今天过了几个工作日（日历不可用时的兜底估算）。"""
    try:
        start = datetime.strptime(d, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return 0
    today = now_cn().date()
    n = 0
    cur = start + timedelta(days=1)
    while cur <= today:
        if cur.weekday() < 5:
            n += 1
        cur = cur + timedelta(days=1)
    return n


def _stale_banner(P, last_date: str, cal: list[str]) -> dict | None:
    """数据落后提示（写入 payload.stale）。落后返回 {message}，正常返回 None。

    判定口径与 refresh_job 的一致：序列末日 vs 最近完整交易日；
    日历拿不到时退回工作日估算（阈值 3 天，给节假日留余量）。
    """
    try:
        if not cal:
            cal = fetch_calendar(P)
        target = last_complete_trading_day(cal)
    except Exception:                                    # noqa: BLE001
        target = None
    if target and last_date < target:
        return {"message": f"数据停留在 {last_date}，落后最新交易日 {target}"}
    if not target:
        lag = _weekday_lag_since(last_date)
        if lag >= 3:
            return {"message": f"数据停留在 {last_date}（约落后 {lag} 个工作日，日历不可用仅估算）"}
    return None


def build_payload(live: bool = False, auto: bool = False) -> dict:
    import pb_snapshot as P

    fresh = None
    do_live = live
    cal: list[str] = []
    if auto:
        cal = fetch_calendar(P)
        ltd = last_complete_trading_day(cal)
        cached = _last_cached_date()
        if ltd and (cached is None or ltd > cached):
            print(f"检测到新交易日 {ltd}（本地止于 {cached}），开始刷新 …")
            do_live = True
        elif not ltd:
            print("无法获取交易日历，跳过抓取（可能是网络问题）")
            do_live = False
        else:
            # 边界窗口：若正卡在 18:00 前几分钟，等到 18:00 再重判一次，
            # 避免计划任务提前几十秒触发导致当天整天缺失
            if wait_until_close_ready(cal):
                ltd = last_complete_trading_day(cal)
                if ltd and (cached is None or ltd > cached):
                    print(f"检测到新交易日 {ltd}（本地止于 {cached}），开始刷新 …")
                    do_live = True
            if not do_live:
                today = today_cn()
                hint = ""
                if cached and today > cached:
                    hint = f"（今日 {today} 的数据将于 18:00 后纳入）"
                print(f"本地序列已是最新交易日 {cached}，跳过抓取，直接出图{hint}")

    if do_live:
        if not cal:
            cal = fetch_calendar(P)
        fresh = _refresh(P, cal)

    pb_map = {r["date"]: r["weighted_pb"] for r in P.load_history()}
    below_map = load_csv_map(DATA / "all_a_below_history.csv", "below_pct")
    erp_map = load_csv_map(DATA / "hs300_erp_history.csv", "erp")
    y10_map = load_csv_map(DATA / "hs300_erp_history.csv", "y10")
    ey_map = load_csv_map(DATA / "hs300_erp_history.csv", "ey")

    # 三条序列取交集，保证索引对齐
    dates = sorted(set(pb_map) & set(below_map) & set(erp_map))
    if not dates:
        raise SystemExit("历史序列为空，请先运行 pb_snapshot.py 生成序列")

    payload = {
        "generated": now_cn().strftime("%Y-%m-%d %H:%M"),
        "asOf": dates[-1],
        "dates": dates,
        "pb": [round(pb_map[d], 4) for d in dates],
        "below": [round(below_map[d], 2) for d in dates],
        "erp": [round(erp_map[d], 2) for d in dates],
        # 格雷厄姆指数 = 盈利收益率 ÷ 10 年期国债收益率（派生指标，不参与投票）
        "graham": [round(ey_map[d] / y10_map[d], 3)
                   for d in dates if y10_map.get(d)],
        "rules": P.RULES,
        "windows": list(P.WINDOWS),
        "voteLines": P.VOTE_LINES,
        "proxyLines": P.PROXY_LINES,
        "tierPos": {str(k): v for k, v in P.TIER_POS.items()},
    }

    # 上证指数（走势图 / 点位 / 年化表，只展示，不投票）
    sse_block = build_sse_block(dates, load_sse_close(dates[-1]))
    if sse_block:
        payload["sse"] = sse_block

    # 当日读数：优先 live 快照，其次最近一次记录，最后退回序列末值
    latest = {
        "pb": payload["pb"][-1],
        "below": payload["below"][-1],
        "erp": payload["erp"][-1],
        "ey": ey_map.get(dates[-1]),
        "y10": y10_map.get(dates[-1]),
        "src": "序列末值",
        "date": dates[-1],
    }

    if fresh:
        latest.update(fresh)
    else:
        recs = P.load_readings()
        if recs:
            r = recs[-1]
            # 只用在记录日期 >= 序列末日时覆盖；陈旧的 readings.jsonl 不应把
            # 已更新到最新交易日的序列读数回退到旧值（如补数后序列到 11/30、
            # readings 仍停在 11/29 的情况）。
            if r.get("date", "") >= latest["date"]:
                latest.update({
                    "pb": r.get("pb", latest["pb"]),
                    "below": r.get("below", latest["below"]),
                    "erp": r.get("erp", latest["erp"]),
                    "src": f"记录 {r['date']}",
                    "date": r["date"],
                })

    payload["latest"] = latest

    # 逐日档位只用于判定「今天」这一档，不再整条对外暴露
    daily = build_tier_daily(P, dates, payload["pb"])

    i_last = len(dates) - 1
    dec = compute_decision(P, dates, payload["pb"], payload["below"], payload["erp"],
                           daily, i_last, cap=75.0)
    print(f"  今日研判：{dec['date']} 档位={dec['label']} "
          f"票数={dec['votes']}/3 目标={dec['target']}%")
    payload["today"] = dec
    # 历史档位变化：只输出切换点，不输出逐日档位（体积小、前端直接画）
    payload["tierHistory"] = compress_tier_history(P, dates, payload["pb"], daily)

    # 附加信息：样本量、分位参考线
    payload["meta"] = {
        "pbN": len(payload["pb"]),
        "range": f"{dates[0]} ~ {dates[-1]}",
    }

    # 浏览器端实时取数所需的代码清单。
    # 为什么嵌进页面而不是让前端另取：全A 代码表来自 akshare（本地缓存），
    # 浏览器拿不到；不内嵌的话「破净率」这项就没法实时算。
    # 格式用逗号拼接的紧凑字符串（比 JSON 数组省 11KB）。
    try:
        hs_codes = [x.strip() for x in (DATA / "hs300_codes.txt").read_text(encoding="utf-8").splitlines() if x.strip()]
        a_codes = [x.strip() for x in (DATA / "a_codes.txt").read_text(encoding="utf-8").splitlines() if x.strip()]
        if len(hs_codes) >= 250 and len(a_codes) > 4000:
            payload["codes"] = {"hs300": ",".join(hs_codes), "allA": ",".join(a_codes)}
        else:
            print(f"  [提示] 代码清单异常（hs300={len(hs_codes)} allA={len(a_codes)}），实时层将不启用")
    except OSError as ce:
        print(f"  [提示] 代码清单读取失败（{ce}），实时层将不启用")

    # 数据新鲜度：构建时就判定是否落后，写进 payload 供页面顶部红字横幅。
    # 为什么在构建时算而不是 JS 端算：浏览器里没有交易日历，
    # 而这里能同时拿到「序列末日」和「最近完整交易日」。
    payload["stale"] = _stale_banner(P, dates[-1], cal)
    return payload


def _tier_of(pct: float, rules: list[dict]) -> int:
    for r in rules:
        b = r["pctl"]
        lo, hi = b["lo"], b["hi"]
        ok = True
        if lo is not None and (pct < lo or (pct == lo and not b["lo_inc"])):
            ok = False
        if hi is not None and (pct > hi or (pct == hi and not b["hi_inc"])):
            ok = False
        if ok:
            return r["id"]
    return 3


def build_tier_daily(P, dates: list[str], pb_vals: list[float]) -> list[int]:
    """逐日算 5 年窗口分位并定档（滑窗 O(n·w)，2434×1211 约 3M 次比较）。"""
    years = 5
    out: list[int] = []
    j0 = 0
    n = len(dates)
    for i in range(n):
        beg = (datetime.strptime(dates[i], "%Y-%m-%d") - timedelta(days=365 * years)).strftime("%Y-%m-%d")
        while j0 < i and dates[j0] < beg:
            j0 += 1
        if i - j0 < 20:                 # 窗口样本太少，用中性占位
            out.append(3)
            continue
        cur = pb_vals[i]
        le = sum(1 for k in range(j0, i) if pb_vals[k] <= cur)
        out.append(_tier_of(le / (i - j0) * 100, P.RULES))
    return out


def compress_tier_history(P, dates: list[str], pb_vals: list[float],
                          daily: list[int]) -> list[dict]:
    """把逐日档位压成切换点，并记录每段持续交易日数。

    滚动分位在档界附近会来回抖动（PB 1.54 与 1.55 之间就会换档），所以每段
    都带 days，前端据此区分「实质切换」与「边界抖动」。
    """
    segs: list[dict] = []
    start = 0
    for i in range(1, len(daily) + 1):
        if i == len(daily) or daily[i] != daily[start]:
            segs.append({
                "date": dates[start],
                "end": dates[i - 1],
                "tier": daily[start],
                "label": P.RULES[daily[start] - 1]["label"],
                "pb": round(pb_vals[start], 4),
                "days": i - start,
            })
            start = i
    return segs


# ---------------------------------------------------------------- 主流程
def write_dashboard(payload: dict, out: str | Path | None = None) -> Path:
    """把 payload 写进自包含 HTML。

    TEMPLATE 在模块末尾才定义，但函数体运行时才解析全局名，因此这里引用没问题。
    refresh_job 每日收尾就是调它，别再只调 build_payload（那样页面不会落盘）。
    """
    target = Path(out) if out else (ROOT / "择时-评估体系(权益).html")
    html = TEMPLATE.replace("__DATA__", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    # 把浏览器端实时取数层内联进去（不引外部文件，双击 HTML 也能用）
    live_js = (ROOT / "scripts" / "live.js").read_text(encoding="utf-8")
    html = html.replace("__LIVE_JS__", live_js)
    target.write_text(html, encoding="utf-8")
    _write_cloud_json(payload)
    _write_version_file(payload)
    return target


def _write_version_file(payload: dict) -> Path:
    """输出版本标记 version.json：页面靠它自检线上有没有更新的构建。

    页面侧逻辑见 TEMPLATE 里的 checkVersion()。这个文件很小，改动频繁
    （每次构建都会变），适合做「线上是不是最新版」的探针。
    """
    out = {
        "generated": payload.get("generated"),
        "asOf": payload.get("asOf"),
    }
    path = ROOT / "version.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def _write_cloud_json(payload: dict) -> Path:
    """输出云端兜底用的 data.json（L2 层）。

    页面在实时取数失败时会拉这个文件，取不到当天数据才回落到内嵌的静态值。
    内容刻意做得很小：只要当天三项读数 + 上证指数 + 生成时间。
    """
    latest = payload.get("latest") or {}
    sse = payload.get("sse") or {}
    out = {
        "date": latest.get("date") or payload.get("asOf"),
        "generated": payload.get("generated"),
        "pb": latest.get("pb"),
        "below": latest.get("below"),
        "erp": latest.get("erp"),
        "ey": latest.get("ey"),
        "y10": latest.get("y10"),
        "src": latest.get("src"),
        "sse": {"last": sse.get("last"), "chg": sse.get("chg")} if sse.get("last") else None,
    }
    path = ROOT / "data.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 A 股估值看板 HTML")
    ap.add_argument("--live", action="store_true", help="强制实时拉取一次快照")
    ap.add_argument("--auto", action="store_true",
                    help="先比对最新交易日，只有数据过期才抓取（推荐日常使用）")
    ap.add_argument("-o", "--output", default=str(ROOT / "择时-评估体系(权益).html"))
    args = ap.parse_args()

    payload = build_payload(live=args.live, auto=args.auto)
    out = write_dashboard(payload, args.output)
    size_kb = out.stat().st_size / 1024
    print(f"已生成 {out}")
    print(f"  数据区间 {payload['meta']['range']}，{payload['meta']['pbN']} 个交易日")
    print(f"  当日读数 PB={payload['latest']['pb']} 破净率={payload['latest']['below']}% "
          f"ERP={payload['latest']['erp']}%（来源：{payload['latest']['src']}）")
    print(f"  文件大小 {size_kb:.0f} KB，双击即可打开")


TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>权益配置-三票分档制</title>
<style>
:root{
  /* 孔雀绿深色系 */
  --bg:#042b28; --bg2:#06352f;
  /* 卡片不再用实心浅绿，而是叠加在背景之上的半透明青绿薄纱 */
  --veil:rgba(126,224,206,.055);
  --veil2:rgba(126,224,206,.018);
  --sink:rgba(0,0,0,.16);      /* 内嵌小框统一色阶 */
  --sink2:rgba(0,0,0,.22);     /* 表头 / 更深的内嵌 */
  --line:rgba(126,224,206,.13); --line2:rgba(126,224,206,.065);
  --tx:#e8f6f2; --tx2:#aed6cd; --tx3:#8cb8ad;
  --peacock:#2dd4bf; --peacock-d:#14b8a6; --peacock-l:#5eead4;
  --accent:#2dd4bf; --accent-bg:rgba(45,212,191,.10);
  --ok:#5eead4; --no:#ff8a80; --red:#ff6b6b;
  --t1:#17c3a2; --t2:#63cf7e; --t3:#f2c231; --t4:#ff8f8f; --t5:#bf2126;
  /* 宋体 */
  --song:"Songti SC","STSong","SimSun","NSimSun","宋体",serif;
  --mono:"Songti SC","STSong","SimSun","NSimSun",serif;
}
*{box-sizing:border-box;margin:0;padding:0}
body{
  background:
    radial-gradient(1200px 620px at 10% -10%, #083f39 0%, transparent 64%),
    radial-gradient(950px 520px at 100% -4%, #07473f 0%, transparent 58%),
    var(--bg);
  background-attachment:fixed;
  color:var(--tx);
  font-family:var(--song);
  font-size:15.5px; line-height:1.68; padding:22px 16px 52px;
  -webkit-font-smoothing:antialiased;
  font-variant-numeric:tabular-nums;
}
.wrap{max-width:1080px;margin:0 auto}

/* ---------- 头部 ---------- */
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;
  padding-bottom:14px;border-bottom:2px solid var(--peacock);margin-bottom:18px}
h1{font-size:23px;font-weight:700;letter-spacing:1.5px;color:var(--tx);
  text-shadow:0 0 22px rgba(45,212,191,.35)}
.sub{color:var(--tx2);font-size:14px;font-family:var(--song)}
.sub b{color:var(--peacock-l);font-weight:700}

/* ---------- 卡片 ---------- */
.card{background:linear-gradient(180deg,var(--veil) 0%,var(--veil2) 100%);
  border:1px solid var(--line);border-radius:10px;
  padding:16px 18px;margin-bottom:14px;
  box-shadow:0 1px 2px rgba(0,0,0,.18)}
.card-h{display:flex;align-items:center;gap:8px;margin-bottom:12px}
.card-h h2{font-size:15px;font-weight:700;letter-spacing:1.2px;color:var(--peacock-l)}
.badge{font-size:12px;font-weight:700;padding:2px 8px;border-radius:4px;
  background:rgba(45,212,191,.14);color:var(--peacock-l);
  border:1px solid rgba(45,212,191,.28);font-family:var(--song)}
.hint{font-size:13px;color:var(--tx3);margin-top:6px;line-height:1.7}

/* ---------- 顶部三数 ---------- */
.hero{display:grid;grid-template-columns:1fr;gap:12px;margin-bottom:14px}
@media(max-width:760px){.hero{grid-template-columns:1fr}}
.hero .box{background:linear-gradient(160deg,var(--veil) 0%,var(--veil2) 100%);
  border:1px solid var(--line);border-radius:10px;
  padding:16px 18px;position:relative;overflow:hidden;
  box-shadow:0 1px 2px rgba(0,0,0,.18)}
/* 主卡：填充色整块做高斯模糊（边缘自然晕散），外圈再叠一层同色柔光——
   这样边界是渐变过渡，没有可辨认的实线，视觉上"轮廓被柔化掉了" */
.hero .box.main{
  overflow:visible;                  /* 父级 overflow:hidden 会把柔边裁成硬边 */
  background:transparent;            /* 实体填充交给 ::before 的模糊层 */
  border:none;
  border-radius:22px;
  box-shadow:
    0 0 34px -6px rgba(107,195,209,.26),
    0 0 90px -28px rgba(107,195,209,.50),
    0 20px 46px -24px rgba(0,0,0,.75)}
.hero .box.main::before{
  content:'';position:absolute;inset:0;border-radius:22px;z-index:-1;pointer-events:none;
  background:
    radial-gradient(540px 320px at 4% -24%,rgba(107,195,209,.30) 0%,rgba(107,195,209,.07) 48%,transparent 74%),
    linear-gradient(158deg,#134c57 0%,#0a323d 54%,#06222e 100%);
  filter:blur(11px)}
.hero .box.main .k{color:#f2fbff;font-size:15.5px;font-weight:800;letter-spacing:1.3px}
.hero .box.main .meta{color:#eaf7fb;font-size:15px;font-weight:600}
.k{font-size:13px;color:var(--tx2);font-weight:600;letter-spacing:1px;margin-bottom:4px}
.v{font-family:var(--song);font-weight:700;line-height:1.15}
.v.big{font-size:50px;letter-spacing:-.5px;color:#ff5252;font-weight:900;
  text-shadow:0 0 22px rgba(255,82,82,.32)}
.v.big small{color:#ff5252 !important;font-weight:900;font-size:19px}
.v.mid{font-size:34px;letter-spacing:0;color:var(--tx)}
.v small{font-size:17px;font-weight:600;color:var(--tx2);margin-left:2px}
.meta{font-size:13px;color:var(--tx3);margin-top:6px}
.tier-chip{display:inline-block;font-size:13px;font-weight:700;padding:2px 9px;
  border-radius:4px;color:#04231f;margin-bottom:6px;letter-spacing:.5px}

/* ---------- 历史日期查询 ---------- */
.datebar{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap}
.dsel{display:flex;flex-direction:column;gap:4px}
.dsel label{font-size:12px;color:var(--tx3);font-weight:600;letter-spacing:.5px}
.dsel select{font-family:var(--song);font-size:16px;font-weight:700;color:var(--peacock-l);
  background:var(--sink2);border:1px solid var(--line);border-radius:6px;
  padding:7px 10px;cursor:pointer;min-width:88px;letter-spacing:.5px}
.dsel select:hover{border-color:rgba(45,212,191,.45)}
.dsel select:focus{outline:2px solid var(--peacock);outline-offset:-1px;border-color:var(--peacock)}
.dsel option{background:#06332e;color:var(--tx)}
.datebar button{font-family:var(--song);font-size:13.5px;font-weight:700;padding:9px 16px;
  border-radius:6px;cursor:pointer;border:1px solid var(--line);background:var(--sink);
  color:var(--tx2);transition:.15s;letter-spacing:.5px}
.datebar button:hover{border-color:var(--peacock);color:var(--peacock-l)}
.datebar button.primary{background:var(--peacock);border-color:var(--peacock);color:#04231f}
.datebar button.primary:hover{background:var(--peacock-l);border-color:var(--peacock-l)}
.dmsg{font-size:13px;margin-top:10px;line-height:1.6;min-height:1px;color:var(--tx2)}
.dmsg .ok{color:var(--peacock-l);font-weight:700}
.dmsg .warn{color:var(--t3);font-weight:700}
.dmsg .err{color:var(--no);font-weight:700}
.dmsg b{color:#ff5252;font-weight:800;font-size:15px}

/* ---------- 输入 ---------- */
.inputs{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
@media(max-width:760px){.inputs{grid-template-columns:repeat(2,1fr)}}
.field label{display:block;font-size:13px;color:var(--tx2);font-weight:600;
  margin-bottom:4px;letter-spacing:.4px}
.field input{width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:6px;
  font-family:var(--song);font-size:17.5px;font-weight:800;color:var(--red);
  background:var(--sink2);letter-spacing:-.2px}
.field input:focus{outline:2px solid var(--peacock);outline-offset:-1px;
  border-color:var(--peacock);background:rgba(45,212,191,.09)}
.field .u{font-size:12.5px;color:var(--tx3);font-weight:400}
/* 读数：三项为数据快照，不可手动调整 */
.field input[readonly]{color:var(--peacock-l)!important;background:rgba(0,0,0,.30)!important;
  border-style:dashed;cursor:default;font-weight:700}
.field input[readonly]:focus{outline:none;border-color:var(--line)}

/* ---------- 表 ---------- */
table{width:100%;border-collapse:collapse;font-size:14.5px}
th{text-align:left;font-size:12.5px;font-weight:700;color:var(--tx3);letter-spacing:.8px;
  padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:8px;border-bottom:1px solid var(--line2);font-family:var(--song);font-size:14px}
td.lbl{font-family:var(--song);font-size:14.5px;font-weight:600}
tr:last-child td{border-bottom:none}
/* 当前档行：整行文字统一黑色，背景由 JS 填该档亮色 */
tr.cur td{color:#0c1a17 !important;font-weight:700;border-bottom-color:rgba(0,0,0,.16)}
/* 当前选中行内的所有符号（– / % / 数字 / 档位名）统一黑色 */
.rule-tbl tbody tr.cur td,
.rule-tbl tbody tr.cur td .pos,
.rule-tbl tbody tr.cur td .arrow,
.rule-tbl tbody tr.cur td span,
.rule-tbl tbody tr.cur td b{color:#0c1a17 !important}
#tblWin tbody tr.cur td,
#tblWin tbody tr.cur td .lbl,
#tblWin tbody tr.cur td span{color:#0c1a17 !important}
.num{text-align:right}
/* 三张数据表的数字与 % 统一放大一档 */
#tblWin td.num{font-size:16.5px;font-weight:500;letter-spacing:-.2px}
/* 分位窗口表：只有当前挡位（主口径）该行加粗，其余行常规 */
#tblWin tbody tr{font-weight:500}
#tblWin tbody tr td{font-weight:500}
#tblWin tbody tr td.lbl{font-weight:500}
#tblWin tbody tr.cur td,
#tblWin tbody tr.cur td.lbl,
#tblWin tbody tr.cur td.num{font-weight:700}
.seg-tbl td.num{font-size:15.5px;font-weight:700;letter-spacing:-.2px}
.rule-tbl td.num{font-size:16.5px;letter-spacing:-.2px}

/* ---------- 历史档位变化 ---------- */
.seg-tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.seg-tools button{font-family:var(--song);font-size:12.5px;font-weight:700;letter-spacing:.4px;
  padding:4px 12px;border-radius:6px;cursor:pointer;border:1px solid var(--line);
  background:var(--sink);color:var(--tx2);transition:.15s}
.seg-tools button:hover{border-color:var(--peacock);color:var(--peacock-l)}
.seg-tools button.on{background:rgba(45,212,191,.16);border-color:var(--peacock);color:var(--peacock-l)}
.seg-count{font-size:12.5px;color:var(--tx3)}
#segNow{font-size:13.5px;color:var(--tx2);margin-left:auto}
#segNow b{color:var(--peacock-l);font-size:15px;letter-spacing:-.2px}
.scroll{max-height:330px;overflow-y:auto;border:1px solid var(--line);border-radius:8px;background:var(--sink)}
.scroll::-webkit-scrollbar{width:8px}
.scroll::-webkit-scrollbar-thumb{background:rgba(45,212,191,.35);border-radius:4px}
.seg-tbl{font-size:14px}
.seg-tbl th{position:sticky;top:0;background:#062f2b;z-index:1}
.seg-tbl td{padding:7px 9px;font-size:13.5px}
.seg-tbl tbody tr:hover{background:rgba(45,212,191,.07)}
.seg-tbl tbody tr.cur{background:rgba(45,212,191,.15)}
.seg-tbl .dur{color:var(--tx3);font-size:12.5px}
.seg-tbl .long{font-weight:700;color:var(--peacock-l)}
.chip-sm{display:inline-block;font-size:12px;font-weight:700;padding:1.5px 7px;
  border-radius:3px;white-space:nowrap}
.seg-dir{font-size:12px;font-weight:700;white-space:nowrap}
.seg-dir.cheap{color:var(--ok)}
.seg-dir.rich{color:var(--no)}
.seg-dir.flat{color:var(--tx3);font-weight:600}
.seg-dist{margin-top:14px}
.seg-dist-bar{display:flex;height:9px;border-radius:5px;overflow:hidden;
  background:rgba(0,0,0,.25);gap:1px}
.seg-dist-bar span{display:block;height:100%}
.seg-dist-legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:9px;
  font-size:12.5px;color:var(--tx2)}
.seg-lg{display:inline-flex;align-items:center;gap:5px}
.seg-lg i{width:8px;height:8px;border-radius:2px;display:inline-block}
.seg-lg b{color:var(--tx);font-weight:800}
.seg-lg em{color:var(--tx3);font-style:normal;font-size:12px}

/* ---------- 上证指数 ---------- */
#sseCard .mini-t{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;cursor:pointer}
#sseCard .mini-t .now{font-size:27px;color:var(--tx)}
#sseCard .mini-t .chg{font-size:19px;font-weight:800;letter-spacing:-.2px}
#sseCard .mini-t .dt{font-size:13px;color:var(--tx3);font-weight:600;letter-spacing:.5px}
#chartSse{height:auto;cursor:crosshair;user-select:none}
/* 年化 / 阶段收益率：默认折叠，点标题展开 */
.sse-fold-h{display:flex;align-items:center;gap:8px;width:100%;margin-top:14px;
  background:rgba(63,127,208,.10);border:1px solid rgba(63,127,208,.48);border-radius:7px;
  color:#a8c8f0;font-family:var(--song);font-size:14px;font-weight:700;letter-spacing:.6px;
  padding:8px 11px;cursor:pointer;text-align:left}
.sse-fold-h:hover{background:rgba(63,127,208,.17);border-color:rgba(63,127,208,.7)}
.sse-fold-h .arw{display:inline-block;font-size:12px;color:#7fa8e0;
  transition:transform .18s ease;transform-origin:50% 50%}
.sse-fold-h[aria-expanded="true"] .arw{transform:rotate(90deg)}
.sse-fold-h .sub{margin-left:auto;font-weight:500;font-size:12.5px;letter-spacing:0;color:var(--tx3)}
.sse-fold-body{margin-top:10px}
/* 年化收益率表：字号/线宽沿用全表，线条改深蓝；表格可选可复制 */
.sse-tbl{user-select:text;margin-top:2px}
.sse-tbl th{border-bottom:1.5px solid #3f7fd0;color:#a8c8f0}
.sse-tbl td{border-bottom:1px solid rgba(63,127,208,.62)}
.sse-tbl tbody tr.range td{border-top:1.5px solid #3f7fd0;font-weight:700;background:rgba(63,127,208,.12)}
.sse-tbl tbody tr.range:first-child td{border-top:none}
.sse-tbl tbody tr:hover td{background:rgba(74,143,224,.09)}
.sse-tbl .up{color:var(--red)}
.sse-tbl .down{color:#63cf7e}
.sse-tbl .muted{color:var(--tx3);font-size:12px}

/* ---------- 五档规则表（美化版） ---------- */
.rule-tbl{border:1px solid var(--line);border-radius:8px;overflow:hidden}
.rule-tbl thead th{background:var(--sink2);color:var(--tx2);font-size:12.5px;
  letter-spacing:1px;padding:9px 10px;border-bottom:1.5px solid var(--line)}
.rule-tbl td{padding:9px 10px;border-bottom:1px solid var(--line2);vertical-align:middle}
.rule-tbl tbody tr:nth-child(even){background:rgba(126,224,206,.022)}
.rule-tbl tbody tr:last-child td{border-bottom:none}
.rule-tbl tbody tr:hover{background:rgba(45,212,191,.07)}
.rule-tbl tbody tr.cur{box-shadow:inset 0 0 0 1px rgba(0,0,0,.18)}
.rule-tbl tbody tr.cur td{font-weight:700}
.rule-tbl .tier-cell{white-space:nowrap}
.rule-tbl .dot{display:inline-block;width:9px;height:9px;border-radius:2px;
  margin-right:7px;vertical-align:middle;box-shadow:0 0 7px currentColor}
.rule-tbl .pos{font-weight:800;color:var(--peacock-l);font-size:15px}
.rule-tbl .arrow{color:var(--tx3);margin:0 3px;font-weight:400}
.cur-tag{display:inline-block;font-size:11px;font-weight:800;padding:0 6px;
  border-radius:3px;background:rgba(0,0,0,.13);color:#000;border:1px solid rgba(0,0,0,.42);
  margin-left:7px;vertical-align:1px}

/* ---------- 票卡 ---------- */
.votes{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
@media(max-width:760px){.votes{grid-template-columns:1fr}}
.vote{border:1px solid var(--line);border-radius:8px;padding:12px 14px;
  background:var(--sink)}
.vote.on{border-color:rgba(94,234,212,.42);background:rgba(45,212,191,.10)}
.vote.off{border-color:rgba(255,138,128,.32);background:rgba(255,107,107,.07)}
.vote .vt{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.vote .vn{font-size:14px;font-weight:700;letter-spacing:.5px}
.vote .vm{font-family:var(--song);font-size:21px;font-weight:700;letter-spacing:-.3px}
.vote .vsrc{font-size:12px;color:var(--tx3);margin-top:4px;font-family:var(--song)}
.pill{font-size:11.5px;font-weight:700;padding:1px 6px;border-radius:3px}
.pill.seq{background:rgba(45,212,191,.18);color:var(--peacock-l)}
.pill.man{background:rgba(125,211,252,.16);color:#7dd3fc}
.pill.proxy{background:rgba(242,194,49,.16);color:#f2c231}

/* ---------- 图表 ---------- */
.chart{width:100%;height:auto;display:block}
.ruler{margin-top:56px}
.ruler-bar{position:relative;height:44px;border-radius:6px;overflow:hidden;display:flex;
  box-shadow:0 0 0 1px rgba(0,0,0,.35) inset}
.ruler-seg{height:100%;position:relative}
.ruler-lbl{position:absolute;top:50%;transform:translateY(-50%);font-size:14.5px;
  font-weight:800;white-space:nowrap;left:50%;margin-left:-50%;width:100%;text-align:center;
  font-family:var(--song);letter-spacing:.5px}
.ruler-mark{position:absolute;top:-4px;width:2px;height:34px;background:var(--tx);z-index:2}
/* 箭头指示器：指向标尺的分位位置，箭头内显示数值 */
/* 当前位置箭头：紫红色系（页面其他区域均未使用），保证一眼可辨 */
.ruler-cur{position:absolute;top:-46px;width:76px;height:46px;
  background:linear-gradient(180deg,#f0abfc 0%,#c026d3 100%);
  color:#fff;font-family:var(--song);font-size:17px;font-weight:900;
  display:flex;align-items:flex-start;justify-content:center;
  padding-top:7px;
  clip-path:polygon(0 0,100% 0,100% 66%,50% 100%,0 66%);
  z-index:3;letter-spacing:.3px;
  filter:drop-shadow(0 0 14px rgba(192,38,211,.75))}
.ruler-ticks{position:relative;height:20px;margin-top:6px}
.ruler-tick{position:absolute;font-size:13px;color:var(--tx3);font-family:var(--song);
  transform:translateX(-50%);top:0}

.notes{margin-top:12px}
.note{display:flex;gap:8px;font-size:13.5px;color:var(--tx2);padding:7px 0;
  border-top:1px dashed var(--line)}
.note .i{color:var(--t3);font-weight:700;flex-shrink:0}

/* 数据落后横幅：构建时判定（payload.stale），红字置顶 */
.stale-banner{margin:12px 0 0;padding:11px 16px;border-radius:12px;
  background:rgba(191,33,38,.20);border:1px solid rgba(255,143,143,.45);
  color:#ffb0b0;font-size:13.5px;font-weight:600;line-height:1.7}
.stale-banner b{color:#ffd9d9}

/* 数据来源层级指示条 */
.src-line{margin:9px 0 0;padding:7px 14px;border-radius:10px;font-size:12.5px;
  line-height:1.6;border:1px solid transparent}
.src-line.live{background:rgba(23,195,162,.10);border-color:rgba(23,195,162,.35);color:#7fe3d0}
.src-line.stale{background:rgba(242,194,49,.10);border-color:rgba(242,194,49,.35);color:#f2d98a}
.src-line b{font-weight:700}
.src-line.loading{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.15);color:var(--tx3)}

footer{text-align:center;font-size:12.5px;color:var(--tx3);margin-top:26px;line-height:1.9}
footer b{color:var(--tx2)}
</style>
</head>
<body>
<div class="wrap">

<header>
  <h1>权益配置-三票分档制</h1>
  <div class="sub">数据至 <b id="asOf">–</b> · 生成于 <b id="gen">–</b> · 序列 <b id="nDays">–</b> 个交易日
    · <a href="#" id="btnReload" style="color:var(--t1);text-decoration:none">↻ 重新取数</a></div>
</header>

<div class="stale-banner" id="staleBanner" style="display:none"></div>

<div class="src-line" id="srcLine">数据来源：检测中 …</div>

<!-- 顶部三数 -->
<div class="hero">
  <div class="box main">
    <div class="k">建议权益仓位</div>
    <div class="tier-chip" id="tierChip">–</div>
    <div class="v big" id="posMain">–<small>%</small></div>
    <div class="meta" id="posMeta">–</div>
  </div>
</div>

<!-- 历史日期查询 -->
<div class="card" id="dateCard">
  <div class="card-h"><h2>历史日期查询</h2><span class="badge" id="modeBadge">最新</span></div>
  <div class="datebar">
    <div class="dsel"><label>年</label><select id="selY"></select></div>
    <div class="dsel"><label>月</label><select id="selM"></select></div>
    <div class="dsel"><label>日</label><select id="selD"></select></div>
    <button id="btnQuery" class="primary">查询该日</button>
    <button id="btnLatest">回到最新</button>
  </div>
  <div class="dmsg" id="dMsg"></div>
  <div class="hint">选一个历史日期，自动取该日（或之前最近交易日）的三项读数并重算整套分档。
    只能查已过去的日期——数据截至 <b id="dLimit">–</b>，序列起点 <b id="dStart">–</b>。</div>
</div>

<!-- 读数输入 -->
<div class="card">
  <div class="card-h"><h2>读数</h2><span class="badge" id="srcBadge">–</span></div>
  <div class="inputs">
    <div class="field">
      <label>沪深300 加权PB <span class="u">· 只读</span></label>
      <input id="inPb" type="number" step="0.0001" readonly>
    </div>
    <div class="field">
      <label>全A 破净率 <span class="u">% · 只读</span></label>
      <input id="inBelow" type="number" step="0.01" readonly>
    </div>
    <div class="field">
      <label>ERP <span class="u">% · 只读</span></label>
      <input id="inErp" type="number" step="0.01" readonly>
    </div>
  </div>
  <div class="hint">改任一读数，下方分位、档位、票数、动作实时重算。分位由内嵌的 10 年日频序列现场计算，无需联网。</div>
</div>

<!-- 三窗口 -->
<div class="card">
  <div class="card-h"><h2>分位窗口敏感性</h2><span class="badge">规则三：分位定档</span></div>
  <table id="tblWin">
    <thead><tr>
      <th>窗口</th><th class="num">PB分位</th><th class="num">破净率分位</th>
      <th class="num">ERP分位</th><th>档位</th><th class="num">票数</th><th class="num">目标</th>
    </tr></thead>
    <tbody></tbody>
  </table>
  <div class="hint" id="winHint"></div>
</div>

<!-- 分位标尺 -->
<div class="card">
  <div class="card-h"><h2>PB 分位定位</h2><span class="badge">主口径 5 年</span></div>
  <div class="ruler">
    <div style="position:relative">
      <div class="ruler-cur" id="rulerCur"><span id="rulerCurTxt">–</span></div>
      <div class="ruler-bar" id="rulerBar"></div>
    </div>
    <div class="ruler-ticks" id="rulerTicks"></div>
  </div>
  <div class="hint" id="rulerHint"></div>
</div>

<!-- 三票 -->
<div class="card">
  <div class="card-h"><h2>三指标投票</h2><span class="badge">阈值 45% / 65% / 65%</span></div>
  <div class="votes" id="votes"></div>
  <div class="hint" id="voteHint"></div>
</div>

<!-- 上证指数 -->
<div class="card" id="sseCard">
  <div class="card-h"><h2>上证指数</h2><span class="badge">000001.SH · 近 10 年 · 日频</span></div>
  <div class="mini-t">
    <span>上证指数（收盘点位）</span>
    <span class="now" id="nowSse">–</span>
    <span class="chg" id="sseChg">–</span>
    <span class="dt" id="sseDate">–</span>
  </div>
  <svg class="chart" id="chartSse" viewBox="0 0 900 300"></svg>

  <!-- 年化 / 阶段收益率：默认收起，点标题展开 -->
  <button class="sse-fold-h" id="sseFoldBtn" aria-expanded="false" aria-controls="sseFoldBody">
    <span class="arw">▸</span>
    <span>年化收益率 · 阶段收益率</span>
    <span class="sub">点开展开 · 可框选复制</span>
  </button>
  <div class="sse-fold-body" id="sseFoldBody" hidden>
    <table class="sse-tbl" id="tblSse">
      <thead><tr>
        <th style="width:34%">区间 / 年份</th>
        <th class="num">起点</th><th class="num">终点</th>
        <th class="num">累计涨跌</th><th class="num">年化</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </div>
  <div class="hint" id="sseHint"></div>
</div>

<!-- 走势图 -->
<div class="card">
  <div class="card-h"><h2>沪深300 加权PB 走势</h2><span class="badge">近 10 年</span></div>
  <svg class="chart" id="chart" viewBox="0 0 900 300"></svg>
  <div class="hint">灰横线为档位分界（PB 绝对值，仅作粗筛参考）；红色虚线为当前读数。鼠标移到图上可查看该日期的 PB 数值。</div>
</div>

<!-- 破净率 / ERP 走势 -->
<div class="card">
  <div class="card-h"><h2>破净率 / ERP 走势</h2><span class="badge">近 10 年 · 日频</span></div>
  <div class="mini-wrap">
    <div>
      <div class="mini-t"><span>全A 破净率</span><span class="now" id="nowBelow">–</span></div>
      <svg class="chart mini" id="chartBelow" viewBox="0 0 620 300"></svg>
    </div>
    <div>
      <div class="mini-t"><span>ERP 股权风险溢价</span><span class="now" id="nowErp">–</span></div>
      <svg class="chart mini" id="chartErp" viewBox="0 0 620 300"></svg>
    </div>
  </div>
  <div class="hint">虚线为中位数参考线；鼠标移到图上可查看该日期对应的数值。</div>
</div>

<!-- 格雷厄姆指数 -->
<div class="card">
  <div class="card-h"><h2>格雷厄姆指数走势</h2><span class="badge" id="grahamBadge">派生 · 不投票</span></div>
  <div class="mini-t"><span>格雷厄姆指数（EY ÷ 10Y 国债）</span><span class="now" id="nowGraham">–</span></div>
  <svg class="chart" id="chartGraham" viewBox="0 0 900 300"></svg>
  <div class="hint" id="grahamHint">数值越高，股票相对债券越便宜。</div>
</div>

<!-- 历史档位变化 -->
<div class="card" id="segCard">
  <div class="card-h"><h2>历史档位变化</h2><span class="badge">按 5 年窗口逐日定档</span></div>
  <div class="seg-tools">
    <button id="segMajor" class="on">实质切换 ≥10 日</button>
    <button id="segAll">全部片段</button>
    <span class="seg-count" id="segCount">–</span>
    <span id="segNow">–</span>
  </div>
  <div class="scroll">
    <table class="seg-tbl">
      <thead><tr>
        <th>起始</th><th>结束</th><th>档位</th><th>较前一段</th>
        <th class="num">持续</th><th class="num">起始 PB</th><th class="num">该档仓位</th>
      </tr></thead>
      <tbody id="tblSeg"></tbody>
    </table>
  </div>
  <div class="seg-dist">
    <div class="seg-dist-bar" id="segDistBar"></div>
    <div class="seg-dist-legend" id="segDistLegend"></div>
  </div>
  <div class="hint">滚动分位在档界附近会来回抖动（PB 1.54 与 1.55 之间就会换档），
    此表默认只显示持续 ≥10 个交易日的片段；点「全部片段」看完整序列。
    「该档仓位」是五档规则里该档的权益仓位区间；「较前一段」按档位号比较（表内最新在上，前一段在它下面），只描述估值变便宜还是变贵，不含个人仓位。</div>
</div>

<!-- 五档规则 -->
<div class="card">
  <div class="card-h"><h2>五档规则表</h2><span class="badge">蓝条为当前档</span></div>
  <table id="tblRule" class="rule-tbl">
    <thead><tr>
      <th>档位</th><th>PB 绝对值</th><th>PB 分位</th><th>破净率</th>
      <th>ERP</th><th class="num">权益仓位</th>
    </tr></thead>
    <tbody></tbody>
  </table>
</div>

<!-- 提醒 -->
<div class="card" id="notesCard" style="display:none">
  <div class="card-h"><h2>提醒</h2></div>
  <div class="notes" id="notes"></div>
</div>

<footer>
  <b>口径</b>：分位为滚动窗口内「小于等于当前值」的样本占比，不含当日。<br>
  加权PB = Σ总市值 / Σ净资产；破净率 = 全A 股 PB&lt;1 只数占比；ERP = 沪深300 盈利收益率(TTM) − 10 年期国债。<br>
  序列自 2016 年起自建（不复权价 ÷ 当期每股净资产），与中证指数官方 PB 可能存在小差异；<br>
  分位窗口取 3/5/10 年，主口径 5 年。分档表源自 2005 年以来经验刻度，制度变化可能改变估值中枢。<br>
  本页是查表工具，不是预测工具；仓位建议需结合资金用途与风险承受能力。<br>
</footer>

</div>

<script>
/* =====================================================================
 * 实时取数层（L1）——内联自 scripts/live.js
 * 作用：页面一打开就直接向数据源要「当天」数据，不依赖任何本机定时任务。
 * ===================================================================== */
__LIVE_JS__
</script>

<script>
const D = __DATA__;

/* ---------- 工具 ---------- */
const $ = id => document.getElementById(id);
const fmt = (v, n) => (v === null || v === undefined || isNaN(v)) ? '–' : v.toFixed(n);

function subDays(dstr, days){
  const d = new Date(dstr + 'T00:00:00');
  d.setDate(d.getDate() - days);
  const p = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
}
function lastTradingDayOfMonth(dstr){
  const d = new Date(dstr + 'T00:00:00');
  let last = new Date(d.getFullYear(), d.getMonth() + 1, 0);
  while (last.getDay() === 0 || last.getDay() === 6) last.setDate(last.getDate() - 1);
  const p = n => String(n).padStart(2, '0');
  return last.getFullYear() + '-' + p(last.getMonth() + 1) + '-' + p(last.getDate());
}

/* ---------- 日期查询 ---------- */
let queryDate = null;      // null = 使用最新记录

/* ---------- 读数来源（三级取数） ----------
 * L1 实时：浏览器直接向腾讯/东财要当天数据（页面打开即取，最新）
 * L2 云端：GitHub Actions 每日产出 data.json，静态页内的兜底副本
 * L3 静态：构建时内嵌的序列末值（永远可用的底座）
 * liveNow 保存 L1/L2 取到的读数；未取到时用 D.latest。
 */
const SRC = { level: 'L3', label: '静态内嵌', at: null, note: '' };
let liveNow = null;        // {date, pb, below, erp, ey, y10}
let liveSse = null;

function activeDate(){ return queryDate || (liveNow ? liveNow.date : D.latest.date); }

/** 当前用于计算的三项读数 */
function currentReadings(){
  if (queryDate){
    const r = readingAt(queryDate);
    if (r) return r;
  }
  if (liveNow) return liveNow;
  return { date: D.latest.date, pb: D.latest.pb, below: D.latest.below, erp: D.latest.erp };
}


/**
 * 把「实时点」接到序列末尾。
 *
 * 为什么必须有这一步（2026-12-30 验收失败的直接机制）：
 *   原来只有上证走势图会追加实时点（sseVals），破净率 / ERP / PB 三条线
 *   画的都是构建时内嵌的静态数组，末端锁死在「这个页面的构建日」。
 *   于是当浏览器拿到的是一个较旧的页面构建（浏览器缓存、微信/企业微信内置
 *   浏览器缓存更久等）时，头部读数被实时层更新成当天，破净率/ERP 的走势线
 *   却停在旧日——同一页面上出现「读数是 12-29、破净率/ERP 走势是 12-23」
 *   的割裂，看起来像「数据没更新」。
 *   补上实时点后，无论页面是哪个构建，所有走势线的末端都跟着当天走，
 *   这种割裂从结构上不可能再出现。
 */
function applyLiveToSeries(){
  if (!liveNow || !liveNow.date) return false;
  const last = D.dates[D.dates.length - 1];
  if (!last || liveNow.date <= last) return false;   // 实时日不比序列末日新
  const ok = v => typeof v === 'number' && isFinite(v);
  if (!ok(liveNow.pb) || !ok(liveNow.below) || !ok(liveNow.erp)) return false;
  const grahamAligned = !!(D.graham && D.graham.length === D.dates.length);
  D.dates.push(liveNow.date);
  D.pb.push(liveNow.pb);
  D.below.push(liveNow.below);
  D.erp.push(liveNow.erp);
  if (grahamAligned && ok(liveNow.ey) && ok(liveNow.y10) && liveNow.y10){
    D.graham.push(+(liveNow.ey / liveNow.y10).toFixed(3));
  }
  // 日期下拉的可选上界同步到最新
  const lim = $('dLimit');
  if (lim) lim.textContent = liveNow.date;
  return true;
}


function idxOfDate(ds){ return D.dates.indexOf(ds); }

// 二分查找：<= 目标日期的最后一个交易日
function lastTradingOnOrBefore(ds){
  if (ds < D.dates[0]) return null;
  if (ds >= D.dates[D.dates.length - 1]) return D.dates[D.dates.length - 1];
  let lo = 0, hi = D.dates.length - 1, ans = 0;
  while (lo <= hi){
    const mid = (lo + hi) >> 1;
    if (D.dates[mid] <= ds){ ans = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  return D.dates[ans];
}

// 取某交易日的三项读数
function readingAt(ds){
  const i = idxOfDate(ds);
  if (i < 0) return null;
  return { date: ds, pb: D.pb[i], below: D.below[i], erp: D.erp[i] };
}

function fillSelects(){
  const y0 = +D.dates[0].slice(0, 4), y1 = +D.dates[D.dates.length - 1].slice(0, 4);
  const sy = $('selY');
  sy.innerHTML = '';
  for (let y = y1; y >= y0; y--){
    const o = document.createElement('option');
    o.value = y; o.textContent = y + ' 年';
    sy.appendChild(o);
  }
  const sm = $('selM');
  sm.innerHTML = '';
  for (let m = 1; m <= 12; m++){
    const o = document.createElement('option');
    o.value = String(m).padStart(2, '0');
    o.textContent = m + ' 月';
    sm.appendChild(o);
  }
  fillDays();
}

function fillDays(){
  const y = +$('selY').value, m = +$('selM').value;
  const dim = new Date(y, m, 0).getDate();
  const sd = $('selD'), keep = sd.value;
  sd.innerHTML = '';
  for (let d = 1; d <= dim; d++){
    const o = document.createElement('option');
    o.value = String(d).padStart(2, '0');
    o.textContent = d + ' 日';
    sd.appendChild(o);
  }
  if (keep && +keep <= dim) sd.value = keep;
}

function setMsg(html){ $('dMsg').innerHTML = html; }

function applyDate(ds, note){
  const r = readingAt(ds);
  if (!r) return;
  queryDate = ds;
  $('inPb').value = r.pb;
  $('inBelow').value = r.below;
  $('inErp').value = r.erp;
  $('modeBadge').textContent = '回看 ' + ds;
  $('modeBadge').style.background = 'rgba(242,194,49,.18)';
  $('modeBadge').style.color = '#f2c231';
  $('modeBadge').style.borderColor = 'rgba(242,194,49,.4)';
  setMsg(note + ' 读数：PB <b>' + r.pb.toFixed(4) + '</b>　破净率 <b>' +
         r.below.toFixed(2) + '%</b>　ERP <b>' + r.erp.toFixed(2) + '%</b>');
  render();
}

function doQuery(){
  const y = $('selY').value, m = $('selM').value, d = $('selD').value;
  if (!y || !m || !d){
    setMsg('<span class="err">✗ 年月日未选全</span>');
    return;
  }
  const want = y + '-' + m + '-' + d;
  const first = D.dates[0], last = D.dates[D.dates.length - 1];
  if (want > last){
    setMsg('<span class="err">✗ 不能查询未来日期</span>　所选 <b>' + want +
           '</b> 晚于数据截至 <b>' + last + '</b>。本页只能回看已发生的交易日，' +
           '最新可用日期就是 ' + last + '。');
    return;
  }
  if (want < first){
    setMsg('<span class="err">✗ 早于序列起点</span>　所选 <b>' + want +
           '</b> 早于 <b>' + first + '</b>，内嵌序列不足以支撑分位计算。');
    return;
  }
  const snap = lastTradingOnOrBefore(want);
  if (!snap){
    setMsg('<span class="err">✗ 该日期附近没有可用交易日数据</span>');
    return;
  }
  const isTrade = snap === want;
  let note = isTrade
    ? '<span class="ok">✓ ' + want + ' 是交易日</span>'
    : '<span class="warn">⚠ ' + want + ' 非交易日（周末/假期），已回退到最近交易日 ' + snap + '</span>';

  // 窗口完整性检查：序列自 2016-11-21 起，早于「起点+5年」的日期 5 年窗口必然被截断
  const firstD = new Date(first + 'T00:00:00');
  const full5y = new Date(firstD.getFullYear() + 5, firstD.getMonth(), firstD.getDate());
  const snapD = new Date(snap + 'T00:00:00');
  if (snapD < full5y){
    const w = windowPercentile(D.pb, readingAt(snap).pb, snap, 5);
    const spanY = ((snapD - firstD) / 86400000 / 365).toFixed(1);
    note += '<br><span class="warn">⚠ 该日 5 年窗口不完整</span>：距序列起点仅 <b>' + spanY +
            ' 年</b>（可用样本 ' + w.n + ' 个交易日，完整窗口约 1211 个）。' +
            '分位参考价值有限，越靠前越明显。';
  }
  applyDate(snap, note);
}

function backToLatest(){
  queryDate = null;
  const cur = currentReadings();
  $('inPb').value = cur.pb;
  $('inBelow').value = cur.below;
  $('inErp').value = cur.erp;
  $('modeBadge').textContent = '最新';
  $('modeBadge').style.background = '';
  $('modeBadge').style.color = '';
  $('modeBadge').style.borderColor = '';
  setMsg('<span class="ok">✓ 已回到最新</span>　当前为最新记录（' +
         (liveNow ? SRC.label + ' ' + liveNow.date : D.latest.src) +
         '），序列截至 ' + D.dates[D.dates.length - 1]);
  render();
}

/* ---------- 分位 ---------- */
function windowPercentile(vals, todayVal, todayStr, years){
  const beg = subDays(todayStr, 365 * years);
  let n = 0, le = 0;
  for (let i = 0; i < D.dates.length; i++){
    const d = D.dates[i];
    if (d >= beg && d < todayStr){
      n++;
      if (vals[i] <= todayVal) le++;
    }
  }
  return { pct: n ? le / n * 100 : NaN, n };
}

/* ---------- 区间 ---------- */
function inRange(v, b){
  if (b.lo !== null){
    if (v < b.lo) return false;
    if (v === b.lo && !b.lo_inc) return false;
  }
  if (b.hi !== null){
    if (v > b.hi) return false;
    if (v === b.hi && !b.hi_inc) return false;
  }
  return true;
}
function fmtRange(b, nd, unit){
  unit = unit || '';
  if (b.lo === null) return (b.hi_inc ? '≤' : '<') + b.hi.toFixed(nd) + unit;
  if (b.hi === null) return (b.lo_inc ? '≥' : '>') + b.lo.toFixed(nd) + unit;
  const L = b.lo_inc ? '[' : '(', R = b.hi_inc ? ']' : ')';
  return L + b.lo.toFixed(nd) + ',' + b.hi.toFixed(nd) + unit + R;
}

function tierByPercentile(q){
  for (const r of D.rules) if (inRange(q, r.pctl)) return r.id;
  return 3;
}
function tierByPb(pb){
  for (const r of D.rules) if (inRange(pb, r.pb)) return r.id;
  return 3;
}
function positionFromVotes(tier, n){
  const P = D.tierPos;
  if (n >= 3) return { target: P[tier][1], rule: '3 票 → 该档上限', eff: tier };
  if (n === 2) return { target: (P[tier][0] + P[tier][1]) / 2, rule: '2 票 → 该档中值', eff: tier };
  if (n === 1) return { target: P[tier][0], rule: '1 票 → 该档下限', eff: tier };
  if (tier < 5) return { target: P[tier + 1][0], rule: '0 票 → 降一档，取规则' + (tier + 1) + ' 下限', eff: tier + 1 };
  return { target: P[tier][0], rule: '0 票 → 已在最低档，取下限', eff: tier };
}

/* ---------- 决策（只看行情，不含个人仓位） ---------- */
function decide(){
  const cur = currentReadings();
  const pb = queryDate ? parseFloat($('inPb').value) : cur.pb;
  const below = queryDate ? parseFloat($('inBelow').value) : cur.below;
  const erp = queryDate ? parseFloat($('inErp').value) : cur.erp;
  const cap = 75;                          // 上限 = 规则表最高档（深度低估 75%）
  const today = activeDate();              // 查询日或最新日
  const capEff = cap;

  const wins = D.windows.map(y => {
    const a = windowPercentile(D.pb, pb, today, y);
    const b = windowPercentile(D.below, below, today, y);
    const c = windowPercentile(D.erp, erp, today, y);
    const tier = tierByPercentile(a.pct);
    const votes = {
      pb: { pass: a.pct < D.voteLines.pb, val: a.pct, n: a.n, line: D.voteLines.pb },
      below: { pass: b.pct > D.voteLines.below, val: b.pct, n: b.n, line: D.voteLines.below },
      erp: { pass: c.pct > D.voteLines.erp, val: c.pct, n: c.n, line: D.voteLines.erp }
    };
    const nv = Object.values(votes).filter(v => v.pass).length;
    const pv = positionFromVotes(tier, nv);
    return { years: y, pbPct: a.pct, pbN: a.n, belowPct: b.pct, belowN: b.n,
             erpPct: c.pct, erpN: c.n, tier, nv, target: pv.target, rule: pv.rule, eff: pv.eff, votes };
  });

  const main = wins.find(w => w.years === 5) || wins[1];
  const band = D.tierPos[main.eff];
  const pbTier = tierByPb(pb);                     // 绝对值粗筛（不参与定档）
  const conflict = pbTier !== main.tier;
  const tableTarget = main.target;                 // 表内落点（未被上限压制）
  const target = Math.min(main.target, capEff);     // 最终建议
  const capped = main.target > capEff;
  const lookback = queryDate !== null;

  // 三窗口多数
  const tally = {};
  wins.forEach(w => tally[w.tier] = (tally[w.tier] || 0) + 1);
  const majorTier = Object.entries(tally).sort((a, b) => b[1] - a[1] || b[0] - a[0])[0][0];
  const consistent = Object.keys(tally).length === 1;
  const consTarget = Math.min(Math.min(...wins.map(w => w.target)), capEff);

  return { pb, below, erp, cap: capEff, today, wins, main, band, tableTarget, target, capped,
           majorTier, consistent, consTarget, pbTier, conflict, lookback };
}

/* ---------- 渲染 ---------- */
const TIER_COLOR = {1:'var(--t1)',2:'var(--t2)',3:'var(--t3)',4:'var(--t4)',5:'var(--t5)'};
// 孔雀绿深底上档位用高亮色，保证对比度
const TIER_BG = {1:'#17c3a2',2:'#63cf7e',3:'#f2c231',4:'#ff8f8f',5:'#bf2126'};
// 亮底配深字（深孔雀绿），保证色块内文字可读
const TIER_FG = {1:'#04231f',2:'#04231f',3:'#3d2c00',4:'#3d0000',5:'#fff'};
// 历史档位表里「深度高估」按需求用黑字
const TIER_FG_TBL = {1:'#04231f',2:'#04231f',3:'#3d2c00',4:'#3d0000',5:'#000000'};
// 「当前档」整行底色：护眼版
// 刺眼来自高饱和（原 #63cf7e 饱和 53%），不是亮度。
// 因此保留色相、把饱和降到 28~40%，做成灰调莫兰迪色；
// 不用半透明——实测半透明会把底压暗，黑字对比度掉到 3.5:1，不达标。
// 实测对比度 6.9 / 6.9 / 7.4 / 6.2 / 5.9 :1（≥ WCAG AA 4.5）
const TIER_BG_SOFT = {1:'#7fb3a6',2:'#82b391',3:'#c4ac6b',4:'#dca3a3',5:'#b4797f'};

function render(){
  const r = decide();

  // 数据落后横幅（构建时判定，见 payload.stale）
  if (D.stale && D.stale.message) {
    const sb = $('staleBanner');
    sb.innerHTML = '⚠ <b>数据可能滞后</b>：' + D.stale.message +
      '。今天的自动抓取可能失败，可双击 启动.bat 手动刷新。';
    sb.style.display = 'block';
  }

  // 头部
  $('asOf').textContent = r.lookback ? r.today : (liveNow ? liveNow.date : D.asOf);
  $('gen').textContent = D.generated;
  $('nDays').textContent = D.dates.length;
  $('srcBadge').textContent = r.lookback
    ? '回看 ' + r.today + ' · 序列读数'
    : (liveNow ? SRC.label + ' · ' + liveNow.date : D.latest.src);

  // 数据来源层级指示（页面顶部）
  const sb2 = $('srcLine');
  if (sb2){
    if (liveNow){
      sb2.innerHTML = '数据来源：<b>' + SRC.label + '</b>' +
        (SRC.at ? '（' + SRC.at + '）' : '') +
        (SRC.note ? ' · ' + SRC.note : '');
      sb2.className = 'src-line live';
    } else {
      sb2.innerHTML = '数据来源：<b>静态内嵌</b>（构建于 ' + D.generated + '）' +
        '　实时取数未成功，下方数值为最后一次构建时的读数';
      sb2.className = 'src-line stale';
    }
  }

  // 主结果
  const lbl = D.rules[r.main.eff - 1].label;
  const effDowngraded = r.main.eff !== r.main.tier;
  $('tierChip').textContent = (effDowngraded ? lbl + '（已降一档）' : lbl) + (r.conflict ? ' ⚠' : '');
  $('tierChip').style.background = TIER_BG[r.main.eff];
  $('tierChip').style.color = TIER_FG[r.main.eff];
  $('posMain').innerHTML = fmt(r.target, 0) + '<small>%</small>';
  $('posMeta').textContent = '档位区间 ' + r.band[0] + '–' + r.band[1] +
    '%，表内落点 ' + fmt(r.tableTarget, 0) + '%' +
    (r.tableTarget > r.cap ? '，超过 ' + r.cap + '% 上限，按 ' + r.cap + '%'
                           : '，上限 ' + r.cap + '%');


  // 三窗口
  const tb = $('tblWin').querySelector('tbody');
  tb.innerHTML = r.wins.map(w => {
    // 只有主口径那一行代表「当前所处挡位」；其他窗口若同档仅作对照，
    // 不填底色——否则 3/5/10 年同档时会出现 2~3 个大色块，显得刺眼。
    const isCurTier = w.years === 5;
    const attr = isCurTier
      ? ' class="cur" style="background:' + TIER_BG_SOFT[w.tier] + '"' : '';
    const tag = w.years === 5 ? ' ◀ 主口径' : '';
    return '<tr' + attr + '><td class="lbl">' + w.years + ' 年' + tag + '</td>' +
      '<td class="num">' + fmt(w.pbPct, 1) + '%</td>' +
      '<td class="num">' + fmt(w.belowPct, 1) + '%</td>' +
      '<td class="num">' + fmt(w.erpPct, 1) + '%</td>' +
      '<td>' + D.rules[w.tier - 1].label + '</td>' +
      '<td class="num">' + w.nv + '/3</td>' +
      '<td class="num">' + fmt(w.target, 0) + '%</td></tr>';
  }).join('');
  $('winHint').textContent = r.consistent
    ? '✅ 三窗口同档（' + D.rules[r.majorTier - 1].label + '），无跨档分歧。'
    : '⚠ 三窗口跨档（' + r.wins.map(w => D.rules[w.tier - 1].label).join(' / ') +
      '）：窗口越长分位越低，说明 PB 中枢在系统性下移。主口径按 5 年取 ' + fmt(r.target, 0) +
      '%，保守口径 ' + fmt(r.consTarget, 0) + '%。';

  // 分位标尺
  const segs = [
    {lo:0, hi:15, tier:1}, {lo:15, hi:45, tier:2}, {lo:45, hi:70, tier:3},
    {lo:70, hi:88, tier:4}, {lo:88, hi:100, tier:5}
  ];
  $('rulerBar').innerHTML = segs.map(s =>
    '<div class="ruler-seg" style="width:' + (s.hi - s.lo) + '%;background:' + TIER_BG[s.tier] +
    '"><div class="ruler-lbl" style="color:' + (s.tier === 5 ? '#000' : TIER_FG[s.tier]) + '">' +
    D.rules[s.tier - 1].label + '</div></div>'
  ).join('');
  const q = Math.max(0, Math.min(100, r.main.pbPct));
  const cur = $('rulerCur');
  cur.style.left = q + '%';
  // 箭头宽 58px，靠近两端时改为左/右对齐，避免溢出卡片
  if (q < 6) cur.style.transform = 'translateX(0)';
  else if (q > 94) cur.style.transform = 'translateX(-100%)';
  else cur.style.transform = 'translateX(-50%)';
  $('rulerCurTxt').textContent = fmt(r.main.pbPct, 1) + '%';
  $('rulerTicks').innerHTML = [0,15,45,70,88,100].map(t =>
    '<div class="ruler-tick" style="left:' + t + '%">' + t + '%</div>').join('');
  $('rulerHint').textContent = '当前 PB 分位 ' + fmt(r.main.pbPct, 1) + '%（5 年窗口，' +
    r.main.pbN + ' 个交易日），落在「' + D.rules[r.main.tier - 1].label + '」区间 ' +
    fmtRange(D.rules[r.main.tier - 1].pctl, 0, '%') + '。';

  // 三票
  const names = {pb:'PB 便宜', below:'破净率高', erp:'ERP 高'};
  const dirs = {pb:'<', below:'>', erp:'>'};
  $('votes').innerHTML = ['pb','below','erp'].map(k => {
    const v = r.main.votes[k];
    const ok = v.pass;
    const line = D.voteLines[k];
    return '<div class="vote ' + (ok ? 'on' : 'off') + '">' +
      '<div class="vt"><span class="vn">' + names[k] + '</span>' +
      '<span class="mark ' + (ok ? 'y' : 'n') + '">' + (ok ? '✓ +1' : '✗ 0') + '</span></div>' +
      '<div class="vm">' + fmt(v.val, 1) + '% <span style="font-size:15px;color:var(--tx3)">' +
      dirs[k] + ' ' + line + '%</span></div>' +
      '<div class="vsrc"><span class="pill seq">序列</span> 样本 ' + v.n + ' 日</div></div>';
  }).join('');
  $('voteHint').textContent = '得票 ' + r.main.nv + '/3 → ' + r.main.rule +
    '。三项均为内嵌序列现场计算的真分位，非代理阈值。';

  // 规则表（美化：色块 + 当前档蓝条 + 仓位区间加粗）
  const rb = $('tblRule').querySelector('tbody');
  rb.innerHTML = D.rules.map(rule => {
    const isCur = rule.id === r.main.tier;
    const pos = D.tierPos[rule.id];
    return '<tr' + (isCur
      ? ' class="cur" style="background:' + TIER_BG_SOFT[rule.id] + '"' : '') + '>' +
      '<td class="tier-cell">' +
      '<span class="dot" style="background:' + TIER_BG[rule.id] + '"></span>' +
      '<b>' + rule.label + '</b>' +
      (isCur ? '<span class="cur-tag">当前</span>' : '') + '</td>' +
      '<td>' + fmtRange(rule.pb, 2) + '</td>' +
      '<td>' + fmtRange(rule.pctl, 0, '%') + '</td>' +
      '<td>' + fmtRange(rule.below, 0, '%') + '</td>' +
      '<td>' + fmtRange(rule.erp, 1, '%') + '</td>' +
      '<td class="num"><span class="pos">' + pos[0] + '</span>' +
      '<span class="arrow">–</span><span class="pos">' + pos[1] + '</span>' +
      '<span style="color:var(--tx3);font-size:12.5px">%</span></td></tr>';
  }).join('');

  // 破净率 / ERP 两张小图
  $('nowBelow').textContent = fmt(r.below, 2) + '%';
  $('nowErp').textContent = fmt(r.erp, 2) + '%';
  drawMini('chartBelow', D.below, r.below, '#f0b429', '%');
  // ERP 单独走棕色系（#cf8b52）：折线、网格、中位虚线一体换色，与页面其它青绿线条区分开
  drawMini('chartErp', D.erp, r.erp, '#cf8b52', '%', undefined, undefined, '#cf8b52');

  // 格雷厄姆指数（全宽图，宽 900 与主图一致）
  const gv = D.graham || [];
  if (gv.length && gv.length === D.dates.length){
    const gcur = gv[gv.length - 1];
    drawMini('chartGraham', gv, gcur, '#a78bfa', '', 900, 300);
    $('nowGraham').textContent = gcur.toFixed(2);
    const gp = gv.filter(v => v < gcur).length / gv.length * 100;
    const gsorted = gv.slice().sort((a, b) => a - b);
    const gmed = gsorted[Math.floor(gsorted.length / 2)];
    $('grahamHint').innerHTML =
      '格雷厄姆指数 = 沪深300 盈利收益率(TTM) ÷ 10 年期国债收益率，数值越高股票相对债券越便宜。' +
      '当前 <b style="color:#c4b5fd">' + gcur.toFixed(2) + '</b>，处于 10 年 <b style="color:#c4b5fd">' +
      gp.toFixed(1) + '%</b> 分位（区间 ' + Math.min(...gv).toFixed(2) + '–' + Math.max(...gv).toFixed(2) +
      '，历史中位 <b style="color:#c4b5fd">' + gmed.toFixed(2) + '</b>）。' +
      '<span style="color:var(--tx3)">派生指标，不参与三票分档；国债收益率长期下行会系统性抬高该比值，宜看分位而非绝对值。</span>';
  }

  renderSse();            // 上证指数（走势 + 点位 + 年化表）
  renderSegments();       // 历史档位变化（切换点 + 档位分布）

  // 提醒
  const notes = [];
  if (D.latest && D.latest.intraday) notes.push('⏱ 当前为盘中读数（' + D.latest.src +
    '），尚未纳入统计：按规则只采用 18:00 后的收盘数据入库，因此下方档位、' +
    '分位与档位仍基于 ' + D.asOf + ' 的收盘数据。');
  if (r.conflict) notes.push('⚠ 绝对值与分位冲突：PB ' + r.pb.toFixed(4) +
    ' 按绝对值属「' + D.rules[r.pbTier - 1].label + '」，但分位 ' + fmt(r.main.pbPct, 1) +
    '% 属「' + D.rules[r.main.tier - 1].label + '」。按规则三以分位为准——' +
    '分位会自动适应估值尺子的缩短，绝对值不会。');
  if (r.lookback) notes.push('回看模式：以下为 ' + r.today +
    ' 当日的分位、档位与目标仓位，用于复盘。');
  if (!r.consistent) notes.push('三窗口跨档，档位不稳健。主口径按 5 年取 ' + fmt(r.target, 0) +
    '%，保守口径 ' + fmt(r.consTarget, 0) + '%。');
  if (r.main.eff !== r.main.tier) notes.push('0 票触发降档：分位定档「' +
    D.rules[r.main.tier - 1].label + '」，执行档「' + D.rules[r.main.eff - 1].label + '」。');
  $('notesCard').style.display = notes.length ? '' : 'none';
  $('notes').innerHTML = notes.map((n, i) =>
    '<div class="note"><span class="i">' + (i + 1) + '</span><span>' + n + '</span></div>').join('');

  drawChart(r);
}

/* ---------- 历史档位变化（切换点 + 分布） ---------- */
let segFilter = 'major';        // 'major' 只看持续 ≥10 日的实质切换；'all' 全部

function renderSegments(){
  const all = D.tierHistory || [];
  const tbl = $('tblSeg');
  if (!tbl) return;
  if (!all.length){
    tbl.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--tx3);' +
      'padding:18px">暂无数据</td></tr>';
    return;
  }
  const rows = all.filter(s => segFilter === 'all' || s.days >= 10);
  $('segCount').textContent = '显示 ' + rows.length + ' / ' + all.length + ' 段';
  $('segAll').className = segFilter === 'all' ? 'on' : '';
  $('segMajor').className = segFilter === 'major' ? 'on' : '';

  const idx = new Map(all.map((s, i) => [s.date, i]));
  const qd = queryDate;

  // 最新在前
  tbl.innerHTML = rows.slice().reverse().map(s => {
    const i = idx.get(s.date);
    const prev = i > 0 ? all[i - 1] : null;
    let dir = '<span class="seg-dir flat">—</span>';
    if (prev && s.tier < prev.tier) dir = '<span class="seg-dir cheap" title="档位号下降，估值更便宜">更低估</span>';
    else if (prev && s.tier > prev.tier) dir = '<span class="seg-dir rich" title="档位号上升，估值更贵">更高估</span>';
    const band = D.tierPos[String(s.tier)] || [];
    const bandTxt = band.length ? fmt(band[0], 0) + '–' + fmt(band[1], 0) + '%' : '–';
    const hit = qd && qd >= s.date && qd <= s.end;
    return '<tr' + (hit ? ' class="cur"' : '') + '>' +
      '<td class="mono">' + s.date + '</td>' +
      '<td class="mono" style="color:var(--tx3)">' + s.end + '</td>' +
      '<td><span class="chip-sm" style="background:' + TIER_BG[s.tier] +
        ';color:' + TIER_FG_TBL[s.tier] + '">' + s.label + '</span></td>' +
      '<td>' + dir + '</td>' +
      '<td class="num dur' + (s.days >= 60 ? ' long' : '') + '">' + s.days + ' 日</td>' +
      '<td class="num">' + s.pb.toFixed(4) + '</td>' +
      '<td class="num" style="color:var(--tx3)">' + bandTxt + '</td></tr>';
  }).join('');

  // 当前段
  const cur = all[all.length - 1];
  $('segNow').innerHTML = '当前 <b>' + cur.label + '</b> · 自 ' + cur.date +
    ' 起 <b>' + cur.days + '</b> 个交易日';

  // 档位分布（按全部历史算，不受过滤影响）
  const totalDays = all.reduce((a, s) => a + s.days, 0) || 1;
  const byTier = {};
  all.forEach(s => {
    const d = byTier[s.tier] || (byTier[s.tier] = { days: 0, segs: 0 });
    d.days += s.days; d.segs += 1;
  });
  const bars = [], legs = [];
  [1, 2, 3, 4, 5].forEach(t => {
    const d = byTier[t];
    if (!d) return;
    const pct = d.days / totalDays * 100;
    bars.push('<span style="width:' + pct.toFixed(2) + '%;background:' + TIER_BG[t] +
      '" title="' + D.rules[t - 1].label + ' ' + d.days + ' 日"></span>');
    legs.push('<span class="seg-lg"><i style="background:' + TIER_BG[t] + '"></i>' +
      D.rules[t - 1].label + ' <b>' + fmt(pct, 1) + '%</b>' +
      '<em>' + d.days + ' 日 · ' + d.segs + ' 段</em></span>');
  });
  $('segDistBar').innerHTML = bars.join('');
  $('segDistLegend').innerHTML = legs.join('');
}

$('segAll').addEventListener('click', () => { segFilter = 'all'; renderSegments(); });
$('segMajor').addEventListener('click', () => { segFilter = 'major'; renderSegments(); });

/* ---------- 图表 ---------- */
function drawChart(r){
  const W = 900, H = 300, PL = 46, PR = 14, PT = 14, PB = 30;
  const svg = $('chart');
  const vals = D.pb;
  // 把当前读数也纳入取值范围，避免输入越界时折线画到图外
  const allV = vals.concat([r.pb]);
  const min = Math.min(...allV), max = Math.max(...allV);
  const lo = Math.floor(min * 20) / 20, hi = Math.ceil(max * 20) / 20;
  const x = i => PL + (W - PL - PR) * i / (D.dates.length - 1);
  const y = v => PT + (H - PT - PB) * (1 - (v - lo) / (hi - lo));

  let s = '';
  // 网格 + Y 轴
  const ticks = 5;
  for (let k = 0; k <= ticks; k++){
    const v = lo + (hi - lo) * k / ticks;
    const yy = y(v);
    s += '<line x1="' + PL + '" y1="' + yy + '" x2="' + (W - PR) + '" y2="' + yy +
         '" stroke="rgba(126,224,206,.13)" stroke-width="1"/>';
    s += '<text x="' + (PL - 8) + '" y="' + (yy + 4) + '" text-anchor="end" font-size="12.5" ' +
         'fill="#8cb8ad" font-family="Songti SC,STSong,SimSun,serif">' + v.toFixed(2) + '</text>';
  }
  // 档位分界线
  [1.30, 1.80, 2.40, 3.20].forEach(v => {
    if (v <= lo || v >= hi) return;
    const yy = y(v);
    s += '<line x1="' + PL + '" y1="' + yy + '" x2="' + (W - PR) + '" y2="' + yy +
         '" stroke="rgba(126,224,206,.30)" stroke-width="1" stroke-dasharray="2 4"/>';
    s += '<text x="' + (W - PR - 4) + '" y="' + (yy - 4) + '" text-anchor="end" font-size="11.5" ' +
         'fill="#8fbdb2" font-family="Songti SC,STSong,SimSun,serif">PB ' + v.toFixed(2) + '</text>';
  });

  // 折线 + 面积
  let path = '';
  for (let i = 0; i < vals.length; i++){
    path += (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(vals[i]).toFixed(1);
  }
  s += '<path d="' + path + 'L' + x(vals.length - 1) + ' ' + (H - PB) + 'L' + PL + ' ' + (H - PB) +
       'Z" fill="#2dd4bf" opacity="0.10"/>';
  s += '<path d="' + path + '" fill="none" stroke="#2dd4bf" stroke-width="1.0" ' +
       'stroke-linejoin="round"/>';

  // 当前值
  const curY = y(r.pb);
  s += '<line x1="' + PL + '" y1="' + curY + '" x2="' + (W - PR) + '" y2="' + curY +
       '" stroke="#ff6b6b" stroke-width="1.1" stroke-dasharray="4 3" opacity="0.85"/>';
  s += '<circle cx="' + (W - PR) + '" cy="' + curY + '" r="3.5" fill="#ff6b6b"/>';

  // X 轴年份（年份切换处打标）
  let lastYr = '';
  for (let i = 0; i < D.dates.length; i++){
    const yr = D.dates[i].slice(0, 4);
    if (yr !== lastYr){
      lastYr = yr;
      const xx = Math.max(PL + 6, Math.min(W - PR - 6, x(i)));
      s += '<text x="' + xx + '" y="' + (H - 10) + '" text-anchor="middle" font-size="11.5" ' +
           'fill="#8cb8ad" font-family="Songti SC,STSong,SimSun,serif">' + yr + '</text>';
    }
  }
  // ── 悬停层（默认隐藏）
  s += '<g id="chart-hover" style="display:none;pointer-events:none">' +
       '<line id="chart-vline" x1="0" y1="' + PT + '" x2="0" y2="' + (H - PB) +
       '" stroke="#f0abfc" stroke-width="1.4" stroke-dasharray="4 3" opacity=".95"/>' +
       '<circle id="chart-dot" r="5" fill="#f0abfc" stroke="#5b0a63" stroke-width="1.5"/>' +
       '<rect id="chart-tipbg" height="46" rx="5" fill="#0a1f1c" ' +
       'stroke="rgba(240,171,252,.65)" stroke-width="1.2"/>' +
       '<text id="chart-tip" font-size="16" font-weight="700" fill="#f0abfc" ' +
       'font-family="Songti SC,STSong,SimSun,serif"></text></g>';

  svg.innerHTML = s;

  svg._chart = { vals: vals, lo: lo, hi: hi, W: W, H: H,
                 PL: PL, PR: PR, PT: PT, PB: PB };
  if (!svg._chartBound){
    svg._chartBound = true;
    svg.addEventListener('mousemove', onMainMove);
    svg.addEventListener('mouseleave', onMainLeave);
  }
}

/* ---------- 小图（破净率 / ERP），带悬停读数 ---------- */
function drawMini(id, vals, curVal, color, unit, W0, H0, lineColor){
  const W = W0 || 620, H = H0 || 300, PL = 46, PR = 16, PT = 62, PB = 30;  // PT 留出顶部标注带
  const svg = $(id);
  // 网格 / 中位虚线配色：默认沿用页面统一青绿，传 lineColor 可让单张图走独有色
  const gCol = lineColor || '#7ee0ce';
  const gOp = lineColor ? '0.16' : '0.13';
  const mOp = lineColor ? '0.62' : '0.55';
  const all = vals.concat([curVal]);
  const mn = Math.min(...all), mx = Math.max(...all);
  const pad = (mx - mn) * 0.10 || 0.5;
  const lo = mn - pad, hi = mx + pad;
  const x = i => PL + (W - PL - PR) * i / (vals.length - 1);
  const y = v => PT + (H - PT - PB) * (1 - (v - lo) / (hi - lo));
  const FF = 'Songti SC,STSong,SimSun,serif';

  // 中位数
  const sorted = vals.slice().sort((a, b) => a - b);
  const med = sorted[Math.floor(sorted.length / 2)];

  let s = '';

  // ── 顶部标注带（在绘图区之外，不遮挡曲线与轴标签）
  s += '<rect x="0" y="0" width="' + W + '" height="' + (PT - 6) +
       '" fill="rgba(0,0,0,.16)" rx="4"/>';
  s += '<text x="' + PL + '" y="26" font-size="14.5" font-weight="700" fill="#8fbdb2" ' +
       'font-family="' + FF + '">中位 ' + med.toFixed(1) + unit + '</text>';
  s += '<text x="' + (W - PR) + '" y="26" text-anchor="end" font-size="14.5" font-weight="700" ' +
       'fill="#ff5252" font-family="' + FF + '">当前 ' + curVal.toFixed(2) + unit + '</text>';
  // 极值提示
  s += '<text x="' + PL + '" y="50" font-size="11.5" fill="#7fa79c" font-family="' + FF + '">' +
       '最低 ' + mn.toFixed(1) + unit + '　最高 ' + mx.toFixed(1) + unit + '</text>';

  // ── 横向网格
  for (let k = 0; k <= 3; k++){
    const v = lo + (hi - lo) * k / 3;
    const yy = y(v);
    s += '<line x1="' + PL + '" y1="' + yy + '" x2="' + (W - PR) + '" y2="' + yy +
         '" stroke="' + gCol + '" stroke-opacity="' + gOp + '" stroke-width="0.55"/>';
    s += '<text x="' + (PL - 8) + '" y="' + (yy + 4.5) + '" text-anchor="end" font-size="14" ' +
         'fill="#8fbdb2" font-family="' + FF + '">' + v.toFixed(1) + '</text>';
  }

  // ── 中位线
  s += '<line x1="' + PL + '" y1="' + y(med) + '" x2="' + (W - PR) + '" y2="' + y(med) +
       '" stroke="' + gCol + '" stroke-opacity="' + mOp + '" stroke-width="0.7" stroke-dasharray="4 4"/>';

  // ── 面积 + 折线
  let path = '';
  for (let i = 0; i < vals.length; i++){
    path += (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(vals[i]).toFixed(1);
  }
  s += '<path d="' + path + 'L' + x(vals.length - 1) + ' ' + (H - PB) + 'L' + PL + ' ' + (H - PB) +
       'Z" fill="' + color + '" opacity="0.09"/>';
  s += '<path d="' + path + '" fill="none" stroke="' + color + '" stroke-width="0.6" ' +
       'stroke-linejoin="round"/>';

  // ── 当前值标记
  const cY = y(curVal);
  s += '<line x1="' + PL + '" y1="' + cY + '" x2="' + (W - PR) + '" y2="' + cY +
       '" stroke="#ff5252" stroke-width="0.8" stroke-dasharray="4 3" opacity=".9"/>';
  s += '<circle cx="' + (W - PR) + '" cy="' + cY + '" r="4" fill="#ff5252"/>';

  // ── 年份
  [0, Math.floor(vals.length / 2), vals.length - 1].forEach((i, k) => {
    const anchor = k === 0 ? 'start' : (k === 2 ? 'end' : 'middle');
    const xx = k === 0 ? PL : (k === 2 ? W - PR : x(i));
    s += '<text x="' + xx + '" y="' + (H - 8) + '" text-anchor="' + anchor + '" font-size="14" ' +
         'fill="#8cb8ad" font-family="' + FF + '">' + D.dates[i].slice(0, 4) + '</text>';
  });

  // ── 悬停层（默认隐藏）
  s += '<g id="' + id + '-hover" style="display:none;pointer-events:none">' +
       '<line id="' + id + '-vline" x1="0" y1="' + PT + '" x2="0" y2="' + (H - PB) +
       '" stroke="#f0abfc" stroke-width="1.4" stroke-dasharray="4 3" opacity=".95"/>' +
       '<circle id="' + id + '-dot" r="5" fill="#f0abfc" stroke="#5b0a63" stroke-width="1.5"/>' +
       '<rect id="' + id + '-tipbg" height="46" rx="5" fill="#0a1f1c" ' +
       'stroke="rgba(240,171,252,.65)" stroke-width="1.2"/>' +
       '<text id="' + id + '-tip" font-size="16" font-weight="700" fill="#f0abfc" ' +
       'font-family="' + FF + '"></text></g>';

  svg.innerHTML = s;

  // 记录几何参数供悬停换算
  svg._mini = { vals: vals, curVal: curVal, lo: lo, hi: hi, W: W, H: H,
                PL: PL, PR: PR, PT: PT, PB: PB, color: color, unit: unit, FF: FF };

  if (!svg._miniBound){
    svg._miniBound = true;
    svg.addEventListener('mousemove', onMiniMove);
    svg.addEventListener('mouseleave', onMiniLeave);
  }
}

// 把鼠标位置映射到最近的日期索引并显示读数
function onMiniMove(ev){
  const svg = ev.currentTarget;
  const m = svg._mini;
  if (!m) return;
  const box = svg.getBoundingClientRect();
  // 屏幕坐标 → viewBox 坐标
  const px = (ev.clientX - box.left) / box.width * m.W;
  const idx = Math.round((px - m.PL) / (m.W - m.PL - m.PR) * (m.vals.length - 1));
  if (idx < 0 || idx >= m.vals.length) return;

  const i = idx;
  const cx = m.PL + (m.W - m.PL - m.PR) * i / (m.vals.length - 1);
  const cy = m.PT + (m.H - m.PT - m.PB) * (1 - (m.vals[i] - m.lo) / (m.hi - m.lo));

  const g = document.getElementById(svg.id + '-hover');
  const vline = document.getElementById(svg.id + '-vline');
  const dot = document.getElementById(svg.id + '-dot');
  const tipbg = document.getElementById(svg.id + '-tipbg');
  const tip = document.getElementById(svg.id + '-tip');

  vline.setAttribute('x1', cx);
  vline.setAttribute('x2', cx);
  dot.setAttribute('cx', cx);
  dot.setAttribute('cy', cy);

  const label = D.dates[i] + '　' + m.vals[i].toFixed(2) + m.unit;
  tip.textContent = label;
  // 估算文本宽度（中文按 16px、数字按 9px 粗算）
  let tw = 0;
  for (const ch of label) tw += /[\u4e00-\u9fa5\uff00-\uffef]/.test(ch) ? 16 : 9.2;
  const pw = tw + 20;
  let tx = cx + 12;
  if (tx + pw > m.W - 4) tx = cx - 12 - pw;
  tip.setAttribute('x', tx + 9);
  tip.setAttribute('y', m.PT + 26);
  tipbg.setAttribute('x', tx);
  tipbg.setAttribute('y', m.PT + 6);
  tipbg.setAttribute('width', pw);
  g.style.display = '';
  dot.setAttribute('cy', cy);
}

function onMiniLeave(ev){
  const g = document.getElementById(ev.currentTarget.id + '-hover');
  if (g) g.style.display = 'none';
}

/* ---------- 上证指数：走势 + 点位 + 年化收益率表 ---------- */
const SSE_LINE = '#4a8fe0', SSE_GRID = '#2f6bb0';
let sseLock = null;                 // 点击锁定的序列索引；null = 跟随最新

function sseVals(){
  const v = (D.sse && D.sse.values) || [];
  // 实时层取到的上证点位若比序列末日更新，就作为「序列外的一点」挂在末尾，
  // 这样走势图与头部读数都能反映当天，而不是停在构建那天。
  if (liveSse && liveSse.last && (!v.length || liveSse.last !== v[v.length - 1])){
    return v.concat([liveSse.last]);
  }
  return v;
}
/** 上证序列第 i 点对应的日期（末点可能是实时点，日期取实时层给的） */
function sseDateAt(i){
  const v = sseVals();
  if (i === v.length - 1 && liveSse && liveSse.last === v[i]){
    return (liveNow && liveNow.date) || D.dates[D.dates.length - 1];
  }
  return D.dates[i] || '';
}
function sseChgAt(i){
  const v = sseVals();
  if (i <= 0 || !v[i - 1]) return null;
  // 实时点用腾讯直接给的涨跌幅（更准，含盘中变动）
  if (liveSse && liveSse.chg !== null && liveSse.chg !== undefined && i === v.length - 1
      && v.length && liveSse.last === v[v.length - 1]){
    return liveSse.chg;
  }
  return v[i] / v[i - 1] - 1;
}
function chgTxt(r){ return r == null ? '—' : (r >= 0 ? '+' : '') + (r * 100).toFixed(2) + '%'; }
function chgColor(r){ return r == null ? 'var(--tx3)' : (r >= 0 ? 'var(--red)' : '#63cf7e'); }

function drawSse(){
  const vals = sseVals();
  const svg = $('chartSse');
  if (!svg) return;
  if (!vals.length){ svg.innerHTML = ''; return; }
  const W = 900, H = 300, PL = 56, PR = 18, PT = 18, PB = 30;
  const mn = Math.min(...vals), mx = Math.max(...vals);
  const pad = (mx - mn) * 0.08 || 10;
  const lo = mn - pad, hi = mx + pad;
  const x = i => PL + (W - PL - PR) * i / (vals.length - 1);
  const y = v => PT + (H - PT - PB) * (1 - (v - lo) / (hi - lo));
  const FF = 'Songti SC,STSong,SimSun,serif';
  let s = '';

  // 横向网格 + 左轴刻度（深蓝，与年化表线条同色）
  for (let k = 0; k <= 4; k++){
    const v = lo + (hi - lo) * k / 4, yy = y(v);
    s += '<line x1="' + PL + '" y1="' + yy + '" x2="' + (W - PR) + '" y2="' + yy +
         '" stroke="' + SSE_GRID + '" stroke-opacity="0.26" stroke-width="0.55"/>';
    s += '<text x="' + (PL - 8) + '" y="' + (yy + 4.5) + '" text-anchor="end" font-size="13" ' +
         'fill="#8cb8ad" font-family="' + FF + '">' + Math.round(v) + '</text>';
  }

  // 折线 + 面积
  let path = '';
  for (let i = 0; i < vals.length; i++){
    path += (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(vals[i]).toFixed(1);
  }
  s += '<path d="' + path + 'L' + x(vals.length - 1) + ' ' + (H - PB) + 'L' + PL + ' ' + (H - PB) +
       'Z" fill="' + SSE_LINE + '" opacity="0.10"/>';
  s += '<path d="' + path + '" fill="none" stroke="' + SSE_LINE + '" stroke-width="1" ' +
       'stroke-linejoin="round"/>';

  // 最新点标记
  s += '<circle cx="' + x(vals.length - 1) + '" cy="' + y(vals[vals.length - 1]) +
       '" r="3.4" fill="#fff" stroke="' + SSE_LINE + '" stroke-width="1.6"/>';

  // 年份刻度
  [0, Math.floor(vals.length / 2), vals.length - 1].forEach((i, k) => {
    const anchor = k === 0 ? 'start' : (k === 2 ? 'end' : 'middle');
    const xx = k === 0 ? PL : (k === 2 ? W - PR : x(i));
    const dl = sseDateAt(i);
    s += '<text x="' + xx + '" y="' + (H - 8) + '" text-anchor="' + anchor + '" font-size="13" ' +
         'fill="#8cb8ad" font-family="' + FF + '">' + dl.slice(0, 4) + '</text>';
  });

  // 悬停层
  s += '<g id="sse-hover" style="display:none;pointer-events:none">' +
       '<line id="sse-vline" x1="0" y1="' + PT + '" x2="0" y2="' + (H - PB) +
       '" stroke="#f0abfc" stroke-width="1.2" stroke-dasharray="4 3" opacity=".9"/>' +
       '<circle id="sse-dot" r="4.5" fill="#f0abfc" stroke="#5b0a63" stroke-width="1.4"/>' +
       '<rect id="sse-tipbg" height="42" rx="5" fill="#0a1f1c" stroke="rgba(240,171,252,.6)" ' +
       'stroke-width="1.1"/>' +
       '<text id="sse-tip" font-size="15.5" font-weight="700" fill="#f0abfc" font-family="' +
       FF + '"></text></g>';

  svg.innerHTML = s;
  svg._geo = { W: W, H: H, PL: PL, PR: PR, PT: PT, PB: PB, lo: lo, hi: hi, n: vals.length };

  if (!svg._bound){
    svg._bound = true;
    svg.addEventListener('mousemove', ev => sseHover(ev));
    svg.addEventListener('mouseleave', () => { if (sseLock === null) hideSseTip(); });
    svg.addEventListener('click', ev => {                 // 点一下锁定该日，再点解除
      const i = sseIndexAt(ev);
      if (i == null) return;
      sseLock = (sseLock === i) ? null : i;
      if (sseLock === null) hideSseTip(); else sseHover(ev);
    });
  }
}

function sseIndexAt(ev){
  const svg = $('chartSse'), g = svg && svg._geo;
  if (!g) return null;
  const box = svg.getBoundingClientRect();
  const px = (ev.clientX - box.left) / box.width * g.W;
  const i = Math.round((px - g.PL) / (g.W - g.PL - g.PR) * (g.n - 1));
  return Math.max(0, Math.min(g.n - 1, i));
}

function hideSseTip(){
  const g = $('sse-hover'); if (g) g.style.display = 'none';
  renderSseHead(null);
}

function sseHover(ev){
  const svg = $('chartSse'), g = svg && svg._geo;
  if (!g) return;
  const i = sseIndexAt(ev);
  if (i == null) return;
  const vals = sseVals();
  const cx = g.PL + (g.W - g.PL - g.PR) * i / (g.n - 1);
  const cy = g.PT + (g.H - g.PT - g.PB) * (1 - (vals[i] - g.lo) / (g.hi - g.lo));
  const grp = $('sse-hover'), vline = $('sse-vline'), dot = $('sse-dot');
  const tipbg = $('sse-tipbg'), tip = $('sse-tip');
  if (!grp) return;
  grp.style.display = '';
  vline.setAttribute('x1', cx); vline.setAttribute('x2', cx);
  dot.setAttribute('cx', cx); dot.setAttribute('cy', cy);

  const label = sseDateAt(i) + '　' + vals[i].toFixed(2) + '　' + chgTxt(sseChgAt(i));
  tip.textContent = label;
  let tw = 0;
  for (const ch of label) tw += /[\u4e00-\u9fa5\uff00-\uffef]/.test(ch) ? 15.5 : 9;
  const pw = tw + 20;
  let tx = cx + 12;
  if (tx + pw > g.W - 4) tx = cx - 12 - pw;
  tip.setAttribute('x', tx + 9);
  tip.setAttribute('y', g.PT + 24);
  tipbg.setAttribute('x', tx);
  tipbg.setAttribute('y', g.PT + 4);
  tipbg.setAttribute('width', pw);
  renderSseHead(i);
}

// 顶部点位区：显示最新（默认）或锁定日的点位与涨跌率
function renderSseHead(i){
  const vals = sseVals();
  if (!vals.length) return;
  const idx = (i == null) ? vals.length - 1 : i;
  const r = sseChgAt(idx);
  $('nowSse').textContent = vals[idx].toFixed(2);
  const c = $('sseChg');
  c.textContent = chgTxt(r);
  c.style.color = chgColor(r);
  $('sseDate').textContent = sseDateAt(idx) + (idx === vals.length - 1 ? ' · 最新' : ' · 已锁定');
}

function renderSseTable(){
  const tbl = $('tblSse');
  if (!tbl) return;
  const tb = tbl.querySelector('tbody');
  const blk = D.sse;
  if (!tb || !blk || !blk.ranges){ if (tb) tb.innerHTML = ''; return; }
  const dir = r => r >= 0 ? 'up' : 'down';
  const rows = [];

  // 区间年化（CAGR）
  blk.ranges.forEach(r => {
    rows.push('<tr class="range"><td>' + r.label +
      '<span class="muted">（' + fmt(r.years, 1) + ' 年）</span></td>' +
      '<td class="num">' + fmt(r.start, 2) + '</td>' +
      '<td class="num">' + fmt(r.end, 2) + '</td>' +
      '<td class="num ' + dir(r.chg) + '">' + chgTxt(r.chg) + '</td>' +
      '<td class="num ' + dir(r.cagr) + '"><b>' + chgTxt(r.cagr) + '</b></td></tr>');
  });

  // 分年度（最新年在上）；单年不足一年时不填「年化」，避免把半年收益当年化
  blk.years.slice().reverse().forEach(y => {
    const tail = y.ytd ? '<span class="muted">（至今）</span>'
      : (y.partial ? '<span class="muted">（不完整）</span>' : '');
    const noCagr = y.ytd || y.partial;
    rows.push('<tr><td>' + y.year + tail + '</td>' +
      '<td class="num">' + fmt(y.start, 2) + '</td>' +
      '<td class="num">' + fmt(y.end, 2) + '</td>' +
      '<td class="num ' + dir(y.chg) + '">' + chgTxt(y.chg) + '</td>' +
      '<td class="num">' + (noCagr ? '<span class="muted">—</span>'
        : '<span class="' + dir(y.chg) + '">' + chgTxt(y.chg) + '</span>') + '</td></tr>');
  });
  tb.innerHTML = rows.join('');
}

function renderSse(){
  // 故障隔离：上证区块出错也不该拖垮整页（档位/决策/记录都是主功能）
  try{
    renderSseCore();
  }catch(e){
    const card = $('sseCard');
    if (card) card.style.display = 'none';
    if (window.console) console.error('[sse]', e);
  }
}

function renderSseCore(){
  const card = $('sseCard');
  if (!card) return;
  const blk = D.sse;
  if (!blk || !blk.values || !blk.values.length){ card.style.display = 'none'; return; }
  card.style.display = '';
  // 序列长度与主序列不一致（补数缺口）时不画，避免错位
  if (blk.values.length !== D.dates.length){ card.style.display = 'none'; return; }
  drawSse();
  renderSseHead(sseLock);
  renderSseTable();

  // 年化 / 阶段收益率表：默认收起，点标题展开（状态不持久化，刷新后回到收起）
  const fbtn = $('sseFoldBtn'), fbody = $('sseFoldBody');
  if (fbtn && fbody && !fbtn._bound){
    fbtn._bound = true;
    const syncFold = (open) => {
      fbtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      fbody.hidden = !open;
      const sub = fbtn.querySelector('.sub');
      if (sub) sub.textContent = open ? '点击收起' : '点开展开 · 可框选复制';
    };
    syncFold(false);
    fbtn.addEventListener('click', () => {
      syncFold(fbtn.getAttribute('aria-expanded') !== 'true');
    });
  }

  // 点位表本身也可点：点一下回到最新（解除锁定）
  const head = card.querySelector('.mini-t');
  if (head && !head._bound){
    head._bound = true;
    head.title = '点一下回到最新';
    head.addEventListener('click', () => { sseLock = null; hideSseTip(); });
  }
  $('sseHint').innerHTML =
    '走势图上悬停或点击任意一处，可看该日点位与当日涨跌；点一下锁定，再点一次解除。' +
    '区间年化 = (终点 ÷ 起点)^(1 ÷ 年数) − 1，年数按交易日回溯；分年度以上一年最后一个交易日收盘为基数，' +
    '首尾年份不满一年时标注「不完整」。' +
    '<span style="color:var(--tx3)">上证指数为价格指数（不含分红），仅作展示，不参与三票分档。</span>';

}

/* ---------- 主图（沪深300 加权PB）悬停读数 ---------- */
function onMainMove(ev){
  const svg = ev.currentTarget;
  const m = svg._chart;
  if (!m) return;
  const box = svg.getBoundingClientRect();
  const px = (ev.clientX - box.left) / box.width * m.W;
  const idx = Math.round((px - m.PL) / (m.W - m.PL - m.PR) * (m.vals.length - 1));
  if (idx < 0 || idx >= m.vals.length) return;

  const i = idx;
  const cx = m.PL + (m.W - m.PL - m.PR) * i / (m.vals.length - 1);
  const cy = m.PT + (m.H - m.PT - m.PB) * (1 - (m.vals[i] - m.lo) / (m.hi - m.lo));

  const g     = document.getElementById('chart-hover');
  const vline = document.getElementById('chart-vline');
  const dot   = document.getElementById('chart-dot');
  const tipbg = document.getElementById('chart-tipbg');
  const tip   = document.getElementById('chart-tip');
  vline.setAttribute('x1', cx);
  vline.setAttribute('x2', cx);
  dot.setAttribute('cx', cx);
  dot.setAttribute('cy', cy);

  const label = D.dates[i] + '　PB ' + m.vals[i].toFixed(4);
  tip.textContent = label;
  let tw = 0;
  for (const ch of label) tw += /[\u4e00-\u9fa5\uff00-\uffef]/.test(ch) ? 16 : 9.2;
  const pw = tw + 20;
  let tx = cx + 12;
  if (tx + pw > m.W - 4) tx = cx - 12 - pw;
  tip.setAttribute('x', tx + 9);
  tip.setAttribute('y', m.PT + 26);
  tipbg.setAttribute('x', tx);
  tipbg.setAttribute('y', m.PT + 6);
  tipbg.setAttribute('width', pw);
  g.style.display = '';
}
function onMainLeave(ev){
  const g = document.getElementById('chart-hover');
  if (g) g.style.display = 'none';
}

/* =====================================================================
 * 实时取数（L1）：页面打开即向数据源要当天的数据
 *
 * 这是「打开就是最新」的保证：
 *   - 不依赖本机 Windows 计划任务、不依赖电源状态、不依赖 Python 环境
 *   - 页面打开 → 约 1 秒内拿到当天 PB / 破净率 / ERP / 上证指数
 *   - 取不到时自动降级 L2（云端 data.json）→ L3（静态内嵌），并在页面标明来源
 * ===================================================================== */
async function refreshLive(){
  const sl = $('srcLine');
  if (!D.codes || !D.codes.hs300 || !D.codes.allA){
    SRC.level = 'L3';
    SRC.label = '静态内嵌';
    SRC.note = '本页未包含代码清单，实时层未启用';
    render();
    return;
  }
  sl.className = 'src-line loading';
  sl.innerHTML = '数据来源：正在向数据源实时取数（约 1 秒）…';
  try {
    const r = await LIVE.fetchAll({
      hs300Codes: D.codes.hs300.split(','),
      aCodes: D.codes.allA.split(',')
    });
    if (!r || r.pb === undefined || r.erp === undefined) throw new Error('返回不完整');
    liveNow = { date: r.date, pb: r.pb, below: r.below, erp: r.erp, ey: r.ey, y10: r.y10 };
    liveSse = r.sse;
    applyLiveToSeries();          // 把当天读数接到四条序列末尾（走势线跟着走）
    SRC.level = 'L1';
    SRC.label = '实时直取';
    SRC.at = new Date().toLocaleString('zh-CN', { hour12: false });
    SRC.note = r.src;
    // 同步到输入框（页面允许手改读数，实时值也要能被看到）
    $('inPb').value = r.pb.toFixed(4);
    $('inBelow').value = r.below.toFixed(2);
    $('inErp').value = r.erp.toFixed(2);
    render();
  } catch (err) {
    // 实时层失败 → 降级到云端缓存（L2）→ 再降级到静态内嵌（L3）。
    // 失败原因写进控制台，方便排查；页面上通过来源条告知用户降级到了哪一层。
    if (window.console) console.warn('[live] 实时取数失败：', err && err.message);
    await refreshFromCloud();
  }
}

/* L2：云端缓存（GitHub Actions 每日产出 data.json） */
async function refreshFromCloud(){
  const sl = $('srcLine');
  const bases = ['', './'];
  for (const base of bases){
    try {
      const url = base + 'data.json?t=' + Date.now();
      const resp = await fetch(url, { cache: 'no-store' });
      if (!resp.ok) continue;
      const j = await resp.json();
      if (!j || !j.date || j.pb === undefined) continue;
      if (j.date <= (D.latest.date || '')) {
        // 云端副本不比静态新，不采用（静态是云端生成的，本地可能更新）
        SRC.level = 'L3';
        SRC.label = '静态内嵌';
        SRC.note = '云端副本 ' + j.date + ' 不比本地新';
        render();
        return;
      }
      liveNow = { date: j.date, pb: j.pb, below: j.below, erp: j.erp, ey: j.ey, y10: j.y10 };
      if (j.sse) liveSse = j.sse;
      applyLiveToSeries();          // 同上：L2 快照也接到序列末尾
      SRC.level = 'L2';
      SRC.label = '云端缓存';
      SRC.at = j.generated || j.date;
      SRC.note = 'GitHub Actions 每日产出';
      $('inPb').value = j.pb.toFixed(4);
      $('inBelow').value = j.below.toFixed(2);
      $('inErp').value = j.erp.toFixed(2);
      render();
      return;
    } catch (e) { /* 继续下一个 base */ }
  }
  SRC.level = 'L3';
  SRC.label = '静态内嵌';
  SRC.note = '实时与云端均不可用，当前为构建时的读数';
  render();
}

['inPb','inBelow','inErp'].forEach(id => {
  $(id).addEventListener('input', render);
});

// 初始化
$('inPb').value = D.latest.pb;
$('inBelow').value = D.latest.below;
$('inErp').value = D.latest.erp;
// 日期查询初始化
fillSelects();
$('dLimit').textContent = D.dates[D.dates.length - 1];
$('dStart').textContent = D.dates[0];
// 默认选中最新交易日
(function initDateSelects(){
  const last = D.dates[D.dates.length - 1];
  $('selY').value = last.slice(0, 4);
  $('selM').value = last.slice(5, 7);
  fillDays();
  $('selD').value = last.slice(8, 10);
})();
$('selY').addEventListener('change', fillDays);
$('selM').addEventListener('change', fillDays);
setMsg('<span class="ok">✓ 当前显示最新</span>　选择年月日后点「查询该日」可回看历史；'
       + '数据区间 ' + D.dates[0] + ' ~ ' + D.dates[D.dates.length - 1] + '。');
$('btnQuery').addEventListener('click', doQuery);
$('btnLatest').addEventListener('click', backToLatest);
['selY','selM','selD'].forEach(id => {
  $(id).addEventListener('keydown', e => { if (e.key === 'Enter') doQuery(); });
});

render();

// 打开即取当天数据（约 1 秒，不阻塞页面渲染）
setTimeout(refreshLive, 60);

/* ---------- 版本自检：线上有更新的构建就自动换掉当前页面 ----------
   为什么需要：GitHub Pages 对 HTML 只给 Cache-Control: max-age=600（10 分钟），
   但微信/企业微信等内置浏览器的缓存策略更久，加上部分桌面浏览器的启发式
   缓存，用户可能连续几天看到的都是同一个旧构建——旧构建的破净率/ERP 走势
   停在它的构建日，看起来就像「数据不更新」。轮询 version.json 可以自愈。
   注意：实时层现在也会把当天读数接到走势线末尾，所以即便没升级页面，
   读数与走势也都是当天的；版本自检是为了让「历史序列」也尽快跟上。 */
async function checkVersion(){
  try{
    const resp = await fetch('version.json?t=' + Date.now(), { cache: 'no-store' });
    if (!resp.ok) return;
    const v = await resp.json();
    if (!v || !v.generated) return;
    if (D.generated && v.generated > D.generated){
      // 带版本戳重开，强制绕过浏览器缓存；新页面的 D.generated 会等于
      // version.json 的值，所以不会反复重载。
      location.replace(location.pathname + '?v=' + encodeURIComponent(v.generated));
    }
  } catch(e){ /* 版本文件取不到就静默忽略，不影响看数 */ }
}
setTimeout(checkVersion, 5000);
setInterval(checkVersion, 15 * 60 * 1000);

// 手动重新取数
$('btnReload').addEventListener('click', e => {
  e.preventDefault();
  refreshLive();
});

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
