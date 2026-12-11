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


# ---------------------------------------------------------------- 记录（落文件，跨设备可读）
RECORDS = DATA / "records.jsonl"     # 每个交易日一条决策快照
POSITIONS = DATA / "positions.csv"   # 手工维护：实际仓位变动


def load_records() -> list[dict]:
    if not RECORDS.exists():
        return []
    out: list[dict] = []
    for line in RECORDS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return sorted(out, key=lambda r: r.get("date") or "")


def upsert_record(rec: dict) -> bool:
    """按 date 主键写入决策记录，已存在则覆盖。返回是否为新增。"""
    rows = {r["date"]: r for r in load_records() if r.get("date")}
    is_new = rec["date"] not in rows
    rows[rec["date"]] = rec
    DATA.mkdir(parents=True, exist_ok=True)
    with RECORDS.open("w", encoding="utf-8") as fh:
        for d in sorted(rows):
            fh.write(json.dumps(rows[d], ensure_ascii=False) + "\n")
    return is_new


def norm_date(s: str | None) -> str:
    """把 2026/12/2、2026.12.2、2026-12-02 统一成 2026-12-02；无法识别返回空串。

    浏览器直写时用户可能用别的软件（Excel）改过 CSV，日期会被写成斜杠格式；
    不做归一化会让字符串排序把「2026/12/2」排到「2026-12-31」之后，
    使 as-of 仓位取到错误的一行。
    """
    t = (s or "").strip().replace("/", "-").replace(".", "-")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", t)
    if not m:
        return ""
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def load_positions() -> list[dict]:
    """读取手工维护的仓位变动表。列：date,position,note

    同一日期出现多行时，以文件中靠后的一行为准（与页面直写的「更新同日行」一致）。
    """
    if not POSITIONS.exists():
        return []
    out: dict[str, dict] = {}
    with POSITIONS.open("r", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            d = norm_date(r.get("date"))
            try:
                p = float(r.get("position"))
            except (TypeError, ValueError):
                continue
            if d:
                out[d] = {"date": d, "position": p,
                          "note": (r.get("note") or "").strip()}
    return [out[k] for k in sorted(out)]


def ensure_positions_file(default_pos: float) -> None:
    """确保真实仓位台账存在。只写表头，不预置任何仓位——无记录即视为「空」。"""
    if not POSITIONS.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        POSITIONS.write_text("date,position,note\n", encoding="utf-8-sig")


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


def _last_trading_day_of_month(ds: str) -> str:
    d = datetime.strptime(ds, "%Y-%m-%d").date()
    last = date(d.year + (d.month == 12), (d.month % 12) + 1, 1) - timedelta(days=1)
    while last.weekday() >= 5:
        last -= timedelta(days=1)
    return last.strftime("%Y-%m-%d")


def compute_decision(P, dates: list[str], pb: list[float], below: list[float],
                     erp: list[float], tier_daily: list[int], i: int,
                     cap: float, actual_pos: float) -> dict:
    """按主口径 5 年窗口算出第 i 天的档位、票数与目标仓位。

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

    # 跨档：与该日前一交易日的档位比较（页面同口径）
    prev_tier = tier_daily[i - 1] if i > 0 else None
    cross = prev_tier is None or prev_tier != tier

    m_end = _last_trading_day_of_month(dates[i])
    is_month_end = dates[i] >= m_end
    # 3A：没有真实仓位时不做偏离判断，只按「跨档」决定是否动作
    dev = None if actual_pos is None else actual_pos - target
    need_revert = False if dev is None else abs(dev) > P.DEV_BAND

    reasons = []
    if cross:
        reasons.append("跨档：" + (P.RULES[prev_tier - 1]["label"] if prev_tier else "无记录")
                       + " → " + P.RULES[tier - 1]["label"])
    if need_revert:
        reasons.append(f"偏离目标 {dev:+.1f}% > {P.DEV_BAND}%")

    if not is_month_end:
        action, reason = "不动作", f"非月末评估窗口（本月最后交易日 {m_end}）"
    elif actual_pos is None:
        action, reason = "不动作", "未填写金额（无法推算仓位），不做偏离判断（仅看跨档）"
    elif not reasons:
        action, reason = "不动作", f"未跨档且偏离在 {P.DEV_BAND}% 内，档内不操作"
    else:
        action, reason = "执行", "；".join(reasons)

    if actual_pos is None:
        step, new_pos = None, None
    else:
        step = max(-P.MAX_STEP, min(P.MAX_STEP, target - actual_pos))
        new_pos = actual_pos + step if action == "执行" else actual_pos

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
        "position_actual": None if actual_pos is None else round(actual_pos, 2),
        "position_after": None if new_pos is None else round(new_pos, 2),
        "is_month_end": is_month_end,
        "prev_tier": prev_tier,
        "cross_tier": cross,
        "deviation": None if dev is None else round(dev, 1),
        "action": action,
        "reason": reason,
    }



def detect_gaps(P=None) -> list[str]:
    """检测三条序列相对交易日历的空洞（返回需补的交易日列表）。

    交易日来源：新浪日历（非东财，封锁期间也能用）；18:00 前的当天
    视为盘中、不计入缺失（与 last_complete_trading_day 同口径）。
    """
    import akshare as ak
    cal = [str(x) for x in ak.calendar_trade_date_hist_sina()["trade_date"].tolist()]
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
    rows = P.build_history(hs_stocks, years, verbose=False)
    pb_map = {r["date"]: r for r in rows}
    erp_map = {}
    try:
        _, er = P.build_extra_history(hs_stocks, hs_codes, years=years, verbose=False)
        erp_map = {r["date"]: r for r in er}
    except Exception as ee:
        print(f"  [补数] ERP 重建失败（{type(ee).__name__}: {str(ee)[:100]}）", flush=True)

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


def rebuild_records(P, dates: list[str], pb: list[float], below: list[float],
                    erp: list[float], daily: list[int], positions: list[dict]) -> int:
    """按当前参数重算 records.jsonl 中【已存在】的记录（不新增日期）。

    实际仓位按 as-of 取「该日期及之前最近一条」；没有则视为无仓位（3A）。
    """
    recs = load_records()
    if not recs:
        return 0
    idx = {d: i for i, d in enumerate(dates)}
    pos_sorted = sorted(positions, key=lambda x: x["date"])
    n = 0
    for rec in recs:
        d = rec.get("date")
        i = idx.get(d)
        if i is None:
            continue
        ap = None
        for item in pos_sorted:
            if item["date"] <= d:
                ap = item["position"]
        dec = compute_decision(P, dates, pb, below, erp, daily, i, cap=75.0, actual_pos=ap)
        upsert_record(dec)
        n += 1
    return n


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
        "maxStep": P.MAX_STEP,
        "devBand": P.DEV_BAND,
        "defaultPosition": P.DEFAULT_POSITION,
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

    # 历史档位（按主口径 5 年窗口逐日定档）：逐日数组 + 切换点列表
    daily = build_tier_daily(P, dates, payload["pb"])
    payload["tierDaily"] = daily
    payload["tierHistory"] = compress_tier_history(P, dates, payload["pb"], daily)

    # ---- 决策记录：每个交易日写一条，落 records.jsonl（跨设备可读）
    ensure_positions_file(P.DEFAULT_POSITION)
    positions = load_positions()
    # 只取「最新日期」的一条作为实际仓位；没有则为空（3A）
    actual_pos = positions[-1]["position"] if positions else None

    i_last = len(dates) - 1
    dec = compute_decision(P, dates, payload["pb"], payload["below"], payload["erp"],
                           daily, i_last, cap=75.0, actual_pos=actual_pos)
    is_new = upsert_record(dec)
    print(f"  决策记录：{dec['date']} 档位={dec['label']} "
          f"票数={dec['votes']}/3 目标={dec['target']}% 动作={dec['action']}"
          f"{'（新增）' if is_new else '（已存在，覆盖）'}")

    # 5B：用当前参数（cap=75 + as-of 仓位）重算已有历史记录
    try:
        rebuilt = rebuild_records(P, dates, payload["pb"], payload["below"],
                                  payload["erp"], daily, positions)
        if rebuilt:
            print(f"  历史记录重算：{rebuilt} 条")
    except Exception as exc:                       # noqa: BLE001
        print(f"  [警告] 历史记录重算失败：{exc}")

    payload["records"] = load_records()
    payload["positions"] = positions
    payload["currentPosition"] = actual_pos
    payload["today"] = dec

    # 附加信息：样本量、分位参考线
    payload["meta"] = {
        "pbN": len(payload["pb"]),
        "range": f"{dates[0]} ~ {dates[-1]}",
    }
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
    """把逐日档位压缩成切换点，并记录每段持续交易日数。

    滚动窗口分位在档界附近会来回抖动（1.54 与 1.55 之间就会换档），
    因此每段都带 days 字段，前端可据此区分「实质切换」与「边界抖动」。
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
    target.write_text(html, encoding="utf-8")
    return target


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
/* 本期动作已移到「本期动作」卡片，此行为其数值头 */
.act-head{display:flex;align-items:baseline;gap:16px;flex-wrap:wrap;margin-bottom:10px}
.act-head .meta{margin-top:0;font-size:13.5px}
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
.hero .box.main .click-hint{color:#cfe8ee;font-size:13.5px;font-weight:500;opacity:1}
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
.click-hint{font-size:12px;color:var(--tx3);margin-top:8px;opacity:.7}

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
/* 仓位比例分配：输入框内所有字符为白色 */
#allocCard .field input{color:#fff;font-size:16.5px;letter-spacing:0}
#allocCard .field input::placeholder{color:rgba(232,246,242,.35)}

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

/* ---------- 档位历史表 ---------- */
.seg-tbl{font-size:14px}
.seg-tbl th{position:sticky;top:0;background:#062f2b;z-index:1}
.seg-tbl td{padding:7px 9px;font-size:13.5px}
.seg-tbl tbody tr:hover{background:rgba(45,212,191,.07)}
.seg-tbl .dur{color:var(--tx3);font-size:12.5px}
.seg-tbl .long{font-weight:700;color:var(--peacock-l)}
.chip-sm{display:inline-block;font-size:12px;font-weight:700;padding:1.5px 7px;
  border-radius:3px;white-space:nowrap}
.scroll{max-height:340px;overflow-y:auto;border:1px solid var(--line);border-radius:8px;
  background:var(--sink)}
.scroll::-webkit-scrollbar{width:8px}
.scroll::-webkit-scrollbar-thumb{background:rgba(45,212,191,.35);border-radius:4px}
.scroll::-webkit-scrollbar-track{background:rgba(0,0,0,.2)}

/* ---------- 决策记录表 ---------- */
.rec-wrap{max-height:330px;overflow-y:auto;border:1px solid var(--line);border-radius:8px;
  background:var(--sink)}
.rec-wrap::-webkit-scrollbar{width:8px}
.rec-wrap::-webkit-scrollbar-thumb{background:rgba(45,212,191,.35);border-radius:4px}
.rec-tbl th{position:sticky;top:0;background:#062f2b;z-index:1;font-size:12px;padding:7px 8px}
.rec-tbl td{padding:7px 8px;font-size:13.5px;white-space:nowrap}
.rec-tbl tbody tr:hover{background:rgba(45,212,191,.07)}
.rec-tbl td.num{font-size:14.5px;font-weight:600;letter-spacing:-.2px}
.rec-tbl .chk{display:none;width:38px;text-align:center}
.rec-tbl.edit .chk{display:table-cell}
.rec-tbl .chk input{width:15px;height:15px;accent-color:var(--peacock);cursor:pointer;
  vertical-align:middle}
.mini-btn{font-family:var(--song);font-size:12px;font-weight:700;padding:3px 11px;
  border-radius:5px;cursor:pointer;border:1px solid var(--line);background:var(--sink);
  color:var(--tx2);letter-spacing:.4px;transition:.15s}
.mini-btn:hover{border-color:var(--peacock);color:var(--peacock-l)}
.mini-btn.danger{border-color:rgba(255,107,107,.42);color:#ff9b93}
.mini-btn.danger:hover{background:rgba(255,107,107,.13);border-color:#ff6b6b}
.rec-tbl .act-do{color:var(--peacock-l);font-weight:800}
.rec-tbl .act-no{color:var(--tx3);font-weight:600}

/* ---------- 小图 ---------- */
/* 仓位比例分配表：孔雀绿系表头 + 分栏 + 突出权益格 */
.alloc-tbl{width:100%;border-collapse:separate;border-spacing:0;margin-top:14px;
  border:1px solid rgba(45,212,191,.28);border-radius:9px;overflow:hidden;
  background:var(--sink);box-shadow:inset 0 1px 0 rgba(255,255,255,.03)}
.alloc-tbl th{font-size:13px;color:var(--peacock-l);font-weight:700;letter-spacing:1px;
  padding:9px 6px;text-align:center;
  background:linear-gradient(180deg,rgba(45,212,191,.17),rgba(45,212,191,.06));
  border-bottom:1px solid rgba(45,212,191,.26)}
.alloc-tbl th:first-child{border-left:none}
.alloc-tbl th + th{border-left:1px solid rgba(126,224,206,.12)}
.alloc-tbl td{text-align:center;padding:12px 6px;color:var(--tx);
  background:rgba(0,0,0,.10);border-bottom:1px solid rgba(126,224,206,.07)}
.alloc-tbl td + td{border-left:1px solid rgba(126,224,206,.12)}
.alloc-tbl td .v{display:block;font-size:21px;font-weight:900;line-height:1.2;letter-spacing:-.4px}
.alloc-tbl td .cap{display:block;font-size:11.5px;font-weight:400;color:var(--tx3);
  margin-top:3px;letter-spacing:.8px}
.alloc-tbl td.eq{background:rgba(255,82,82,.08)}
.alloc-tbl td.eq .v{color:#ff5252}
.alloc-tbl td.eq .cap{color:#d89a9a}
.alloc-actions{display:flex;gap:9px;align-items:center;margin-top:12px;flex-wrap:wrap}
.alloc-actions button{font-family:var(--song);font-size:13px;font-weight:700;padding:6px 16px;
  border-radius:6px;cursor:pointer;border:1px solid var(--line);background:var(--sink);
  color:var(--tx2);letter-spacing:.5px;transition:.15s}
.alloc-actions button:hover{border-color:var(--peacock);color:var(--peacock-l)}
.alloc-actions button.on{background:var(--peacock);border-color:var(--peacock);color:#04231f}
.alloc-actions button.on.draft{background:#3d5a55;border-color:#3d5a55;color:var(--peacock-l)}
.alloc-status{font-size:12.5px;color:var(--tx3);margin-top:7px;line-height:1.6}
.alloc-status b{color:var(--peacock-l)}
.mini-wrap{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:900px){.mini-wrap{grid-template-columns:1fr}}
.chart.mini{height:auto;cursor:crosshair}
.mini-box{position:relative}
.mini-t{font-size:16px;font-weight:800;color:var(--tx);margin-bottom:6px;
  display:flex;justify-content:space-between;align-items:baseline;letter-spacing:.6px}
.mini-t .now{font-family:var(--song);font-weight:900;color:var(--red);font-size:23px}
.seg-tools{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
.seg-tools button{font-size:13px;padding:4px 12px;border-radius:5px;cursor:pointer;
  border:1px solid var(--line);background:var(--sink);color:var(--tx2);font-weight:600;
  font-family:var(--song);transition:.15s;letter-spacing:.4px}
.seg-tools button:hover{border-color:var(--peacock);color:var(--peacock-l)}
.seg-tools button.on{background:var(--peacock);border-color:var(--peacock);
  color:#04231f;font-weight:800}
.seg-count{font-size:12.5px;color:var(--tx3);font-family:var(--song);margin-left:auto}
.mark{font-weight:700}
.y{color:var(--ok)} .n{color:var(--no)}
.mono{font-family:var(--song)}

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

/* ---------- 动作 ---------- */
.action{display:flex;align-items:center;gap:12px;padding:12px 14px;border-radius:8px;
  background:var(--sink);border-left:3px solid var(--tx3)}
.action.go{background:rgba(45,212,191,.12);border-left-color:var(--peacock)}
.action.stop{background:var(--sink2);border-left-color:var(--tx3)}
.action .at{font-size:17px;font-weight:700;letter-spacing:.8px}
.action .ad{font-size:13.5px;color:var(--tx2);margin-top:2px}

.notes{margin-top:12px}
.note{display:flex;gap:8px;font-size:13.5px;color:var(--tx2);padding:7px 0;
  border-top:1px dashed var(--line)}
.note .i{color:var(--t3);font-weight:700;flex-shrink:0}

footer{text-align:center;font-size:12.5px;color:var(--tx3);margin-top:26px;line-height:1.9}
footer b{color:var(--tx2)}
</style>
</head>
<body>
<div class="wrap">

<header>
  <h1>权益配置-三票分档制</h1>
  <div class="sub">数据至 <b id="asOf">–</b> · 生成于 <b id="gen">–</b> · 序列 <b id="nDays">–</b> 个交易日</div>
</header>

<!-- 顶部三数 -->
<div class="hero">
  <div class="box main">
    <div class="k">建议权益仓位</div>
    <div class="tier-chip" id="tierChip">–</div>
    <div class="v big" id="posMain">–<small>%</small></div>
    <div class="meta" id="posMeta">–</div>
    <div class="click-hint">点击数字 = 标记为本期已执行</div>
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

<!-- 仓位比例分配 -->
<div class="card" id="allocCard">
  <div class="card-h"><h2>仓位比例分配</h2><span class="badge" id="allocBadge">权益仓位来源</span></div>
  <div class="inputs">
    <div class="field">
      <label>权益金额</label>
      <input id="inEq" type="text" inputmode="decimal" value="30"
             title="可直接输入数字，或输入 =110+(2*5/4) 后回车计算">
    </div>
    <div class="field">
      <label>非权益金额</label>
      <input id="inNonEq" type="text" inputmode="decimal" value="70"
             title="可直接输入数字，或输入 =110+(2*5/4) 后回车计算">
    </div>
    <div class="field">
      <label>其他</label>
      <input id="inOther" type="text" inputmode="decimal" value="0"
             title="可直接输入数字，或输入 =110+(2*5/4) 后回车计算">
    </div>
  </div>
  <table class="alloc-tbl" style="margin-top:12px">
    <thead><tr>
      <th>权益仓位</th><th>非权益仓位</th><th>其他</th>
    </tr></thead>
    <tbody><tr id="allocRow"></tr></tbody>
  </table>
  <div class="alloc-actions">
    <button id="btnDraft" class="draft">确认草稿</button>
    <button id="btnConfirm" class="on">确认</button>
  </div>
  <div class="alloc-status" id="allocStatus">–</div>
  <div class="hint" id="allocHint">权益仓理由上方<b>三项金额直接推算</b>（权益 ÷ 三项合计），它是当前权益仓位的<b>唯一来源</b>，用于本期动作、偏离判断与决策记录。金额填元、万元或百分比都行，页面只取比例；三项全为 0 时不做偏离判断（只看跨档）。输入框支持四则运算：输入 <b>=110+(2*5/4)</b> 后回车，结果保留两位小数。确认后点<b>「写入 positions.csv」</b>（首次会让你选一次 data 目录），之后每次保存都直接写盘；日期重复时覆盖同日行。<b>直写不可用时</b>（提示「目录无效」等），点<b>「下载 positions.csv」</b>把表格存到本地，覆盖项目里的 data\positions.csv，再跑一次刷新即可。</div>
  <div class="hint" style="margin-top:14px;letter-spacing:1px">仓位台账（positions.csv，按交易日）</div>
  <table class="alloc-tbl" style="margin-top:8px">
    <thead><tr><th style="width:55%">日期</th><th>当前权益仓位</th></tr></thead>
    <tbody id="realPosRows"><tr><td colspan="2" style="color:var(--tx3)">暂无记录</td></tr></tbody>
  </table>
  <div class="alloc-actions" style="margin-top:10px">
    <button id="btnSavePos" class="on">写入 positions.csv</button>
    <button id="btnDownloadPos">下载 positions.csv</button>
    <button id="btnPickDir">改目录</button>
    <span class="cap" id="csvLinkState" style="align-self:center;margin-left:2px">未连接</span>
  </div>
  <div class="alloc-status" id="posCsvHint" style="display:none"></div>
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

<!-- 档位变化历史 -->
<div class="card">
  <div class="card-h"><h2>历史档位变化</h2><span class="badge">按 5 年窗口逐日定档</span></div>
  <div class="seg-tools">
    <button id="segAll">全部片段</button>
    <button id="segMajor" class="on">仅实质切换 ≥10 日</button>
    <span class="seg-count" id="segCount">–</span>
  </div>
  <div class="scroll">
    <table class="seg-tbl">
      <thead><tr>
        <th>起始</th><th>结束</th><th>档位</th><th class="num">持续</th><th class="num">起始 PB</th>
      </tr></thead>
      <tbody id="tblSeg"></tbody>
    </table>
  </div>
  <div class="hint">滚动分位在档界附近会来回抖动（PB 1.54 与 1.55 之间就会换档），
    因此默认只显示持续 ≥10 个交易日的片段；点「全部片段」可看完整序列。</div>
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

<!-- 动作 -->
<div class="card">
  <div class="card-h"><h2>本期动作</h2><span class="badge">月末看 · 跨档动 · ≤5%</span></div>
  <div class="act-head">
    <div class="v mid" id="actMain">–</div>
    <div class="meta" id="actMeta">–</div>
  </div>
  <div class="action" id="actBox">
    <div>
      <div class="at" id="actTitle">–</div>
      <div class="ad" id="actDesc">–</div>
    </div>
  </div>
  <table style="margin-top:12px">
    <tbody id="tblAct"></tbody>
  </table>
</div>

<!-- 决策记录 -->
<div class="card">
  <div class="card-h"><h2>决策记录</h2>
    <button class="mini-btn" id="btnRecEdit">编辑</button>
    <button class="mini-btn danger" id="btnRecDel" style="display:none">确认删除</button>
    <button class="mini-btn" id="btnRecCancel" style="display:none">取消</button>
  </div>
  <div class="rec-wrap">
    <table class="rec-tbl">
      <thead><tr>
        <th>日期</th>
        <th class="num">PB</th>
        <th class="num">破净率</th>
        <th class="num">ERP</th>
        <th class="num">PB分位</th>
        <th>档位</th>
        <th class="num">实际</th>
        <th class="num">目标</th>
        <th>动作</th>
        <th class="chk">勾选</th>
      </tr></thead>
      <tbody id="tblRec"></tbody>
    </table>
  </div>
  <div class="hint" id="recHint"></div>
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
  <span style="opacity:.7">决策记录存于 data/records.jsonl；实际仓位存于 data/positions.csv，由页面「写入 positions.csv」直接写盘（首次选一次 data 目录，之后免选），换电脑可读。</span>
</footer>

</div>

<script>
const D = __DATA__;

/* ---------- 工具 ---------- */
const $ = id => document.getElementById(id);
const fmt = (v, n) => (v === null || v === undefined || isNaN(v)) ? '–' : v.toFixed(n);

/* ---------- 本机状态：仓位确认 / 决策记录删除 ---------- */
const LS_ALLOC   = 'ashare_alloc_v1';
const LS_DEL     = 'ashare_rec_deleted_v1';
const LS_REALPOS = 'ashare_realpos_v1';
let allocConfirmed = false;      // false=草稿，true=已确认（写入决策记录「实际」列）
let allocSavedAt   = null;
let recDeleted     = new Set();  // 编辑模式删除的记录日期
let recEditMode    = false;

/* ---------- 四则运算表达式解析（不支持 eval，递归下降） ---------- */
function calcExpr(src){
  let t = src.trim();
  if (t[0] === '=') t = t.slice(1).trim();
  if (!t) throw new Error('表达式为空');
  let i = 0;
  const ws = () => { while (i < t.length && /\s/.test(t[i])) i++; };
  function factor(){
    ws();
    if (t[i] === '+'){ i++; return factor(); }
    if (t[i] === '-'){ i++; return -factor(); }
    if (t[i] === '('){
      i++; const v = expr(); ws();
      if (t[i] !== ')') throw new Error('括号不匹配');
      i++; return v;
    }
    const m = /^(?:\d+(?:\.\d*)?|\.\d+)/.exec(t.slice(i));
    if (!m) throw new Error('无法识别的字符：' + t[i]);
    i += m[0].length;
    return parseFloat(m[0]);
  }
  function term(){
    let v = factor(); ws();
    while (i < t.length && (t[i] === '*' || t[i] === '/')){
      const op = t[i++], r = factor();
      v = (op === '*') ? v * r : v / r; ws();
    }
    return v;
  }
  function expr(){
    let v = term(); ws();
    while (i < t.length && (t[i] === '+' || t[i] === '-')){
      const op = t[i++], r = term();
      v = (op === '+') ? v + r : v - r; ws();
    }
    return v;
  }
  const v = expr(); ws();
  if (i < t.length) throw new Error('多余字符：' + t.slice(i));
  if (!isFinite(v)) throw new Error('除数为 0 或结果溢出');
  return v;
}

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

function activeDate(){ return queryDate || D.latest.date; }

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
  return { date: ds, pb: D.pb[i], below: D.below[i], erp: D.erp[i], tier: D.tierDaily[i] };
}

// 该日的前一个交易日的档位（用于跨档判断）
function prevDayTier(ds){
  const i = idxOfDate(ds);
  return i > 0 ? D.tierDaily[i - 1] : null;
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
  $('inPb').value = D.latest.pb;
  $('inBelow').value = D.latest.below;
  $('inErp').value = D.latest.erp;
  $('modeBadge').textContent = '最新';
  $('modeBadge').style.background = '';
  $('modeBadge').style.color = '';
  $('modeBadge').style.borderColor = '';
  setMsg('<span class="ok">✓ 已回到最新</span>　当前为最新记录（' + D.latest.src +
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

/* ---------- 仓位比例分配（权益仓位唯一来源） ---------- */
function allocAmounts(){
  const eq  = parseFloat($('inEq').value)    || 0;
  const ne  = parseFloat($('inNonEq').value) || 0;
  const ot  = parseFloat($('inOther').value) || 0;
  return { eq, ne, ot, sum: eq + ne + ot };
}
// 当前权益仓位比例（0~100）；三项全为 0 时按 0 计
function equityRatio(){
  const a = allocAmounts();
  return a.sum > 0 ? a.eq / a.sum * 100 : 0;
}

/* ---------- 权益仓位（由三项金额推算，是当前仓位的唯一来源） ---------- */
let realPosLocal = [];           // 本机已确认但未落盘的行 [{date, position}]

function latestTradingDay(){ return D.dates[D.dates.length - 1]; }

function realPosHistory(){
  const map = new Map();
  (D.positions || []).forEach(p => {
    if (p && p.date && p.position != null)
      map.set(p.date, { date: p.date, position: Number(p.position), saved: true });
  });
  realPosLocal.forEach(p => map.set(p.date, { date: p.date, position: Number(p.position), saved: false }));
  return Array.from(map.values()).sort((a, b) => a.date < b.date ? -1 : 1);
}

// 当前权益仓位 = 三项金额推算的比例（0~100）；三项全为 0 时视为未填
function currentRealPos(){
  const a = allocAmounts();
  return a.sum > 0 ? a.eq / a.sum * 100 : null;
}

function renderRealPos(){
  const tb = $('realPosRows');
  if (!tb) return;
  const rows = realPosHistory();
  if (!rows.length){
    tb.innerHTML = '<tr><td colspan="2" style="color:var(--tx3)">暂无记录</td></tr>';
    return;
  }
  tb.innerHTML = rows.slice().reverse().map(p =>
    '<tr><td>' + p.date + '</td><td><span class="v">' + fmt(p.position, 2) + '%</span>' +
    (p.saved ? '' : '<span class="cap">未落盘</span>') + '</td></tr>').join('');
}
function renderAlloc(){
  const a = allocAmounts();
  const pct = a.sum > 0 ? [a.eq, a.ne, a.ot].map(v => v / a.sum * 100) : [0, 0, 0];
  const cap = ['权益仓位比例', '非权益仓位比例', '其他比例'];
  $('allocRow').innerHTML = pct.map((v, i) =>
    '<td' + (i === 0 ? ' class="eq"' : '') + '><span class="v">' + fmt(v, 2) +
    '%</span><span class="cap">' + cap[i] + '</span></td>').join('');
  $('allocBadge').textContent = '权益 ' + fmt(pct[0], 2) + '%' + (allocConfirmed ? ' · 已确认' : ' · 草稿');
  $('allocStatus').innerHTML = a.sum > 0
    ? (allocConfirmed
        ? '<b>已确认</b>：权益仓位 <b>' + fmt(pct[0], 2) + '%</b> 已写入决策记录「实际」列并保存在本机' +
          (allocSavedAt ? '（' + allocSavedAt + '）' : '') + '。'
        : '<b>草稿</b>：权益仓位 ' + fmt(pct[0], 2) + '% 仅用于试算，不写入决策记录「实际」列。')
    : '<b>未填金额</b>：三项金额全为 0，无法推算权益仓位，偏离判断与记录写入都会跳过。';
  $('btnDraft').classList.toggle('on', !allocConfirmed);
  $('btnConfirm').classList.toggle('on', allocConfirmed);
}

/* ---------- 决策 ---------- */
function decide(){
  const pb = parseFloat($('inPb').value);
  const below = parseFloat($('inBelow').value);
  const erp = parseFloat($('inErp').value);
  const pos = currentRealPos();            // 当前权益仓位 = 金额推算（三项全 0 时为 null）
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
  const target = Math.min(main.target, capEff);    // 最终建议
  const capped = main.target > capEff;

  const mEnd = lastTradingDayOfMonth(today);
  const isMonthEnd = today >= mEnd;
  // 跨档判断统一口径：与该日「前一交易日」的档位比较。
  // 不再读 localStorage —— 记录落文件（records.jsonl），换电脑也能复现。
  const lookback = queryDate !== null;
  const pTier = prevDayTier(today);
  const prev = pTier ? { tier: pTier } : null;
  const crossTier = !prev || prev.tier !== main.tier;
  const dev = pos === null ? null : pos - target;
  const needRevert = dev === null ? false : Math.abs(dev) > D.devBand;

  const reasons = [];
  if (crossTier) reasons.push('跨档（' + (prev ? D.rules[prev.tier - 1].label : '无记录') + ' → ' + D.rules[main.tier - 1].label + '）');
  if (needRevert) reasons.push('偏离目标 ' + (dev >= 0 ? '+' : '') + dev.toFixed(1) + '% > ' + D.devBand + '%');

  let doAct = false, actTitle, actDesc;
  if (!isMonthEnd){ actTitle = '不动作'; actDesc = '非月末评估窗口（本月最后交易日 ' + mEnd + '）'; }
  else if (!reasons.length){ actTitle = '不动作'; actDesc = '未跨档且偏离在 ' + D.devBand + '% 内，档内不操作'; }
  else { doAct = true; actTitle = '执行'; actDesc = reasons.join('；'); }

  const delta = pos === null ? null : target - pos;
  const step = pos === null ? null : Math.max(-D.maxStep, Math.min(D.maxStep, delta));
  const newPos = (pos === null || !doAct) ? pos : pos + step;
  const remain = (pos === null || newPos === null) ? null : target - newPos;
  const periods = (delta === null || delta === 0) ? 0 : Math.ceil(Math.abs(delta) / D.maxStep);

  // 三窗口多数
  const tally = {};
  wins.forEach(w => tally[w.tier] = (tally[w.tier] || 0) + 1);
  const majorTier = Object.entries(tally).sort((a, b) => b[1] - a[1] || b[0] - a[0])[0][0];
  const consistent = Object.keys(tally).length === 1;
  const consTarget = Math.min(Math.min(...wins.map(w => w.target)), capEff);

  return { pb, below, erp, pos, cap: capEff, today, wins, main, band, tableTarget, target, capped,
           isMonthEnd, mEnd, crossTier, prev, dev, needRevert, doAct, actTitle, actDesc,
           delta, step, newPos, remain, periods, majorTier, consistent, consTarget,
           pbTier, conflict, lookback };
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
  renderAlloc();          // 按三项金额算权益占比并刷新分配表
  renderRealPos();        // 仓位台账（positions.csv）
  const r = decide();

  // 头部
  $('asOf').textContent = r.lookback ? r.today : D.asOf;
  $('gen').textContent = D.generated;
  $('nDays').textContent = D.dates.length;
  $('srcBadge').textContent = r.lookback
    ? '回看 ' + r.today + ' · 序列读数'
    : D.latest.src;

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

  const hasPos = (r.pos !== null && r.step !== null);
  const stepTxt = hasPos ? ((r.step >= 0 ? '+' : '') + r.step.toFixed(0) + '%') : '–';
  $('actMain').textContent = hasPos ? (r.doAct ? stepTxt : '不动') : '–';
  $('actMain').style.color = (hasPos && r.doAct) ? 'var(--ok)' : 'var(--tx3)';
  $('actMeta').textContent = !hasPos
    ? '未填金额（无法推算仓位）：不做偏离判断（仅看跨档），填入金额后自动计算'
    : (r.doAct
        ? '执行后 ' + fmt(r.newPos, 0) + '%（原 ' + fmt(r.pos, 0) + '%）'
        : (Math.abs(r.step) < 0.05 ? '已在目标' : '若执行 ' + stepTxt + ' → ' + fmt(r.pos + r.step, 0) + '%'));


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

  // 动作
  const box = $('actBox');
  box.className = 'action ' + (r.doAct ? 'go' : 'stop');
  $('actTitle').textContent = r.actTitle;
  $('actTitle').style.color = r.doAct ? 'var(--ok)' : 'var(--tx)';
  $('actDesc').textContent = r.actDesc;
  $('tblAct').innerHTML = [
    [r.lookback ? '前日档位' : '跨档判断',
      (r.prev ? D.rules[r.prev.tier - 1].label : '无记录') + ' → ' + D.rules[r.main.tier - 1].label,
      r.crossTier ? '✅ 跨档' : '❌ 同档'],
    ['偏离判断', (r.lookback ? '假设持仓 ' : '现仓 ') + fmt(r.pos, 0) + '% − 目标 ' + fmt(r.target, 0) + '% = ' +
      (r.dev >= 0 ? '+' : '') + r.dev.toFixed(1) + '%',
      r.needRevert ? '✅ 需回归' : '❌ 5% 内'],
    ['单次上限', (r.doAct ? (r.step >= 0 ? '+' : '') + r.step.toFixed(1) + '% → ' +
      fmt(r.newPos, 0) + '%' : '本期不动作'),
      '≤ ' + D.maxStep + '%']
  ].map(row => '<tr><td class="lbl" style="width:26%">' + row[0] + '</td>' +
    '<td style="width:44%">' + row[1] + '</td><td style="width:30%">' + row[2] + '</td></tr>').join('');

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
  renderSegments();

  // 提醒
  const notes = [];
  if (D.latest && D.latest.intraday) notes.push('⏱ 当前为盘中读数（' + D.latest.src +
    '），尚未纳入统计：按规则只采用 18:00 后的收盘数据入库，因此下方档位、' +
    '分位与决策记录仍基于 ' + D.asOf + ' 的收盘数据。');
  if (r.conflict) notes.push('⚠ 绝对值与分位冲突：PB ' + r.pb.toFixed(4) +
    ' 按绝对值属「' + D.rules[r.pbTier - 1].label + '」，但分位 ' + fmt(r.main.pbPct, 1) +
    '% 属「' + D.rules[r.main.tier - 1].label + '」。按规则三以分位为准——' +
    '分位会自动适应估值尺子的缩短，绝对值不会。');
  if (r.lookback) notes.push('回看模式：以下为 ' + r.today +
    ' 当日的档位与仓位建议，用于复盘。跨档判断取该日的前一交易日档位，' +
    '不涉及你当前的真实持仓。');
  else if (!r.isMonthEnd) notes.push('今日非月末（本月最后交易日 ' + r.mEnd + '），以上为推演，不产生实际调仓动作。');
  if (!r.consistent) notes.push('三窗口跨档，档位不稳健。主口径按 5 年取 ' + fmt(r.target, 0) +
    '%，保守口径 ' + fmt(r.consTarget, 0) + '%。');
  if (r.main.eff !== r.main.tier) notes.push('0 票触发降档：分位定档「' +
    D.rules[r.main.tier - 1].label + '」，执行档「' + D.rules[r.main.eff - 1].label + '」。');
  if (Math.abs(r.remain) > 0.05 && r.doAct) notes.push('按每次 ≤' + D.maxStep + '% 节奏，还需 ' +
    r.periods + ' 期到目标。');
  $('notesCard').style.display = notes.length ? '' : 'none';
  $('notes').innerHTML = notes.map((n, i) =>
    '<div class="note"><span class="i">' + (i + 1) + '</span><span>' + n + '</span></div>').join('');

  drawChart(r);
  renderRecords();      // 决策记录「实际」列随权益占比实时刷新
}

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

function sseVals(){ return (D.sse && D.sse.values) || []; }
function sseChgAt(i){
  const v = sseVals();
  if (i <= 0 || !v[i - 1]) return null;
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
    s += '<text x="' + xx + '" y="' + (H - 8) + '" text-anchor="' + anchor + '" font-size="13" ' +
         'fill="#8cb8ad" font-family="' + FF + '">' + D.dates[i].slice(0, 4) + '</text>';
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

  const label = D.dates[i] + '　' + vals[i].toFixed(2) + '　' + chgTxt(sseChgAt(i));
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
  $('sseDate').textContent = D.dates[idx] + (idx === vals.length - 1 ? ' · 最新' : ' · 已锁定');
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

/* ---------- 历史档位片段 ---------- */
let segFilter = 'major';   // 'major' | 'all'

function renderSegments(){
  const rows = D.tierHistory.filter(s => segFilter === 'all' || s.days >= 10);
  const total = D.tierHistory.length;
  $('segCount').textContent = '显示 ' + rows.length + ' / ' + total + ' 段';
  $('segAll').className = segFilter === 'all' ? 'on' : '';
  $('segMajor').className = segFilter === 'major' ? 'on' : '';

  // 最新的排前面
  const view = rows.slice().reverse();
  $('tblSeg').innerHTML = view.map(s =>
    '<tr>' +
    '<td class="mono">' + s.date + '</td>' +
    '<td class="mono" style="color:var(--tx3)">' + s.end + '</td>' +
    '<td><span class="chip-sm" style="background:' + TIER_BG[s.tier] +
      ';color:' + TIER_FG_TBL[s.tier] + '">' + s.label + '</span></td>' +
    '<td class="num dur' + (s.days >= 60 ? ' long' : '') + '">' + s.days + ' 日</td>' +
    '<td class="num">' + s.pb.toFixed(4) + '</td></tr>'
  ).join('');
}

$('segAll').addEventListener('click', () => { segFilter = 'all'; renderSegments(); });
$('segMajor').addEventListener('click', () => { segFilter = 'major'; renderSegments(); });

/* ---------- 决策记录表 ---------- */
function renderRecords(){
  const all = (D.records || []).filter(r => !recDeleted.has(r.date));
  const recs = all.slice().reverse();   // 最新在前
  const tb = $('tblRec');
  document.querySelector('.rec-tbl').classList.toggle('edit', recEditMode);
  if (!recs.length){
    tb.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--tx3);padding:18px">' +
      '暂无记录，运行一次构建脚本后生成</td></tr>';
    $('recHint').textContent = '每个交易日构建时会自动追加一条，落盘到 data/records.jsonl。';
    return;
  }
  tb.innerHTML = recs.map(r => {
    const t = r.tier || 3;
    const doIt = r.action === '执行';
    const rpNow = currentRealPos();
    const ratio = (rpNow === null ? '–' : fmt(rpNow, 2) + '%');
    const actual = allocConfirmed ? ratio
      : (r.position_actual != null ? Number(r.position_actual).toFixed(2) + '%' : '–');
    const tip = allocConfirmed ? '已确认权益仓位 ' + ratio
      : (r.position_actual != null ? '历史记录 ' + Number(r.position_actual).toFixed(2) + '%' : '无历史记录');
    return '<tr>' +
      '<td class="mono">' + r.date + '</td>' +
      '<td class="num">' + Number(r.pb).toFixed(4) + '</td>' +
      '<td class="num">' + Number(r.below).toFixed(2) + '%</td>' +
      '<td class="num">' + Number(r.erp).toFixed(2) + '%</td>' +
      '<td class="num">' + (r.pb_pctl_5y != null ? Number(r.pb_pctl_5y).toFixed(1) + '%' : '–') + '</td>' +
      '<td><span class="chip-sm" style="background:' + TIER_BG[t] +
        ';color:' + TIER_FG_TBL[t] + '">' + (r.label || '') + '</span></td>' +
      '<td class="num" title="' + tip + '">' + actual + '</td>' +
      '<td class="num">' + Number(r.target).toFixed(0) + '%</td>' +
      '<td class="' + (doIt ? 'act-do' : 'act-no') + '">' + r.action + '</td>' +
      '<td class="chk"><input type="checkbox" class="rec-chk" data-date="' + r.date + '"></td>' +
      '</tr>';
  }).join('');

  const last = all[all.length - 1];
  if (last){
    $('recHint').textContent = recEditMode
      ? '编辑模式：勾选后可单选/多选，点「确认删除」移除所选记录；删除仅在本机浏览器生效，不影响 data/records.jsonl。'
      : '最近一条：' + last.date + ' 判「' + last.label + '」→ ' + last.action +
        '（' + last.reason + '）。「实际」列' +
        (allocConfirmed ? '显示已确认的权益占比。' : '显示历史实际仓位（草稿不写入）。');
  }
}

['inPb','inBelow','inErp','inEq','inNonEq','inOther'].forEach(id => {
  $(id).addEventListener('input', render);
});

// 金额输入框：支持 =110+(2*5/4) 这类四则运算，回车出结果（两位小数）
['inEq','inNonEq','inOther'].forEach(id => {
  const el = $(id);
  const commit = () => {
    const raw = el.value.trim();
    if (!raw){ el.value = '0.00'; render(); return; }
    if (raw[0] === '='){
      try{
        const v = calcExpr(raw);
        el.value = v.toFixed(2);
        el.title = raw + ' = ' + v.toFixed(2);
        render();
      }catch(err){
        el.title = '计算失败：' + err.message + '（支持 + - * / 与括号）';
        el.style.borderColor = '#ff6b6b';
        setTimeout(() => { el.style.borderColor = ''; }, 1000);
      }
    } else if (!isNaN(parseFloat(raw))){
      el.value = parseFloat(raw).toFixed(2);
      render();
    }
  };
  el.addEventListener('keydown', e => { if (e.key === 'Enter'){ e.preventDefault(); commit(); } });
  el.addEventListener('blur', () => { if (el.value.trim()[0] === '=') commit(); });
});

// 仓位比例分配：确认草稿 / 确认
$('btnDraft').addEventListener('click', () => {
  allocConfirmed = false; allocSavedAt = null;
  try{ localStorage.removeItem(LS_ALLOC); }catch(e){}
  const h = $('posCsvHint');
  if (h){ h.style.display = 'none'; h.innerHTML = ''; }
  render();
});
$('btnConfirm').addEventListener('click', () => {
  const rp = currentRealPos();
  if (rp === null){
    alert('请先在上方填写权益金额与非权益金额（三项全为 0 时无法推算仓位）');
    return;
  }
  allocConfirmed = true;
  allocSavedAt = new Date().toLocaleString('zh-CN');
  const a = allocAmounts();
  const day = normDate(latestTradingDay());
  realPosLocal = realPosLocal.filter(x => normDate(x.date) !== day);
  realPosLocal.push({ date: day, position: Number(rp.toFixed(2)) });
  try{
    localStorage.setItem(LS_ALLOC, JSON.stringify({
      confirmed: true, amounts: [a.eq, a.ne, a.ot],
      savedAt: allocSavedAt
    }));
    localStorage.setItem(LS_REALPOS, JSON.stringify(realPosLocal));
  }catch(e){}
  render();
  // 落盘：已授权的目录直接写入；未授权则提示点按钮授权一次
  savePositionsCsv(null);
});

/* ---------- 仓位台账：浏览器直写 data/positions.csv ----------
   用 File System Access API：首次点「写入 positions.csv」选一次 data 目录，
   句柄存进 IndexedDB，之后每次保存直接写盘（同日行覆盖），不再手工复制粘贴。
   页面刷新后句柄仍在，只需浏览器再确认一次权限。 */
const IDB_NAME = 'ashare_fs_handles_v1', IDB_STORE = 'handles';
const ONLINE_URL = 'https://damedolla1013.github.io/a-share-dashboard/';
const PAGE_NAME = '择时-评估体系(权益).html';

// file:// 直接双击打开时，浏览器禁止网页写本地文件（File System Access 需 http/https）
function fileProtoHint(){
  csvState('file:// 方式打开 · 浏览器禁止写盘', false);
  csvNote('当前是双击本地文件（<b>file://</b>）打开的，浏览器不允许网页写本地文件，' +
    '因此「写入 positions.csv」不可用。换成下面任一方式打开本页即可直写' +
    '（页面数据是内嵌的，两种方式内容完全一致）：<br>' +
    '· 本地服务：<a href="http://127.0.0.1:8899/' + encodeURIComponent(PAGE_NAME) +
    '" style="color:var(--peacock-l)">http://127.0.0.1:8899</a>' +
    '（双击 open_dashboard.bat 会自动起）<br>' +
    '· 线上页面：<a href="' + ONLINE_URL + '" target="_blank" style="color:var(--peacock-l)">' +
    ONLINE_URL + '</a><br>' +
    '只想手工记的话，把 <code>日期,仓位,实际权益仓位</code> 追加到 data/positions.csv 末行。');
}

function idbOpen(){
  return new Promise((res, rej) => {
    const q = indexedDB.open(IDB_NAME, 1);
    q.onupgradeneeded = () => {
      const db = q.result;
      if (!db.objectStoreNames.contains(IDB_STORE)) db.createObjectStore(IDB_STORE);
    };
    q.onsuccess = () => res(q.result);
    q.onerror = () => rej(q.error);
  });
}
async function idbGet(k){
  const db = await idbOpen();
  return new Promise((res, rej) => {
    const rq = db.transaction(IDB_STORE, 'readonly').objectStore(IDB_STORE).get(k);
    rq.onsuccess = () => res(rq.result);
    rq.onerror = () => rej(rq.error);
  });
}
async function idbPut(k, v){
  const db = await idbOpen();
  return new Promise((res, rej) => {
    const tx = db.transaction(IDB_STORE, 'readwrite');
    tx.objectStore(IDB_STORE).put(v, k);
    tx.oncomplete = () => res();
    tx.onerror = () => rej(tx.error);
  });
}

// 与 Python 端 norm_date 同口径：2026/12/2、2026.12.2 → 2026-12-02
function normDate(s){
  const m = String(s || '').trim().replace(/[\/.]/g, '-').match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
  return m ? m[1] + '-' + ('0' + m[2]).slice(-2) + '-' + ('0' + m[3]).slice(-2)
           : String(s || '').trim();
}
function csvState(txt, ok){
  const el = $('csvLinkState'); if (!el) return;
  el.textContent = txt;
  el.style.color = ok === true ? 'var(--ok)' : (ok === false ? 'var(--no)' : 'var(--tx3)');
  // 诊断钩子：URL 带 #diag 时把状态同步到标题，方便自动核对是否已连接
  if (location.hash === '#diag') document.title = 'CSVSTATE ' + txt;
}
function csvNote(html){
  const h = $('posCsvHint'); if (!h) return;
  h.style.display = ''; h.innerHTML = html;
}
function manualLine(day, pos){ return day + ',' + Number(pos).toFixed(2) + ',实际权益仓位'; }

// 直写不可用时的兜底：把「页面已知台账 + 本机未落盘行 + 今天这行」合成一份 csv 供下载。
// 与 writeCsv 同口径：日期 YYYY-MM-DD、按日期升序、同日只留一行。带 BOM 便于 Excel 认中文。
function csvForDownload(day, pos){
  const map = new Map();
  (D.positions || []).forEach(p => {
    if (!p || !p.date || p.position == null) return;
    const d = normDate(p.date);
    map.set(d, d + ',' + Number(p.position).toFixed(2) + ',' + (p.note || ''));
  });
  realPosLocal.forEach(p => {
    if (!p || !p.date) return;
    const d = normDate(p.date);
    map.set(d, manualLine(d, p.position));
  });
  if (day && pos != null) map.set(normDate(day), manualLine(normDate(day), pos));
  const rows = Array.from(map.keys()).sort().map(k => map.get(k));
  return '\ufeffdate,position,note\n' + rows.join('\n') + '\n';
}

// allowPrompt：允许向浏览器要一次权限；allowPick：允许弹出目录选择器（必须有用户手势）
async function getDataDir(allowPrompt, allowPick){
  let dir = null;
  try { dir = await idbGet('dataDir'); } catch(e){}
  if (dir){
    try{
      let st = await dir.queryPermission({ mode: 'readwrite' });
      if (st === 'prompt' && allowPrompt) st = await dir.requestPermission({ mode: 'readwrite' });
      if (st === 'granted') return dir;
    }catch(e){}
  }
  if (!allowPick || !window.showDirectoryPicker) return null;
  dir = await window.showDirectoryPicker({ id: 'ashare-data', mode: 'readwrite', startIn: 'documents' });
  await idbPut('dataDir', dir).catch(() => {});
  return dir;
}

// 兼容两种选法：直接选 data 目录，或选项目根目录（里面还有一层 data/）
async function findCsv(dir){
  try { return { fh: await dir.getFileHandle('positions.csv'), dir }; } catch(e){}
  try {
    const sub = await dir.getDirectoryHandle('data');
    return { fh: await sub.getFileHandle('positions.csv'), dir: sub };
  } catch(e){}
  throw new Error('NO_CSV');
}

// 读改写：同日行覆盖、日期统一成 YYYY-MM-DD、按日期升序、无法解析的行原样留在末尾
async function writeCsv(target, day, pos){
  const fh = target.fh;
  const raw = await (await fh.getFile()).text();
  const lines = raw.replace(/\r\n?/g, '\n').split('\n').filter(l => l.trim() !== '');
  let header = 'date,position,note';
  const body = [];
  lines.forEach((l, i) => {
    if (i === 0 && /^\s*date\s*,/i.test(l)) header = l.trim();
    else body.push(l);
  });
  const key = normDate(day);
  let replaced = false;
  const seen = new Map(), extra = [];
  body.forEach(l => {
    const c = l.split(',');
    const d = normDate(c[0]);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d)){ extra.push(l); return; }
    c[0] = d;
    if (d === key){
      c[1] = Number(pos).toFixed(2);
      if (!c[2] || !String(c[2]).trim()) c[2] = '实际权益仓位';   // 保留原有备注
      replaced = true;
    }
    seen.set(d, c.join(','));           // 同日多行：靠后的覆盖靠前的
  });
  if (!replaced) seen.set(key, manualLine(key, pos));
  const out = Array.from(seen.keys()).sort().map(k => seen.get(k)).concat(extra);
  const w = await fh.createWritable();
  await w.write(header + '\n' + out.join('\n') + '\n');
  await w.close();
  return { replaced, total: seen.size, dirName: (target.dir && target.dir.name) || 'data' };
}

// 写入成功后让页面立刻显示「已落盘」，不再留「未落盘」标记
function markSaved(day, pos){
  const d = normDate(day);
  realPosLocal = realPosLocal.filter(x => normDate(x.date) !== d);
  try { localStorage.setItem(LS_REALPOS, JSON.stringify(realPosLocal)); } catch(e){}
  if (Array.isArray(D.positions)){
    D.positions = D.positions.filter(p => normDate(p.date) !== d);
    D.positions.push({ date: d, position: Number(Number(pos).toFixed(2)), note: '实际权益仓位' });
    D.positions.sort((a, b) => normDate(a.date) < normDate(b.date) ? -1 : 1);
  }
  renderRealPos();
}

async function savePositionsCsv(btn){
  const rp = currentRealPos();
  if (rp === null){ alert('请先在上方填写权益金额与非权益金额（三项全为 0 时无法推算仓位）'); return; }
  const day = normDate(latestTradingDay());
  if (location.protocol === 'file:'){ fileProtoHint(); return; }
  if (!window.showDirectoryPicker){
    csvNote('当前浏览器不支持直写文件（需 Chrome / Edge）。请手动把 <code>' +
            manualLine(day, rp) + '</code> 追加到 data/positions.csv 末行。');
    csvState('此浏览器不支持直写', false);
    return;
  }
  const label = btn ? btn.textContent : '';
  if (btn){ btn.disabled = true; btn.textContent = '写入中…'; }
  try{
    const dir = await getDataDir(true, !!btn);
    if (!dir){
      csvNote('已记录 <b>' + day + ' · ' + rp.toFixed(2) + '%</b>（仅存本机，未落盘）。点「写入 positions.csv」，' +
              '选中项目里的 <b>data</b> 目录（或项目根目录）授权一次即可直接写盘。');
      csvState('未连接 · 点「写入 positions.csv」授权目录', null);
      return;
    }
    const target = await findCsv(dir);
    const r = await writeCsv(target, day, rp);
    markSaved(day, rp);
    csvNote('✓ 已写入 <b>' + r.dirName + '/positions.csv</b>：<b>' + day + ' · ' + rp.toFixed(2) + '%</b>（' +
            (r.replaced ? '更新同日行' : '新增一行') + '，现共 ' + r.total + ' 条）。' +
            '<span style="color:var(--tx3)"> 重新运行 build_dashboard.py 即读到这条。</span>');
    csvState('已连接 · ' + r.dirName + '/positions.csv', true);
  }catch(e){
    const name = (e && e.name) || '';
    const msg = (e && e.message) || String(e);
    if (name === 'AbortError'){
      csvState('已取消（未写入）', null);
    } else if (msg === 'NO_CSV'){
      csvNote('所选目录里没找到 <b>positions.csv</b>（这个目录可能是错的，或文件被挪走了）。' +
              '点 <b>「改目录」</b> 重新选项目里的 <b>data</b> 目录；' +
              '不想再折腾浏览器，就直接点 <b>「下载 positions.csv」</b>，把下载到的文件覆盖到 <code>data/positions.csv</code>，再跑一次刷新。');
      csvState('目录无效 · 未找到 positions.csv', false);
    } else {
      csvNote('写入失败：' + msg + '　可手动把 <code>' + manualLine(day, rp) +
              '</code> 追加到 data/positions.csv。');
      csvState('写入失败', false);
    }
  } finally {
    if (btn){ btn.disabled = false; btn.textContent = label || '写入 positions.csv'; }
  }
}

$('btnSavePos').addEventListener('click', () => savePositionsCsv($('btnSavePos')));

// 下载兜底：不依赖任何目录授权，任何浏览器/来源都能用
$('btnDownloadPos').addEventListener('click', () => {
  const rp = currentRealPos();
  if (rp === null){
    alert('请先在上方填写权益金额与非权益金额（三项全为 0 时无法推算仓位）');
    return;
  }
  const day = normDate(latestTradingDay());
  const text = csvForDownload(day, rp);
  const total = text.replace(/^\ufeff/, '').trim().split('\n').length - 1;
  const blob = new Blob([text], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'positions.csv';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
  csvNote('已下载 <b>positions.csv</b>：含 <b>' + day + ' · ' + rp.toFixed(2) + '%</b>，共 ' + total + ' 条。' +
          '<span style="color:var(--tx3)">把它覆盖到项目里的 <code>data/positions.csv</code>，' +
          '再双击 <b>启动.bat</b> 刷新，页面与决策记录就会读到这条。</span>');
  csvState('已下载 · 覆盖 data/positions.csv 后重跑刷新', null);
});
$('btnPickDir').addEventListener('click', async () => {
  if (!window.showDirectoryPicker){ alert('当前浏览器不支持选目录（需 Chrome / Edge）'); return; }
  try{
    const dir = await window.showDirectoryPicker({ id: 'ashare-data', mode: 'readwrite', startIn: 'documents' });
    await idbPut('dataDir', dir);
    const t = await findCsv(dir).catch(() => null);
    csvState(t ? '已连接 · ' + ((t.dir && t.dir.name) || 'data') + '/positions.csv'
               : '已选目录，但没找到 positions.csv', !!t);
    csvNote(t ? '已绑定 <b>' + ((t.dir && t.dir.name) || 'data') + '/positions.csv</b>，' +
                '之后点「写入 positions.csv」就直接覆盖写入。'
              : '所选目录里没有 positions.csv，请选项目里的 data 目录。');
  }catch(e){ if ((e && e.name) !== 'AbortError') csvState('选目录失败', false); }
});

// 打开页面时恢复已授权的目录（不弹窗，只查权限状态）
(async function initCsvState(){
  if (location.protocol === 'file:'){ fileProtoHint(); return; }
  if (!window.showDirectoryPicker){ csvState('此浏览器不支持直写，需 Chrome / Edge', false); return; }
  try{
    const dir = await getDataDir(false, false);
    if (!dir){ csvState('未连接 · 首次点「写入 positions.csv」选 data 目录', null); return; }
    const t = await findCsv(dir).catch(() => null);
    csvState(t ? '已连接 · ' + ((t.dir && t.dir.name) || 'data') + '/positions.csv'
               : '已连接目录，未找到 positions.csv', !!t);
  }catch(e){ csvState('未连接', null); }
})();

// 决策记录：编辑 / 勾选删除
$('btnRecEdit').addEventListener('click', () => {
  recEditMode = true;
  $('btnRecEdit').style.display = 'none';
  $('btnRecDel').style.display = '';
  $('btnRecCancel').style.display = '';
  renderRecords();
});
$('btnRecCancel').addEventListener('click', () => {
  recEditMode = false;
  $('btnRecEdit').style.display = '';
  $('btnRecDel').style.display = 'none';
  $('btnRecCancel').style.display = 'none';
  renderRecords();
});
$('btnRecDel').addEventListener('click', () => {
  const picked = Array.from(document.querySelectorAll('.rec-chk:checked')).map(c => c.dataset.date);
  if (!picked.length){ $('recHint').textContent = '请先勾选要删除的记录（可单选或多选）。'; return; }
  picked.forEach(d => recDeleted.add(d));
  try{ localStorage.setItem(LS_DEL, JSON.stringify(Array.from(recDeleted))); }catch(e){}
  recEditMode = false;
  $('btnRecEdit').style.display = '';
  $('btnRecDel').style.display = 'none';
  $('btnRecCancel').style.display = 'none';
  renderRecords();
  $('recHint').textContent = '已删除 ' + picked.length + ' 条记录（' + picked.join('、') +
    '），仅在本机生效；刷新页面后仍保持删除。';
});

// 初始化
$('inPb').value = D.latest.pb;
$('inBelow').value = D.latest.below;
$('inErp').value = D.latest.erp;
// 权益仓位来自「仓位比例分配」：默认权益=既有持仓、非权益补足到 100、其他=0
(function initAlloc(){
  const p = (D.currentPosition != null ? D.currentPosition : null);
  // 三栏金额只用来推算比例：默认把上次台账的仓位铺成 权益/非权益 两项
  if (p !== null){
    $('inEq').value = Number(p).toFixed(2);
    $('inNonEq').value = (100 - Number(p)).toFixed(2);
  }
  $('inOther').value = '0.00';
})();
// 恢复本机已确认的仓位分配与已删除记录
(function restoreState(){
  try{
    const a = JSON.parse(localStorage.getItem(LS_ALLOC) || 'null');
    if (a && a.confirmed && Array.isArray(a.amounts) && a.amounts.length === 3){
      // 统一两位小数：之前直接塞原值，会出现 34981 与 47157.00 混排
      $('inEq').value = Number(a.amounts[0]).toFixed(2);
      $('inNonEq').value = Number(a.amounts[1]).toFixed(2);
      $('inOther').value = Number(a.amounts[2]).toFixed(2);
      allocConfirmed = true;
      allocSavedAt = a.savedAt || null;
    }
  }catch(e){}
  try{
    const d = JSON.parse(localStorage.getItem(LS_DEL) || '[]');
    if (Array.isArray(d)) recDeleted = new Set(d);
  }catch(e){}
  try{
    const rp = JSON.parse(localStorage.getItem(LS_REALPOS) || '[]');
    if (Array.isArray(rp)) realPosLocal = rp.filter(x => x && x.date);
  }catch(e){}
})();
renderRecords();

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

// 点击顶部仓位卡片：把建议仓位带入「仓位比例分配」（令权益占比 = 建议仓位，仅试算）
$('posMain').parentElement.style.cursor = 'pointer';
$('posMain').parentElement.title = '点击把建议仓位带入「仓位比例分配」（令权益占比=建议仓位，仅用于试算）';
$('posMain').parentElement.addEventListener('click', () => {
  const r = decide();
  const t = Number(r.target.toFixed(1));
  $('inEq').value = t;
  $('inNonEq').value = 100 - t;
  $('inOther').value = 0;
  render();
});

render();

/* ---- 诊断钩子（只在 URL 带 #diag2 时生效，正常使用无副作用）----
   把「推算仓位 / 今日行 / 下载条数 / 按钮是否存在」写进标题，
   便于无截图环境或自动化核对改动是否生效。 */
if (location.hash === '#diag2'){
  setInterval(() => {
    try{
      const rp = currentRealPos();
      const day = normDate(latestTradingDay());
      const txt = rp == null ? '' : csvForDownload(day, rp);
      document.title = 'DIAG rp=' + (rp == null ? 'null' : rp.toFixed(2)) +
        ' day=' + day +
        ' rows=' + (txt ? txt.trim().split('\n').length - 1 : 0) +
        ' last=' + (txt ? txt.trim().split('\n').pop() : '') +
        ' dl=' + (!!$('btnDownloadPos')) +
        ' realposField=' + (!!$('inRealPos')) +
        ' confirmed=' + (allocConfirmed ? 1 : 0);
    }catch(e){ document.title = 'DIAG ERR ' + e.message; }
  }, 700);
}
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
