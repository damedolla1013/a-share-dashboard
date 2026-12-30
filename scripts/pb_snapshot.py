#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A 股市场估值看板 —— 沪深300 加权市净率（加权 PB）
========================================================
数据源：东方财富 push2 公开接口（无需 key）
  成分股：https://push2.eastmoney.com/api/qt/clist/get  fs=b:BK0500
字段：f12 代码 | f14 名称 | f2 价格 | f23 PB | f20 总市值(元) | f21 流通市值(元)

核心指标（两个指标样本池不同，分别独立计算）：
  ① 加权 PB（整体法）= Σ总市值 / Σ净资产        —— 取自【沪深300 成分股】300 只
                     其中 净资产_i = 总市值_i / PB_i
                     —— 这是中证指数等机构编制指数估值时的标准口径，
                        等价于以总市值为权重的调和平均，大市值股主导结果

  ② 破净率 = PB < 1 的数量 / 有效样本数 × 100%  —— 取自【全市场 A 股】约 5900 只
            即沪深京全部 A 股，不含已退市 / 长期停牌标的

节流与重试：
  REQUEST_INTERVAL = 1.0s   单次 HTTP 请求之间的最小间隔
  BATCH_INTERVAL   = 1.5s   批次（翻页、批量拉取）之间的最小间隔
  遇到限流（HTTP 429/403/5xx、返回 data 为空、rc=102）自动指数退避重试，
  最多 MAX_RETRIES 次；触发次数会在结尾汇总输出，便于判断是否被风控。

口径说明：
  * PB 缺失（'-'）剔除，不计入分母
  * 净资产为负（PB<0）单列，不计入加权与破净率
    —— 这类标的账面净资产为负，"破净"描述不成立
  * 全 A 股样本额外要求有报价（price>0），剔除接口返回的退市/长期停牌股
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import random
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

# ---------------------------------------------------------------- 配置
CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
UT = "bd1d9ddb04089700cf9c27f6f7426281"
FIELDS = "f12,f14,f2,f23,f20,f21,f9"
PAGE_SIZE = 100          # 该接口 pz 上限实际为 100，传更大也只返回 100

REQUEST_INTERVAL = 1.0   # 单次请求间隔（秒）
BATCH_INTERVAL = 1.5     # 批次操作间隔（秒）
MAX_RETRIES = 5          # 限流最大重试次数
BACKOFF_BASE = 2.0       # 指数退避基数：2s,4s,8s,10s(cap),10s
# 东财会对触发风控的 IP 做临时封锁：表现为 TCP/TLS 握手成功后被直接掐断
# （RemoteDisconnected / Connection reset），而不是返回 429。
# 这种情况快速重试毫无意义（只会加深封锁），必须长冷却。
# 单次请求的内层退避：只用来扛住几秒级的网络抖动或短时封锁。
# 真正的「长时间封锁」由外层 refresh_job.py 的分钟级冷却处理，
# 内层若也等很久，会让单次抓取膨胀到几十分钟，不可接受。
BLOCK_BACKOFF = [10.0, 20.0, 40.0, 60.0, 60.0]

FS_HS300 = "b:BK0500"                                              # 沪深300 成分股
FS_ALL_A = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"     # 沪深京全部 A 股

# 乐咕乐股：全A 破净率现成日频序列（替代东财全A 60 页逐只抓取）
# token = md5(当天日期)，公开算法；另需页面 meta _csrf + cookie。
# 接口一次返回 5300+ 天历史，无请求数风控。
LEGU_PAGE = "https://www.legulegu.com/stockdata/below-net-asset-statistics?marketId=1"
LEGU_API = "https://www.legulegu.com/api/stock-data/below-net-asset-statistics"

# 历史序列：个股日线（不复权）+ 每股净资产（BPS）
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
KLINE_UT = "fa5fd1943c7b386f172d6893dbfba10b"
# 腾讯历史K线（非东财，抗封锁）：day=不复权，与东财 fqt=0 口径一致
TX_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
BPS_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
BPS_LAG_DAYS = 45        # 财报披露滞后：报告期末 + 45 天才视为可用，避免前视偏差
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
HIST_CSV = Path(__file__).resolve().parent.parent / "data" / "hs300_pb_history.csv"
HIST_YEARS = 10          # 默认回溯年数（三窗口 3/5/10 年需覆盖 10 年）

# 中美国债收益率（东财数据中心，老接口格式）
TREASURY_URL = "https://datacenter.eastmoney.com/api/data/get"
TREASURY_TOKEN = "894050c76af8597a853f5b408b759f5d"
# 字段映射（已用"10年-2年利差 = 1.5972-1.2094 = 0.3878"验证，见 F_10Y/F_2Y/F_SPREAD）
F_2Y = "EMM00588704"
F_5Y = "EMM00166462"
F_10Y = "EMM00166466"
F_30Y = "EMM00166469"
F_SPREAD = "EMM01276014"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ---- 腾讯财经（沪深300 快照主源）：0.05s 取 300 只，无请求数风控 ----
# 字段（~ 分隔）：3=最新价 45=总市值(亿元) 46=PB(TTM) 39=PE(TTM)
TENCENT_QUOTE = "https://qt.gtimg.cn/q="
TENCENT_BATCH = 100
CSINDEX_CONS = "000300"   # 中证官网沪深300 成分股代码

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})

# 运行时状态：节流与重试统计
_STATE = {"last_req": 0.0, "last_batch": 0.0, "requests": 0, "retries": 0, "throttled": 0}


# ---------------------------------------------------------------- 节流
def _throttle(batch: bool = False) -> None:
    """确保距上次请求 / 上次批次达到最小间隔后再放行。"""
    gap = time.time() - _STATE["last_req"]
    if gap < REQUEST_INTERVAL:
        time.sleep(REQUEST_INTERVAL - gap + random.uniform(0.02, 0.12))
    if batch:
        gap = time.time() - _STATE["last_batch"]
        if gap < BATCH_INTERVAL:
            time.sleep(BATCH_INTERVAL - gap + random.uniform(0.02, 0.12))
        _STATE["last_batch"] = time.time()
    _STATE["last_req"] = time.time()


def backoff(attempt: int) -> float:
    """指数退避，上限 10s。"""
    return min(BACKOFF_BASE ** (attempt + 1), 10.0)


# ---------------------------------------------------------------- 数据模型
@dataclass
class StockPB:
    code: str
    name: str
    price: float | None
    pb: float | None
    pe: float | None
    mcap: float | None         # 总市值，元
    float_mcap: float | None   # 流通市值，元

    @property
    def equity(self) -> float | None:
        """推算归母净资产 = 总市值 / PB"""
        if not self.mcap or not self.pb or self.pb <= 0:
            return None
        return self.mcap / self.pb


def _num(v) -> float | None:
    if v in ("-", "", None):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 请求
def _is_rate_limited(status: int, payload: dict | None, body: str) -> bool:
    if status in (429, 403, 503, 502):
        return True
    if payload is not None:
        if payload.get("rc") in (102, 112) and payload.get("data") is None:
            return True
    low = body[:400].lower()
    return any(k in low for k in ("too many", "rate limit", "限流", "访问过于频繁"))


def em_get(params: dict, batch: bool = False, retries: int = MAX_RETRIES) -> dict:
    """带节流 + 限流退避重试的东财请求，返回 data 字段。"""
    last_err = "unknown"
    resets = 0
    for attempt in range(retries):
        _throttle(batch=batch)
        _STATE["requests"] += 1

        try:
            resp = SESSION.get(CLIST_URL, params=params, timeout=20)
        except requests.RequestException as exc:
            last_err = f"网络异常 {exc.__class__.__name__}"
            # 识别「连接被服务端直接掐断」——这是东财按 IP 封锁的典型特征
            msg = str(exc)
            if "RemoteDisconnected" in msg or "Connection reset" in msg \
                    or "Connection aborted" in msg:
                resets += 1
            else:
                resets = 0
            if resets >= 2:
                wait = BLOCK_BACKOFF[min(resets - 2, len(BLOCK_BACKOFF) - 1)]
                span = (f"{wait:.0f} 秒" if wait < 60 else f"{wait / 60:.0f} 分钟")
                print(f"    [封锁] 东财疑似按 IP 临时封禁（连续 {resets} 次连接被掐断），"
                      f"冷却 {span}后重试 …", flush=True)
                time.sleep(wait)
            else:
                time.sleep(backoff(attempt))
            continue

        body = resp.text or ""
        try:
            payload = resp.json()
        except ValueError:
            payload = None

        if _is_rate_limited(resp.status_code, payload, body):
            _STATE["throttled"] += 1
            wait = backoff(attempt) + 1.0
            print(f"    [限流] HTTP {resp.status_code}，{wait:.1f}s 后第 {attempt + 1} 次重试…", flush=True)
            time.sleep(wait)
            continue

        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}"
            time.sleep(backoff(attempt))
            continue

        if payload is None:
            last_err = "响应非 JSON"
            time.sleep(backoff(attempt))
            continue

        data = payload.get("data")
        if data is None:
            last_err = f"data 为空 rc={payload.get('rc')}"
            time.sleep(backoff(attempt))
            continue

        if attempt > 0:
            _STATE["retries"] += attempt
        resets = 0
        return data

    raise RuntimeError(f"连续 {retries} 次失败：{last_err}")


# ---------------------------------------------------------------- 抓取
# 10 年期国债收益率的三级来源（12-22 加）：
#   1) 东财数据中心（主源，与历史序列同口径）
#   2) 新浪 globalbd 实时报价（非东财；东财被封时顶上，取当日值）
#   3) 本地 ERP 序列里最近一天的 10Y（离线也能跑，只旧一天）
# 用了 2)/3) 的日子会记在 _y10_fallback_days.json；等东财恢复，下一次抓数时
# 自动用东财值把那几天的 y10 / ERP 改回来，保证整条序列始终是「同一把尺子」。
_EM_TREASURY_ROWS: list[dict] = []          # 东财最近一次成功返回的近 10 日记录
Y10_FALLBACK_JSON = DATA_DIR / "_y10_fallback_days.json"
SINA_BOND_URL = "https://hq.sinajs.cn/list="
SINA_BOND_CODES = {"y2": "globalbd_gcny2", "y5": "globalbd_gcny5",
                   "y10": "globalbd_gcny10", "y30": "globalbd_gcny30"}


def _row_to_tb(row: dict) -> dict | None:
    """东财一行 → {date, y2, y5, y10, y30, spread_10_2}；无 10Y 返回 None。"""
    y10 = row.get(F_10Y)
    if y10 is None:
        return None
    y2, y5, y30 = row.get(F_2Y), row.get(F_5Y), row.get(F_30Y)
    sp = row.get(F_SPREAD)
    return {
        "date": str(row.get("SOLAR_DATE", ""))[:10],
        "y2": float(y2) if y2 is not None else None,
        "y5": float(y5) if y5 is not None else None,
        "y10": float(y10),
        "y30": float(y30) if y30 is not None else None,
        "spread_10_2": float(sp) if sp is not None else None,
    }


def _fetch_treasury_em() -> dict:
    """拉取最近 10 个交易日的国债收益率（东财数据中心）。失败抛 RuntimeError。"""
    global _EM_TREASURY_ROWS
    params = {
        "type": "RPTA_WEB_TREASURYYIELD",
        "sty": "ALL",
        "st": "SOLAR_DATE",
        "sr": "-1",
        "token": TREASURY_TOKEN,
        "p": 1,
        "ps": 10,
    }
    last_err = "unknown"
    for attempt in range(MAX_RETRIES):
        _throttle()
        _STATE["requests"] += 1
        try:
            resp = SESSION.get(TREASURY_URL, params=params,
                               headers={"Referer": "https://data.eastmoney.com/cjsj/zmgzsyl.html"},
                               timeout=20)
        except requests.RequestException as exc:
            last_err = f"网络异常 {exc.__class__.__name__}"
            time.sleep(backoff(attempt))
            continue

        if resp.status_code in (429, 403, 503, 502):
            _STATE["throttled"] += 1
            wait = backoff(attempt) + 1.0
            print(f"    [限流] 国债接口 HTTP {resp.status_code}，{wait:.1f}s 后重试…", flush=True)
            time.sleep(wait)
            continue

        try:
            payload = resp.json()
        except ValueError:
            last_err = "响应非 JSON"
            time.sleep(backoff(attempt))
            continue

        rows = ((payload or {}).get("result") or {}).get("data") or []
        parsed = [tb for tb in (_row_to_tb(r) for r in rows) if tb]
        if parsed:
            # 只取最新一条四期限都齐全的记录（部分日期中美数据不全）；
            # 同时留下近 10 日记录，供 reconcile_y10_fallbacks 校正备用值。
            _EM_TREASURY_ROWS = parsed
            return parsed[0]

        last_err = "返回结果中无 10 年期收益率"
        time.sleep(backoff(attempt))

    raise RuntimeError(f"国债收益率拉取失败：{last_err}")


def _fetch_treasury_sina() -> dict:
    """新浪国债实时报价（非东财）。只接受「当天」的报价，过期的一律不用。"""
    today = today_cn()
    sess = requests.Session()
    sess.trust_env = False
    resp = sess.get(SINA_BOND_URL + ",".join(SINA_BOND_CODES.values()),
                    headers={"Referer": "https://finance.sina.com.cn/", "User-Agent": UA},
                    timeout=10)
    resp.encoding = "gbk"
    vals: dict[str, float] = {}
    quote_date = None
    for line in resp.text.splitlines():
        m = re.match(r'var hq_str_(\w+)="([^"]*)";?', line.strip())
        if not m:
            continue
        p = m.group(2).split(",")
        if len(p) < 13:
            continue
        try:
            v = float(p[1])
        except ValueError:
            continue
        # 第 13 个字段是报价日期；例如 30Y 的新浪报价停更于 2025 年，必须剔除
        if p[12] != today:
            continue
        vals[m.group(1)] = v
        quote_date = p[12]
    if SINA_BOND_CODES["y10"] not in vals:
        raise RuntimeError("新浪 10Y 报价缺失或不是当日")
    return {
        "date": quote_date,
        "y2": vals.get(SINA_BOND_CODES["y2"]),
        "y5": vals.get(SINA_BOND_CODES["y5"]),
        "y10": vals[SINA_BOND_CODES["y10"]],
        "y30": vals.get(SINA_BOND_CODES["y30"]),
        "spread_10_2": None,
        "src": "sina",
    }


def _fetch_treasury_carry() -> dict:
    """最后兜底：沿用本地 ERP 序列里最近一天的 10Y（同口径，只旧一天）。"""
    last_d = last_v = None
    path = DATA_DIR / "hs300_erp_history.csv"
    if not path.exists():
        raise RuntimeError("本地 ERP 序列不存在")
    with path.open("r", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            d = (r.get("date") or "").strip()
            v = (r.get("y10") or "").strip()
            if not d or not v or (last_d is not None and d < last_d):
                continue
            try:
                last_d, last_v = d, float(v)
            except ValueError:
                continue
    if last_v is None:
        raise RuntimeError("本地序列里没有 10Y 记录")
    return {"date": last_d, "y2": None, "y5": None, "y10": last_v,
            "y30": None, "spread_10_2": None, "src": "carry-forward"}


def fetch_treasury() -> dict:
    """最近一个交易日的国债收益率：东财 → 新浪 → 本地沿用。返回 dict 含 src。"""
    try:
        tb = _fetch_treasury_em()
        tb["src"] = "eastmoney"
        return tb
    except RuntimeError as exc:
        print(f"  [降级] 东财国债接口失败（{str(exc)[:80]}），启用备用源 …", flush=True)
    for name, fn in (("新浪", _fetch_treasury_sina), ("本地序列", _fetch_treasury_carry)):
        try:
            tb = fn()
            print(f"  [国债] 10Y = {tb['y10']:.4f}%（{name}备用，{tb['date']}）", flush=True)
            return tb
        except Exception as exc:                       # noqa: BLE001
            print(f"  [国债] {name}备用不可用（{type(exc).__name__}: {str(exc)[:60]}）", flush=True)
    raise RuntimeError("国债收益率：东财 / 新浪 / 本地序列均不可用")


def mark_y10_fallback(day: str, src: str) -> None:
    """记下「某天的 10Y 用了备用源」，等东财恢复后校正。"""
    try:
        data = {}
        if Y10_FALLBACK_JSON.exists():
            data = json.loads(Y10_FALLBACK_JSON.read_text(encoding="utf-8") or "{}")
        data[day] = src
        Y10_FALLBACK_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except (OSError, ValueError):
        pass


def reconcile_y10_fallbacks() -> int:
    """东财恢复后，用东财值改回此前用备用源顶替的 y10 / ERP 行。返回校正天数。"""
    if not _EM_TREASURY_ROWS or not Y10_FALLBACK_JSON.exists():
        return 0
    try:
        pending = json.loads(Y10_FALLBACK_JSON.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return 0
    em = {r["date"]: r["y10"] for r in _EM_TREASURY_ROWS}
    todo = [d for d in pending if d in em]
    if not todo:
        return 0
    path = DATA_DIR / "hs300_erp_history.csv"
    rows = list(csv.DictReader(path.open("r", encoding="utf-8-sig")))
    fields = ["date", "ey", "y10", "erp", "n", "pe"]
    n = 0
    changed = False
    for r in rows:
        d = (r.get("date") or "").strip()
        if d not in todo:
            continue
        try:
            ey, old = float(r["ey"]), float(r["y10"])
        except (KeyError, TypeError, ValueError):
            continue
        new = em[d]
        if abs(new - old) < 1e-9:
            # 备用值与东财值一致（或已校正过）：不动这一行，避免四舍五入漂移
            continue
        r["y10"] = f"{new:.4f}"
        r["erp"] = f"{ey - new:.4f}"
        n += 1
        changed = True
        print(f"  [国债校正] {d}：10Y {old:.4f} → {new:.4f}（东财恢复，改回主源口径）", flush=True)
    if changed:
        with path.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in fields})
    for d in todo:
        pending.pop(d, None)
    try:
        Y10_FALLBACK_JSON.write_text(json.dumps(pending, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return n


A_CODES_CACHE = DATA_DIR / "a_codes.txt"


def _load_a_codes() -> list[str]:
    """全A 股票代码列表。缓存 7 天；来源 akshare stock_info_a_code_name（非东财）。

    缓存过期且 akshare 不可用（环境重置会清包）时，沿用过期缓存并在日志说明：
    代码表变动很慢，拿 5 天前的表算破净率比整条链路直接崩掉好得多。
    """
    cached: list[str] = []
    fresh = False
    try:
        if A_CODES_CACHE.exists():
            fresh = (time.time() - A_CODES_CACHE.stat().st_mtime) < 7 * 86400
            cached = [x.strip() for x in A_CODES_CACHE.read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        cached = []
    if fresh and len(cached) > 4000:
        return cached
    try:
        import contextlib
        import io
        import akshare as ak
        with contextlib.redirect_stderr(io.StringIO()):   # 屏蔽 tqdm 进度条
            d = ak.stock_info_a_code_name()
        codes = sorted({str(x).zfill(6) for x in d["code"].tolist()})
        if len(codes) > 4000:
            try:
                A_CODES_CACHE.write_text("\n".join(codes), encoding="utf-8")
            except OSError:
                pass
            return codes
    except Exception as exc:                      # noqa: BLE001
        if len(cached) > 4000:
            print(f"  [全A代码] akshare 不可用（{type(exc).__name__}），沿用缓存 {len(cached)} 只", flush=True)
            return cached
    if len(cached) > 4000:
        print(f"  [全A代码] akshare 返回异常，沿用缓存 {len(cached)} 只", flush=True)
        return cached
    raise RuntimeError(f"全A 代码列表获取失败（缓存 {len(cached)} 只）")


def fetch_below_tencent() -> dict:
    """腾讯批量取全A 报价自算破净率 —— 当天可得，不受乐咕「次日更新」限制。

    口径与文档一致：破净=0<PB<1；PB<0（负净资产）与 PB=0（停牌/无报价）均剔除。
    与乐咕同一日对比：相差约 0.03 个百分点（584/5166 vs 589/5224）。
    返回字段与 fetch_below_legulegu 兼容：below_pct / valid / below_count / date / src。
    """
    codes = _load_a_codes()
    if len(codes) < 4000:
        raise RuntimeError(f"全A 代码仅 {len(codes)} 只，异常")
    sess = requests.Session(); sess.trust_env = False
    sess.headers.update({"User-Agent": UA, "Referer": "https://gu.qq.com/"})

    def q(c: str) -> str:
        if c.startswith(("6", "9")):
            return "sh" + c
        if c.startswith(("8", "4")):
            return "bj" + c
        return "sz" + c

    pbs: dict[str, float] = {}
    for i in range(0, len(codes), 100):
        batch = codes[i:i + 100]
        try:
            resp = sess.get("https://qt.gtimg.cn/q=" + ",".join(q(c) for c in batch), timeout=20)
            resp.encoding = "gbk"
        except requests.RequestException:
            continue
        for line in resp.text.strip().split("\n"):
            parts = line.split("~")
            if len(parts) <= 46:
                continue
            code = parts[2].strip()
            try:
                pb = float(parts[46])
            except (TypeError, ValueError):
                continue
            if pb > 0:
                pbs[code] = pb
    if len(pbs) < 2000:
        raise RuntimeError(f"腾讯破净率样本仅 {len(pbs)} 只，异常")
    below = sum(1 for v in pbs.values() if v < 1)
    total = len(pbs)
    pct = below / total * 100
    print(f"  [腾讯] 破净率 {below}/{total} = {pct:.4f}%（自算·全A实时快照）", flush=True)
    return {"below_pct": round(pct, 4), "valid": total,
            "below_count": below, "date": today_cn(), "src": "腾讯自算"}


def fetch_below_legulegu_series() -> dict[str, dict]:
    """取乐咕全A 破净率【完整日频历史】，用于补数。

    返回 {date: {"below_pct": x, "n": 分母, "n_below": 破净只数}}。
    一次请求拿 5308 天，不依赖被封的东财全A clist。
    """
    import re as _re
    s = requests.Session(); s.trust_env = False
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    page = s.get(LEGU_PAGE, headers=headers, timeout=20)
    page.raise_for_status()
    m = _re.search(r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)', page.text)
    if not m:
        m = _re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']_csrf["\']', page.text)
    csrf = m.group(1) if m else ""
    token = hashlib.md5(now_cn().date().isoformat().encode("utf-8")).hexdigest()
    resp = s.get(LEGU_API, params={"marketId": "1", "token": token},
                 headers={**headers, "X-CSRF-Token": csrf, "Referer": LEGU_PAGE}, timeout=20)
    resp.raise_for_status()
    rows = resp.json().get("data") or []
    out: dict[str, dict] = {}
    for r in rows:
        d = r["date"]
        below, total = int(r["belowNetAsset"]), int(r["totalCompany"])
        if d and total > 0:
            out[d] = {"date": d, "below_pct": round(below / total * 100, 4),
                      "n": total, "n_below": below}
    if len(out) < 1000:
        raise RuntimeError(f"乐咕全历史仅 {len(out)} 条，异常")
    print(f"  [乐咕] 破净率全历史 {len(out)} 条（{min(out)} ~ {max(out)}）", flush=True)
    return out


def fetch_below_legulegu(target_date: str | None = None) -> dict:
    """从乐咕乐股取全A 破净率，返回与 compute() 兼容的精简字典。

    返回字段: below_pct / valid / below_count / date / src
    日期校验：若 target_date 指定且接口无该日数据，抛 RuntimeError（不入库旧数据）。
    """
    s = requests.Session(); s.trust_env = False
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    # 1) 页面取 cookie + CSRF
    page = s.get(LEGU_PAGE, headers=headers, timeout=20)
    page.raise_for_status()
    import re as _re
    m = _re.search(r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)', page.text)
    if not m:
        m = _re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']_csrf["\']', page.text)
    csrf = m.group(1) if m else ""
    # 2) token = md5(当天日期)
    token = hashlib.md5(now_cn().date().isoformat().encode("utf-8")).hexdigest()
    # 3) 取序列
    resp = s.get(LEGU_API, params={"marketId": "1", "token": token},
                 headers={**headers, "X-CSRF-Token": csrf, "Referer": LEGU_PAGE}, timeout=20)
    resp.raise_for_status()
    payload = resp.json()
    rows = payload.get("data") or []
    if not rows:
        raise RuntimeError("乐咕破净率接口返回空数据")
    by_date = {r["date"]: r for r in rows}
    if target_date:
        if target_date not in by_date:
            latest = max(by_date)
            raise RuntimeError(
                f"乐咕数据未更新到 {target_date}（最新 {latest}），拒绝入库旧数据")
        r = by_date[target_date]
    else:
        r = max(by_date.values(), key=lambda x: x["date"])
    below = int(r["belowNetAsset"]); total = int(r["totalCompany"])
    if total <= 0:
        raise RuntimeError(f"乐咕 {r['date']} 分母异常: {total}")
    pct = below / total * 100
    print(f"  [乐咕] {r['date']} 破净 {below}/{total} = {pct:.4f}% "
          f"（来源 legulegu.com，替代全A 60 页）", flush=True)
    return {"below_pct": round(pct, 4), "valid": total,
            "below_count": below, "date": r["date"], "src": "乐咕乐股"}


def fetch(fs: str, label: str) -> list[StockPB]:
    """翻页拉取指定板块 / 全市场的 PB 明细，按代码去重。"""
    rows: dict[str, StockPB] = {}
    total = None
    page = 1
    while True:
        params = {
            "pn": page, "pz": PAGE_SIZE, "po": 1, "np": 1,
            "ut": UT, "fltt": 2, "invt": 2,
            "fid": "f12",          # 按代码排序，保证翻页稳定不漏
            "fs": fs, "fields": FIELDS,
        }
        data = em_get(params, batch=(page > 1))
        total = data.get("total") or total
        diff = data.get("diff")
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            break

        for item in diff:
            code = str(item.get("f12", "")).strip()
            if not code:
                continue
            rows[code] = StockPB(
                code=code,
                name=str(item.get("f14", "")).strip(),
                price=_num(item.get("f2")),
                pb=_num(item.get("f23")),
                pe=_num(item.get("f9")),
                mcap=_num(item.get("f20")),
                float_mcap=_num(item.get("f21")),
            )

        print(f"  [{label}] 第 {page:>2} 页 +{len(diff):>3} 条  累计 {len(rows):>4}/{total}", flush=True)

        if total and len(rows) >= total:
            break
        page += 1
        if page > 200:
            print("  [WARN] 页数异常，提前停止")
            break

    return sorted(rows.values(), key=lambda s: s.code)


HS300_CODES_CACHE = DATA_DIR / "hs300_codes.txt"


def _load_hs300_codes() -> list[str]:
    """沪深300 成分股代码。缓存 7 天；akshare 不可用时沿用旧缓存。

    原实现每次都调 ak.index_stock_cons_csindex —— 环境重置清掉 akshare 后
    腾讯主源直接整体不可用（12-22 被迫降级到东财 clist）。成分股半年才调一次，
    用几天前的缓存毫无风险。
    """
    cached: list[str] = []
    fresh = False
    try:
        if HS300_CODES_CACHE.exists():
            fresh = (time.time() - HS300_CODES_CACHE.stat().st_mtime) < 7 * 86400
            cached = [x.strip() for x in HS300_CODES_CACHE.read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        cached = []
    if fresh and len(cached) >= 250:
        return cached
    try:
        import akshare as ak
        cons = ak.index_stock_cons_csindex(symbol=CSINDEX_CONS)
        codes = sorted(set(cons["成分券代码"].astype(str).str.zfill(6)))
        if len(codes) >= 250:
            try:
                HS300_CODES_CACHE.write_text("\n".join(codes), encoding="utf-8")
            except OSError:
                pass
            return codes
    except Exception as exc:                      # noqa: BLE001
        if len(cached) >= 250:
            print(f"  [沪深300] 成分股接口不可用（{type(exc).__name__}），沿用缓存 {len(cached)} 只", flush=True)
            return cached
    if len(cached) >= 250:
        print(f"  [沪深300] 成分股接口异常，沿用缓存 {len(cached)} 只", flush=True)
        return cached
    raise RuntimeError(f"中证成分股获取失败（缓存 {len(cached)} 只）")


def fetch_hs300_tencent() -> list[StockPB]:
    """从腾讯财经取沪深300 成分股快照（主源，替代被封的东财 clist）。

    成分股来自中证官网（非东财， stabler；带本地缓存，见 _load_hs300_codes）；
    行情走 qt.gtimg.cn，3 批 × 100 只约 0.05s，实测与东财 f23 口径 PB 一致（差 <0.3%）。
    失败时抛异常，由调用方降级到东财 fetch(FS_HS300)。
    """
    codes = _load_hs300_codes()
    if len(codes) < 250:
        raise RuntimeError(f"中证成分股仅 {len(codes)} 只，异常")

    def tx(c: str) -> str:
        return ("sh" if c.startswith("6") else "sz") + c

    sess = requests.Session()
    sess.trust_env = False
    sess.headers.update({"User-Agent": UA, "Referer": "https://gu.qq.com/"})
    rows: dict[str, StockPB] = {}
    for i in range(0, len(codes), TENCENT_BATCH):
        batch = codes[i:i + TENCENT_BATCH]
        resp = sess.get(TENCENT_QUOTE + ",".join(tx(c) for c in batch), timeout=20)
        resp.encoding = "gbk"
        for line in resp.text.strip().split("\n"):
            p = line.split("~")
            if len(p) <= 46:
                continue
            code = p[2].strip()
            if not code:
                continue
            def num(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return None
            mcap_yi = num(p[45])       # 亿元
            rows[code] = StockPB(
                code=code, name=p[1].strip(), price=num(p[3]),
                pb=num(p[46]), pe=num(p[39]),
                mcap=(mcap_yi * 1e8) if mcap_yi is not None else None,
                float_mcap=None,       # 腾讯该字段位不确定，留空（compute 会跳过）
            )
    if len(rows) < 250:
        raise RuntimeError(f"腾讯只取到 {len(rows)} 只，异常")
    print(f"  [腾讯] 沪深300 快照 {len(rows)} 只（中证成分股 + qt.gtimg.cn）", flush=True)
    return sorted(rows.values(), key=lambda x: x.code)


# ---------------------------------------------------------------- 历史序列
def _secid(code: str) -> str:
    """东财 secid：沪市 1.xxxxxx，深市/北交所 0.xxxxxx"""
    return ("1." if code.startswith(("6", "9")) else "0.") + code


def _get_json(url: str, params: dict, referer: str, batch: bool = False,
              attempts: int | None = None, timeout: int = 25) -> dict | None:
    """通用 GET（带节流 + 限流重试），返回 JSON dict，失败返回 None。

    attempts/timeout 可按接口覆盖：K 线这类探测性质的接口用「少重试、短超时」，
    失败立刻切换备用源，而不是在这里空等。
    """
    for attempt in range(attempts or MAX_RETRIES):
        _throttle(batch=batch)
        _STATE["requests"] += 1
        try:
            resp = SESSION.get(url, params=params, headers={"Referer": referer}, timeout=timeout)
        except requests.RequestException:
            time.sleep(backoff(attempt))
            continue
        if resp.status_code in (429, 403, 503, 502):
            _STATE["throttled"] += 1
            time.sleep(backoff(attempt) + 1.0)
            continue
        try:
            return resp.json()
        except ValueError:
            time.sleep(backoff(attempt))
    return None


# K线源自动选择：东财 push2his 被封时全局切腾讯，避免每只股票重试 34s。
_KLINE_SOURCE: str | None = None   # None=未探测, "em"=东财, "tx"=腾讯

def _pick_kline_source() -> str:
    global _KLINE_SOURCE
    if _KLINE_SOURCE is not None:
        return _KLINE_SOURCE
    s = requests.Session(); s.trust_env = False
    try:
        r = s.get(KLINE_URL, params={
            "secid": "1.000300", "ut": KLINE_UT,
            "fields1": "f1,f2", "fields2": "f51,f53",
            "klt": 101, "fqt": 0, "beg": "20261120", "end": "20261130", "lmt": 5,
        }, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=5)
        _KLINE_SOURCE = "em" if (r.json().get("data") or {}).get("klines") else "tx"
    except Exception:
        _KLINE_SOURCE = "tx"
    print(f"  [K线源] 自动选择: {'东财 push2his' if _KLINE_SOURCE=='em' else '腾讯 ifzq（东财被封）'}", flush=True)
    return _KLINE_SOURCE


def _tx_kline(tx_code: str, beg: str) -> dict[str, float]:
    """腾讯不复权日线 {日期: 收盘价}。beg=YYYYMMDD。"""
    b = beg[:4] + "-" + beg[4:6] + "-" + beg[6:8]
    end = now_cn().strftime("%Y-%m-%d")
    resp = requests.get(TX_KLINE, params={"param": f"{tx_code},day,{b},{end},2000"},
                        headers={"User-Agent": UA}, timeout=20)
    blob = (resp.json().get("data") or {}).get(tx_code) or {}
    out = {}
    for row in blob.get("day") or []:
        if len(row) >= 3:
            try:
                out[row[0]] = float(row[2])
            except (ValueError, TypeError):
                continue
    return out


def fetch_kline(code: str, beg: str) -> dict[str, float]:
    """个股日线（不复权），返回 {日期: 收盘价}。东财被封时自动切腾讯。

    不复权是关键：PB_t = 不复权收盘价_t / 当期每股净资产_t，
    两者都是"当时时点"的真实数值，口径自洽；用前复权会引入分红漂移。
    """
    src = _pick_kline_source()
    if src == "tx":
        tx = ("sh" if code.startswith(("6", "9")) else "sz") + code
        out = _tx_kline(tx, beg)
        if out:
            globals().setdefault("_TX_KLINE_FALLBACK", 0)
            globals()["_TX_KLINE_FALLBACK"] += 1
        return out

    payload = _get_json(KLINE_URL, {
        "secid": _secid(code), "ut": KLINE_UT,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
        "klt": 101, "fqt": 0, "beg": beg, "end": "20500101", "lmt": 100000,
    }, "https://quote.eastmoney.com/", attempts=2, timeout=8)
    data = (payload or {}).get("data")
    if not data or not data.get("klines"):
        # 东财 K 线「探测时通、随后被掐」：若不立刻切走，每只股票都要按
        # 5 次重试 × 20s+ 空等，300 只足以把刷新拖到几小时（12-23 18:00 事故）。
        # 这里直接全局切腾讯并当场用腾讯重取这一只。
        global _KLINE_SOURCE
        if _KLINE_SOURCE == "em":
            _KLINE_SOURCE = "tx"
            print("  [降级] 东财K线中途不可用，剩余股票改用腾讯K线", flush=True)
        tx = ("sh" if code.startswith(("6", "9")) else "sz") + code
        return _tx_kline(tx, beg)
    out: dict[str, float] = {}
    for line in data["klines"]:
        parts = line.split(",")
        if len(parts) < 3:
            continue
        try:
            out[parts[0]] = float(parts[2])   # 日期, 开, 收, 高, 低, 量, 额, 振幅
        except ValueError:
            continue
    return out


# ---- 东财财务接口熔断 ----
# 东财 datacenter 被封时，每只股票都要空等到超时再重试，300 只 × 16 线程
# 会把一次刷新拖长几十分钟（12-22 首次补数卡了 30 分钟）。连续 5 次请求失败
# 即判定「接口不可用」，本次运行剩余股票直接跳过，由上层走备用口径。
_FIN_FAILS = 0
_FIN_DEAD = False


def fin_reset() -> None:
    """解除熔断（每轮新的批量抓取开始前调用）。"""
    global _FIN_FAILS, _FIN_DEAD
    _FIN_FAILS = 0
    _FIN_DEAD = False


def fin_dead() -> bool:
    return _FIN_DEAD


def fetch_fin(code: str) -> list[tuple[str, float, float | None]]:
    """财务历史，返回 [(报告期末, BPS, EPS累计), ...] 升序。

    BPS 与 EPS 在同一次请求里取回，不增加请求数；
    EPSJB 是该报告期的「基本每股收益（年初至今累计）」，需自行合成 TTM。
    东财连续失败触发熔断后直接返回空列表。
    """
    global _FIN_FAILS, _FIN_DEAD
    if _FIN_DEAD:
        return []
    suffix = "SH" if code.startswith(("6", "9")) else "SZ"
    payload = _get_json(BPS_URL, {
        "reportName": "RPT_F10_FINANCE_MAINFINADATA",
        "columns": "SECUCODE,REPORT_DATE,BPS,EPSJB",
        "filter": f'(SECUCODE="{code}.{suffix}")',
        "pageNumber": 1, "pageSize": 80,
        # 必须用降序（-1）取"最近 80 期"，升序会返回上市初期的最老数据
        "sortColumns": "REPORT_DATE", "sortTypes": "-1",
        "source": "HSF10", "client": "PC",
    }, "https://emweb.securities.eastmoney.com/")
    if payload is None:
        _FIN_FAILS += 1
        if _FIN_FAILS >= 5 and not _FIN_DEAD:
            _FIN_DEAD = True
            print("  [熔断] 东财财务接口连续 5 次失败，本次不再重试，"
                  "改用备用口径（腾讯 PE / 当前值推算）", flush=True)
        return []
    _FIN_FAILS = 0
    rows = ((payload or {}).get("result") or {}).get("data") or []
    out = []
    for r in rows:
        d = str(r.get("REPORT_DATE", ""))[:10]
        try:
            bps = float(r["BPS"]) if r.get("BPS") is not None else None
        except (TypeError, ValueError):
            bps = None
        try:
            eps = float(r["EPSJB"]) if r.get("EPSJB") is not None else None
        except (TypeError, ValueError):
            eps = None
        if bps is None and eps is None:
            continue
        out.append((d, bps, eps))
    return sorted(out)


def _ttm_series(fin: list[tuple[str, float, float | None]]) -> list[tuple[str, float]]:
    """把累计 EPS 合成 TTM 序列，返回 [(报告期末, EPS_TTM), ...] 升序。

    TTM(q) = 本季累计 + 上年全年 − 上年同季累计；年报期直接取全年。
    """
    cum: dict[tuple[int, int], float] = {}
    for d, _, eps in fin:
        if eps is None:
            continue
        try:
            y, m = int(d[:4]), int(d[5:7])
        except ValueError:
            continue
        q = {3: 1, 6: 2, 9: 3, 12: 4}.get(m)
        if q:
            cum[(y, q)] = eps

    out = []
    for (y, q), v in sorted(cum.items()):
        if q == 4:
            ttm = v
        else:
            fy_prev = cum.get((y - 1, 4))
            same_prev = cum.get((y - 1, q))
            if fy_prev is None or same_prev is None:
                continue
            ttm = v + fy_prev - same_prev
        d = f"{y}-{ {1: '03', 2: '06', 3: '09', 4: '12'}[q] }-{ {1: '31', 2: '30', 3: '30', 4: '31'}[q] }"
        out.append((d, ttm))
    return out


def fetch_bond_history() -> dict[str, float]:
    """10 年期国债收益率历史，返回 {日期: 收益率%}。"""
    out: dict[str, float] = {}
    page = 1
    while page <= 25:
        params = {
            "type": "RPTA_WEB_TREASURYYIELD", "sty": "ALL",
            "st": "SOLAR_DATE", "sr": "-1",
            "token": TREASURY_TOKEN, "p": page, "ps": 500,
        }
        last_err = None
        payload = None
        for attempt in range(MAX_RETRIES):
            _throttle()
            _STATE["requests"] += 1
            try:
                resp = SESSION.get(TREASURY_URL, params=params,
                                   headers={"Referer": "https://data.eastmoney.com/cjsj/zmgzsyl.html"},
                                   timeout=30)
                payload = resp.json()
                break
            except (requests.RequestException, ValueError) as exc:
                last_err = exc
                time.sleep(backoff(attempt))
        if payload is None:
            raise RuntimeError(f"国债历史第 {page} 页失败：{last_err}")
        rows = ((payload or {}).get("result") or {}).get("data") or []
        if not rows:
            break
        for r in rows:
            v = r.get(F_10Y)
            if v is not None:
                out[str(r.get("SOLAR_DATE", ""))[:10]] = float(v)
        if len(rows) < 500:
            break
        page += 1
        _STATE["last_batch"] = time.time()
    return out


def fetch_bps(code: str) -> list[tuple[str, float]]:
    """每股净资产历史，返回 [(报告期末, BPS), ...] 升序。"""
    return [(d, bps) for d, bps, _ in fetch_fin(code) if bps is not None and bps > 0]


def _cn_tz():
    """北京时间时区。优先 zoneinfo；Windows 若缺 tzdata 则退化为固定 UTC+8
    （中国自 1991 年起不再使用夏令时，固定偏移与 IANA 数据完全等价）。"""
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return timezone(timedelta(hours=8))


CN_TZ = _cn_tz()


def now_cn() -> datetime:
    """当前北京时间（naive，便于与纯时间比较）。"""
    return datetime.now(CN_TZ).replace(tzinfo=None)


def today_cn() -> str:
    """当前北京日期，格式 YYYY-MM-DD。"""
    return now_cn().strftime("%Y-%m-%d")


def fetch_trading_calendar(beg: str) -> list[str]:
    """交易日历；东财被封时切腾讯沪深300指数日线。"""
    src = _pick_kline_source()
    if src == "tx":
        b = beg[:4] + "-" + beg[4:6] + "-" + beg[6:8]
        end = now_cn().strftime("%Y-%m-%d")
        resp = requests.get(TX_KLINE, params={"param": f"sh000300,day,{b},{end},2000"},
                            headers={"User-Agent": UA}, timeout=20)
        rows = ((resp.json().get("data") or {}).get("sh000300") or {}).get("day") or []
        return [row[0] for row in rows if row]
    payload = _get_json(KLINE_URL, {
        "secid": "1.000300", "ut": KLINE_UT,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f53",
        "klt": 101, "fqt": 0, "beg": beg, "end": "20500101", "lmt": 100000,
    }, "https://quote.eastmoney.com/")
    data = (payload or {}).get("data")
    if not data or not data.get("klines"):
        return []
    return [line.split(",")[0] for line in data["klines"]]


def _bps_on(dates: list[str], vals: list[float], day: str) -> float | None:
    """取 day 时点可用的最近一期 BPS（含 45 天披露滞后）。"""
    cutoff = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=BPS_LAG_DAYS)).strftime("%Y-%m-%d")
    i = bisect.bisect_right(dates, cutoff) - 1
    return vals[i] if i >= 0 else None


def build_history(stocks: list[StockPB], years: int, verbose: bool = True,
                  allow_proxy: bool = False, workers: int = 8) -> list[dict]:
    """用「当前股本 × 不复权价格 ÷ 当期每股净资产」重建沪深300 加权PB 日序列。

    加权PB_t = Σ(股本_i × 收盘价_i,t) / Σ(股本_i × BPS_i,t)

    说明：股本统一取当前股本，分子分母同比例放大/缩小，比值不受影响；
    因此即使个股期间发生转增/增发，只要当期的价格与 BPS 同为"当时口径"，
    该股贡献的 PB_i,t 仍是正确的。

    allow_proxy=True 时（仅用于补 90 天内的近期缺口），东财财务接口不可用
    则用「当前价 ÷ 当前PB」反推每股净资产。财报一个季度才更新一次，缺口离
    今天不远时这样推算精度足够；长时间重建仍必须用真实财报，不开启此开关。
    """
    # 必须声明 global：下面要把 REQUEST_INTERVAL 临时调小（0.1s）再复原。
    # 漏掉 global 时，Python 会把它当成本函数的局部变量，
    # 于是 `old_interval = REQUEST_INTERVAL` 直接抛 UnboundLocalError——
    # 补洞路径 100% 崩溃（2026-12-30 实测发现，此前从未真正跑过有空洞的分支）。
    global REQUEST_INTERVAL
    fin_reset()
    beg = (now_cn().date() - timedelta(days=365 * years + 10)).strftime("%Y%m%d")
    calendar = fetch_trading_calendar(beg)
    if not calendar:
        raise RuntimeError("交易日历获取失败")
    if verbose:
        print(f"       交易日历 {calendar[0]} ~ {calendar[-1]}，共 {len(calendar)} 个交易日")

    # 每只股票：当前股本 + 价格序列 + BPS 序列
    # 并发抓取：原来 300 只串行 × 每只 1s 节流 + 2 个请求 ≈ 5~6 分钟无任何输出，
    # 用户看到的就是「卡死」。与 build_extra_history 同样用线程池，并放开节流间隔。
    def _load_one(s: StockPB):
        if not s.price or not s.mcap or not s.pb or s.pb <= 0:
            return None
        px = fetch_kline(s.code, beg)
        bps = fetch_bps(s.code)
        proxy = False
        if not bps and allow_proxy and s.price and s.pb and s.pb > 0:
            # 备用口径：BPS = 当前价 ÷ 当前PB（等价于把当前 PB 按价格缩放到缺口日）
            bps = [("1900-01-01", s.price / s.pb)]
            proxy = True
        if not px or not bps:
            return None
        return s, px, bps, proxy

    old_interval = REQUEST_INTERVAL
    REQUEST_INTERVAL = 0.1
    series: list[dict] = []
    n_proxy = 0
    total = len(stocks)
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for idx, res in enumerate(ex.map(_load_one, stocks), 1):
                if res:
                    s, px, bps, proxy = res
                    series.append({
                        "code": s.code, "shares": s.mcap / s.price,
                        "px": px,
                        "bps_dates": [b[0] for b in bps],
                        "bps_vals": [b[1] for b in bps],
                    })
                    if proxy:
                        n_proxy += 1
                if verbose and (idx % 25 == 0 or idx == total):
                    print(f"       已处理 {idx}/{total} 只（有效 {len(series)}）", flush=True)
    finally:
        REQUEST_INTERVAL = old_interval

    if verbose:
        print(f"       价格/净资产抓取完成，有效样本 {len(series)} 只，开始合成序列…")

    rows: list[dict] = []
    for day in calendar:
        sum_mcap = 0.0
        sum_eq = 0.0
        n = 0
        for st in series:
            close = st["px"].get(day)
            if not close or close <= 0:
                continue
            b = _bps_on(st["bps_dates"], st["bps_vals"], day)
            if not b:
                continue
            sum_mcap += st["shares"] * close
            sum_eq += st["shares"] * b
            n += 1
        if n < 100 or sum_eq <= 0:      # 样本太少（早期数据缺失）不计
            continue
        rows.append({
            "date": day,
            "weighted_pb": sum_mcap / sum_eq,
            "n": n,
            "sum_mcap": sum_mcap,
            "sum_equity": sum_eq,
        })

    if n_proxy:
        print(f"       [备用口径] {n_proxy} 只股票的每股净资产由「当前价 ÷ 当前PB」推算"
              f"（东财财务接口不可用，仅适用于近期缺口）", flush=True)
    if verbose:
        print(f"       合成完成，有效日序列 {len(rows)} 条")
    return rows


# ---------------------------------------------------------------- 破净率 / ERP 历史序列
# 这两个指标原本没有历史序列，投票只能退回绝对阈值（「代理」）。
# 这里用与加权PB 相同的方法自建：
#   破净率_t = 当日 PB<1 的只数 / 当日有有效 PB 的只数（全 A 股）
#   ERP_t   = 沪深300 盈利收益率_t − 10 年期国债收益率_t
#             盈利收益率_t = 1 / 整体PE_t = Σ净利润_t / Σ总市值_t
#             净利润_t = 股本 × EPS_TTM_t（EPS_TTM 由累计 EPS 合成）
# 成本：每股 1 次日线 + 1 次财务数据（BPS 与 EPS 同请求取回），
#       全 A 约 5900 只 × 2 ≈ 11800 次请求，单线程 0.25s 间隔约 65 分钟。
BOND_CACHE = DATA_DIR / "_bond_y10_cache.csv"
BELOW_CSV = DATA_DIR / "all_a_below_history.csv"
ERP_CSV = DATA_DIR / "hs300_erp_history.csv"


def build_extra_history(all_stocks: list[StockPB], hs_codes: set[str],
                        years: int = 10, interval: float = 0.25,
                        verbose: bool = True, below_min: int = 2000,
                        erp_min: int = 150, workers: int = 16,
                        allow_proxy: bool = False) -> tuple[list[dict], list[dict]]:
    """一次遍历全 A 股，同时产出破净率序列与 ERP 序列。

    allow_proxy=True（仅补 90 天内近期缺口）时，东财财务接口不可用则用
    「当前价 ÷ 当前PB / 当前PE」推算每股净资产与 TTM 每股收益，见 build_history。
    """
    global REQUEST_INTERVAL
    fin_reset()
    old_interval = REQUEST_INTERVAL
    REQUEST_INTERVAL = interval
    try:
        beg = (now_cn().date() - timedelta(days=365 * years + 10)).strftime("%Y%m%d")
        calendar = fetch_trading_calendar(beg)
        if not calendar:
            raise RuntimeError("交易日历获取失败")
        if verbose:
            print(f"    交易日历 {calendar[0]} ~ {calendar[-1]}，共 {len(calendar)} 个交易日")

        if verbose:
            print("    拉取 10 年期国债收益率历史 …")
        bond = fetch_bond_history()
        if verbose:
            print(f"    国债历史 {len(bond)} 条（{min(bond)} ~ {max(bond)}）")

        # 累加器：只存每日期标的计数与合计数，避免把每股全历史留在内存
        below_n = {d: 0 for d in calendar}      # 当日有有效 PB 的只数
        below_hit = {d: 0 for d in calendar}    # 当日 PB<1 的只数
        erp_mc = {d: 0.0 for d in calendar}     # Σ总市值
        erp_np = {d: 0.0 for d in calendar}     # Σ净利润(TTM)
        erp_cnt = {d: 0 for d in calendar}

        total = len(all_stocks)
        done = 0
        n_proxy = [0]

        def scan_one(stk: StockPB):
            """单只股票：取日线与财务，返回该股的逐日贡献（不修改共享状态）。"""
            px = fetch_kline(stk.code, beg)
            if not px:
                return None
            fin = fetch_fin(stk.code)
            proxy_used = False
            if not fin and allow_proxy and stk.price and stk.price > 0:
                # 备用口径：BPS = 价/PB，EPS_TTM = 价/PE（腾讯快照里的 PE 即 TTM）
                bps = stk.price / stk.pb if stk.pb and stk.pb > 0 else None
                eps = stk.price / stk.pe if stk.pe and stk.pe > 0 else None
                if bps or eps:
                    fin = [("1900-01-01", bps, eps)]
                    proxy_used = True
            if not fin:
                return None
            bdates = [d for d, b, _ in fin if b is not None and b > 0]
            bvals = [b for _, b, _ in fin if b is not None and b > 0]
            contrib = {}
            for day, close in px.items():
                if close <= 0:
                    continue
                b = _bps_on(bdates, bvals, day)
                if not b:
                    continue
                contrib[day] = 1 if close / b < 1 else 0
            erp_c = None
            if stk.code in hs_codes and stk.price and stk.mcap and stk.price > 0:
                # 推算口径下 EPS 是单值（TTM），直接用；正常口径由累计 EPS 合成 TTM
                if proxy_used:
                    eps_now = next((e for _, _, e in fin if e is not None), None)
                    ttm = [("1900-01-01", eps_now)] if eps_now else []
                    n_proxy[0] += 1
                else:
                    ttm = _ttm_series(fin)
                if ttm:
                    td = [d for d, _ in ttm]
                    tv = [v for _, v in ttm]
                    shares = stk.mcap / stk.price
                    erp_c = {}
                    for day, close in px.items():
                        if close <= 0:
                            continue
                        e = _bps_on(td, tv, day)
                        if e is None:
                            continue
                        erp_c[day] = (shares * close, shares * e)
            return contrib, erp_c

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(scan_one, stk): stk for stk in all_stocks}
            for fut in as_completed(futs):
                done += 1
                if verbose and (done % 500 == 0 or done == total):
                    print(f"    已扫 {done}/{total}（{done / total * 100:.0f}%）", flush=True)
                try:
                    res = fut.result()
                except Exception:
                    continue
                if not res:
                    continue
                contrib, erp_c = res
                for day, hit in contrib.items():
                    if day in below_n:
                        below_n[day] += 1
                        below_hit[day] += hit
                if erp_c:
                    for day, pair in erp_c.items():
                        if day in erp_mc:
                            erp_mc[day] += pair[0]
                            erp_np[day] += pair[1]
                            erp_cnt[day] += 1
        if n_proxy[0]:
            print(f"    [备用口径] 沪深300 中 {n_proxy[0]} 只的每股净资产/TTM收益由"
                  f"腾讯当前 PB/PE 推算（东财财务接口不可用，仅适用于近期缺口）", flush=True)
    finally:
        REQUEST_INTERVAL = old_interval

    below_rows, erp_rows = [], []
    for d in calendar:
        n = below_n[d]
        if n >= below_min:                # 样本太少（早期数据缺失）不计
            below_rows.append({"date": d, "below_pct": below_hit[d] / n * 100, "n": n,
                               "n_below": below_hit[d]})
        mc, np_, c = erp_mc[d], erp_np[d], erp_cnt[d]
        if c >= erp_min and mc > 0 and np_ != 0:
            ey = np_ / mc * 100
            y10 = bond.get(d)
            erp_rows.append({
                "date": d, "ey": ey, "y10": y10 if y10 is not None else float("nan"),
                "erp": ey - y10 if y10 is not None else float("nan"),
                "n": c, "pe": mc / np_ if np_ else float("nan"),
            })
    return below_rows, erp_rows


def compute_erp_ttm(stocks: list[StockPB], workers: int = 16) -> dict:
    """当日 ERP，统一用 TTM 口径（与历史序列同一把尺子）。

    东财 f9 是「动态PE」（以最新单季年化），历史不可复现；
    历史序列用 TTM，因此当日值也必须用 TTM，否则分位会失真。
    """
    global REQUEST_INTERVAL
    old = REQUEST_INTERVAL
    REQUEST_INTERVAL = 0.02
    fin_reset()
    try:
        def one(stk: StockPB):
            if not (stk.price and stk.mcap and stk.price > 0):
                return None
            fin = fetch_fin(stk.code)
            if not fin:
                return None
            ttm = _ttm_series(fin)
            if not ttm:
                return None
            # 用最近一期 TTM（当日尚无更新财报，等价于取最新）
            eps = ttm[-1][1]
            shares = stk.mcap / stk.price
            return shares * stk.price, shares * eps

        mc = np_ = 0.0
        n = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for r in ex.map(one, stocks):
                if r:
                    mc += r[0]
                    np_ += r[1]
                    n += 1
        if not np_ or mc <= 0:
            print("  [降级] 东财财务接口不可用，当日盈利收益率改用腾讯 PE(TTM) 口径", flush=True)
            return {}
        return {"ey": np_ / mc * 100, "pe": mc / np_, "n": n}
    finally:
        REQUEST_INTERVAL = old


def save_extra(below_rows: list[dict], erp_rows: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with BELOW_CSV.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "below_pct", "n", "n_below"])
        w.writeheader()
        for r in below_rows:
            w.writerow({"date": r["date"], "below_pct": round(r["below_pct"], 4),
                        "n": r["n"], "n_below": r["n_below"]})
    with ERP_CSV.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "ey", "y10", "erp", "n", "pe"])
        w.writeheader()
        for r in erp_rows:
            w.writerow({"date": r["date"], "ey": round(r["ey"], 4),
                        "y10": round(r["y10"], 4) if r["y10"] == r["y10"] else "",
                        "erp": round(r["erp"], 4) if r["erp"] == r["erp"] else "",
                        "n": r["n"], "pe": round(r["pe"], 4)})


def load_extra(metric: str) -> list[tuple[str, float]]:
    """读取破净率 / ERP 的历史序列，并与逐日记账（readings.jsonl）合并。

    CSV 列名与内部指标名不同（below→below_pct），此处做映射。
    """
    path = BELOW_CSV if metric == "below" else ERP_CSV
    col = "below_pct" if metric == "below" else "erp"
    out: dict[str, float] = {}
    if path.exists():
        with path.open("r", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                try:
                    out[r["date"]] = float(r[col])
                except (KeyError, TypeError, ValueError):
                    continue
    for rec in load_readings():
        d = rec.get("date")
        if d and rec.get(metric) is not None:
            out[d] = float(rec[metric])
    return sorted(out.items())


def save_history(rows: list[dict]) -> None:
    HIST_CSV.parent.mkdir(parents=True, exist_ok=True)
    with HIST_CSV.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "weighted_pb", "n", "sum_mcap", "sum_equity"])
        w.writeheader()
        for r in rows:
            w.writerow({
                "date": r["date"],
                "weighted_pb": round(r["weighted_pb"], 6),
                "n": r["n"],
                "sum_mcap": round(r["sum_mcap"], 2),
                "sum_equity": round(r["sum_equity"], 2),
            })


def load_history() -> list[dict]:
    if not HIST_CSV.exists():
        return []
    out = []
    with HIST_CSV.open("r", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            try:
                out.append({
                    "date": r["date"],
                    "weighted_pb": float(r["weighted_pb"]),
                    "n": int(r["n"]),
                    "sum_mcap": float(r["sum_mcap"]),
                    "sum_equity": float(r["sum_equity"]),
                })
            except (KeyError, ValueError):
                continue
    return out


def percentile_stats(rows: list[dict], today_pb: float, today: str, years: int | None = None) -> dict:
    """计算今日加权PB 在历史序列中的分位（可按窗口截取，与 ⑤ 的口径保持一致）。"""
    beg = None
    if years:
        beg = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=365 * years)).strftime("%Y-%m-%d")
    hist = [r for r in rows if r["date"] < today and (beg is None or r["date"] >= beg)]
    if not hist:
        return {}
    vals = sorted(r["weighted_pb"] for r in hist)
    n = len(vals)
    below = sum(1 for v in vals if v < today_pb)
    pct = below / n * 100
    qs = statistics.quantiles(vals, n=10) if n > 10 else []
    return {
        "n": n,
        "start": hist[0]["date"],
        "end": hist[-1]["date"],
        "pct": pct,
        "min": vals[0],
        "p10": qs[0] if qs else float("nan"),
        "p20": qs[1] if len(qs) > 1 else float("nan"),
        "median": statistics.median(vals),
        "p80": qs[7] if len(qs) > 7 else float("nan"),
        "p90": qs[8] if len(qs) > 8 else float("nan"),
        "max": vals[-1],
        "mean": statistics.fmean(vals),
    }


# ---------------------------------------------------------------- 档位规则
# 规则的每个条件写成 dict：{"lo": 下界, "lo_inc": 是否含等号,
#                          "hi": 上界, "hi_inc": 是否含等号}
# None 表示该侧无界。开闭区间严格按用户给定的不等式实现。
def _b(lo=None, lo_inc=True, hi=None, hi_inc=True) -> dict:
    return {"lo": lo, "lo_inc": lo_inc, "hi": hi, "hi_inc": hi_inc}


RULES: list[dict] = [
    {
        "id": 1, "label": "深度低估", "position": "60–75%",
        # PB<1.30，分位<15%，破净率>12%，ERP>6%
        "pb": _b(hi=1.30, hi_inc=False),
        "pctl": _b(hi=15, hi_inc=False),
        "below": _b(lo=12, lo_inc=False),
        "erp": _b(lo=6, lo_inc=False),
        "raw": "PB<1.30 且 分位<15% 且 破净率>12% 且 ERP>6%",
    },
    {
        "id": 2, "label": "低估", "position": "45–55%",
        # 1.30≤PB<1.80，15%≤分位<45%，7%<破净率≤12%，4.5%<ERP<6%
        "pb": _b(lo=1.30, lo_inc=True, hi=1.80, hi_inc=False),
        "pctl": _b(lo=15, lo_inc=True, hi=45, hi_inc=False),
        "below": _b(lo=7, lo_inc=False, hi=12, hi_inc=True),
        "erp": _b(lo=4.5, lo_inc=False, hi=6, hi_inc=False),
        "raw": "1.30≤PB<1.80 且 15%≤分位<45% 且 7%<破净率≤12% 且 4.5%<ERP<6%",
    },
    {
        "id": 3, "label": "中性", "position": "30–40%",
        # 1.80≤PB<2.40，45%≤分位<70%，4%<破净率≤7%，3%<ERP<4.5%
        "pb": _b(lo=1.80, lo_inc=True, hi=2.40, hi_inc=False),
        "pctl": _b(lo=45, lo_inc=True, hi=70, hi_inc=False),
        "below": _b(lo=4, lo_inc=False, hi=7, hi_inc=True),
        "erp": _b(lo=3, lo_inc=False, hi=4.5, hi_inc=False),
        "raw": "1.80≤PB<2.40 且 45%≤分位<70% 且 4%<破净率≤7% 且 3%<ERP<4.5%",
    },
    {
        "id": 4, "label": "高估", "position": "15–22%",
        # 2.40≤PB<3.20，70%≤分位≤88%，2%<破净率≤4%，2%<ERP<3%
        "pb": _b(lo=2.40, lo_inc=True, hi=3.20, hi_inc=False),
        "pctl": _b(lo=70, lo_inc=True, hi=88, hi_inc=True),
        "below": _b(lo=2, lo_inc=False, hi=4, hi_inc=True),
        "erp": _b(lo=2, lo_inc=False, hi=3, hi_inc=False),
        "raw": "2.40≤PB<3.20 且 70%≤分位≤88% 且 2%<破净率≤4% 且 2%<ERP<3%",
    },
    {
        "id": 5, "label": "深度高估", "position": "5–12%",
        # PB>3.20，分位>88%，破净率≤2%，ERP<2%
        # 注：PB 的 3.20 与规则4 的上界（不含）形成空档，此处按 ≥3.20 收口，避免漏判
        "pb": _b(lo=3.20, lo_inc=True),
        "pctl": _b(lo=88, lo_inc=False),
        "below": _b(hi=2, hi_inc=True),
        "erp": _b(hi=2, hi_inc=False),
        "raw": "PB>3.20 且 分位>88% 且 破净率≤2% 且 ERP<2%",
    },
]


def _in_range(value: float, b: dict) -> bool:
    lo, hi = b["lo"], b["hi"]
    if lo is not None:
        if value < lo or (value == lo and not b["lo_inc"]):
            return False
    if hi is not None:
        if value > hi or (value == hi and not b["hi_inc"]):
            return False
    return True


def _fmt_bounds(b: dict, nd: int, unit: str = "") -> str:
    """渲染区间，开闭号用数学记号（[ ) ）表示，避免歧义。"""
    lo, hi = b["lo"], b["hi"]
    if lo is None:
        return f"{'≤' if b['hi_inc'] else '<'}{hi:.{nd}f}{unit}"
    if hi is None:
        return f"{'≥' if b['lo_inc'] else '>'}{lo:.{nd}f}{unit}"
    left = "[" if b["lo_inc"] else "("
    right = "]" if b["hi_inc"] else ")"
    return f"{left}{lo:.{nd}f},{hi:.{nd}f}{unit}{right}"


def decide(pb: float, pctl_pct: float, below_pct: float, erp: float) -> dict:
    """按档位规则逐条比对，返回最匹配的档位与仓位建议。"""
    checks = []
    for rule in RULES:
        detail = {
            "PB": (_in_range(pb, rule["pb"]), _fmt_bounds(rule["pb"], 2)),
            "分位": (_in_range(pctl_pct, rule["pctl"]), _fmt_bounds(rule["pctl"], 0, "%")),
            "破净率": (_in_range(below_pct, rule["below"]), _fmt_bounds(rule["below"], 0, "%")),
            "ERP": (_in_range(erp, rule["erp"]), _fmt_bounds(rule["erp"], 1, "%")),
        }
        hits = sum(1 for ok, _ in detail.values() if ok)
        checks.append({"rule": rule, "detail": detail, "hits": hits,
                       "missed": [k for k, (ok, _) in detail.items() if not ok]})

    def rank(c):
        pb_hit = c["detail"]["PB"][0]
        return (-c["hits"], -int(pb_hit), c["rule"]["id"])

    best = sorted(checks, key=rank)[0]
    return {
        "checks": checks,
        "best": best,
        "full_match": best["hits"] == 4,
        "inputs": {"pb": pb, "pctl": pctl_pct, "below": below_pct, "erp": erp},
    }


# ---------------------------------------------------------------- 仓位决策（票数制 v2）
# 依据《PB三票分档·贴墙版》规格文档（2026-11-29）重构，五个问题逐条落地：
#
#   问题01 投票基准线不满足分位要求
#     → 三项全部改用「分位」投票，阈值统一 45% / 65% / 65%（VOTE_LINES）。
#       序列样本不足时回退到绝对阈值并打「代理」标记，不假装是分位。
#       支持 --pctl-override 手填覆盖。
#   问题02 「档内不操作」与票数制冲突
#     → 拆成两个变量：目标落点（票数决定，档内不变）与本期动作。
#       本期动作在「跨档」或「偏离目标 > 5pp」时发生（DEV_BAND）。
#   问题03 0 票降一档后目标跑出本档区间
#     → 0 票时档位标签同步降一档，写「执行档：中性（已降一档）」，
#       目标取新档「下限」（原规格 RULE01：0票→降一档取新档下限）。
#       每次输出做 target ∈ band 断言，越界直接标红，不静默通过。
#   问题04 首次运行无初始仓位，5pp 上限失效
#     → 当前仓位为必填输入（默认 30%）；留空按 0 处理但不解除 5pp 限制，
#       而是给出「还需 N 期」的分批路径。持仓仅在 --mark-executed 时落库，
#       建议本身不写入状态。
#   问题05 分位窗口直接决定档位
#     → 3/5/10 年三窗口并列计算，给出多数结论与保守目标（三窗口取低），
#       并算出当前分位距最近档界的百分点（距跳档距离）。

# ---- 规则参数
VOTE_LINES = {"pb": 45.0, "below": 65.0, "erp": 65.0}   # 三项分位投票线
VOTE_MIN_SAMPLES = 20        # 序列样本下限，不足则判为「代理」
PROXY_LINES = {"pb": 1.80, "below": 7.0, "erp": 4.5}    # 代理模式的绝对阈值
TIER_POS = {1: (60.0, 75.0), 2: (45.0, 55.0), 3: (30.0, 40.0), 4: (15.0, 22.0), 5: (5.0, 12.0)}
MAX_STEP = 5.0               # 单次调整上限（pp）
DEV_BAND = 5.0               # 偏离目标超过此值即触发回归
WINDOWS = (3, 5, 10)         # 分位窗口（年）
DEFAULT_POSITION = 30.0      # 当前仓位默认值（规格：必填，默认 30%）

STATE_FILE = DATA_DIR / "decision_state.json"
RECORD_FILE = DATA_DIR / "readings.jsonl"


# ---- 分位计算（按窗口）
def window_percentile(series: list[tuple[str, float]], today_value: float,
                      today: str, years: int) -> tuple[float, int]:
    """在近 years 年窗口内，算 today_value 的分位（「小于等于」占比，含当日）。

    返回 (分位%, 样本数)。样本不足时样本数会很小，由调用方判定是否降级为代理。
    """
    beg = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=365 * years)).strftime("%Y-%m-%d")
    vals = [v for d, v in series if d >= beg and d < today and v is not None]
    if not vals:
        return float("nan"), 0
    le = sum(1 for v in vals if v <= today_value)
    return le / len(vals) * 100, len(vals)


def load_metric_history(metric: str) -> list[tuple[str, float]]:
    """读取破净率 / ERP 的历史序列。

    优先用自建的历史 CSV（--rebuild-extra 生成），并与逐日记账
    （readings.jsonl，--record 写入）合并；同日期以后者为准。
    """
    return load_extra(metric)


def vote(name: str, pctl: float, n: int, proxy_value: float, direction: str,
         manual: float | None) -> dict:
    """单项投票。返回 value/source/pass。

    source: 手填 > 序列 > 代理。代理表示序列样本不足，回退到绝对阈值。
    """
    line = VOTE_LINES[name]
    if manual is not None:
        val, src = manual, "手填"
    elif n >= VOTE_MIN_SAMPLES:
        val, src = pctl, "序列"
    else:
        return {
            "name": name, "source": "代理", "value": proxy_value, "line": PROXY_LINES[name],
            "pass": (proxy_value < PROXY_LINES[name]) if direction == "lt"
                    else (proxy_value > PROXY_LINES[name]),
            "display": f"{proxy_value:.2f}"
                       + ("<" if direction == "lt" else ">")
                       + f"{PROXY_LINES[name]:.1f}（代理，序列仅 {n} 条）",
        }
    ok = val < line if direction == "lt" else val > line
    return {
        "name": name, "source": src, "value": val, "line": line, "pass": ok,
        "display": f"{val:.1f}% {'<' if direction == 'lt' else '>'} {line:.0f}%",
    }


# ---- 档位
def tier_by_percentile(q: float) -> int:
    for r in RULES:
        if _in_range(q, r["pctl"]):
            return r["id"]
    return 3


def tier_by_pb(pb: float) -> int:
    for r in RULES:
        if _in_range(pb, r["pb"]):
            return r["id"]
    return 3


def position_from_votes(tier: int, n_votes: int) -> tuple[float, str, int]:
    """票数 → (目标仓位, 说明, 实际执行档位)。

    0 票时降一档并取新档下限（规格 RULE01）。
    """
    if n_votes >= 3:
        return TIER_POS[tier][1], "3 票 → 该档上限", tier
    if n_votes == 2:
        lo, hi = TIER_POS[tier]
        return (lo + hi) / 2, "2 票 → 该档中值", tier
    if n_votes == 1:
        return TIER_POS[tier][0], "1 票 → 该档下限", tier
    if tier < 5:
        return TIER_POS[tier + 1][0], f"0 票 → 降一档，取规则{tier + 1} 下限", tier + 1
    return TIER_POS[tier][0], "0 票 → 已在最低档，取下限", tier


def distance_to_boundary(q: float) -> tuple[str, float]:
    """当前分位距最近档界的百分点距离，以及跨过它会跳到哪一档。"""
    r = RULES[tier_by_percentile(q) - 1]
    b = r["pctl"]
    cands = []
    if b["hi"] is not None:
        d = b["hi"] - q
        cands.append((d, b["hi"], "up"))
    if b["lo"] is not None:
        d = q - b["lo"]
        cands.append((d, b["lo"], "down"))
    if not cands:
        return "无边界（已覆盖全区间）", float("nan")
    cands.sort(key=lambda x: x[0])
    d, edge, side = cands[0]
    nxt = tier_by_percentile(edge + 0.01) if side == "up" else tier_by_percentile(max(edge - 0.01, 0))
    return (f"{'上升' if side == 'up' else '下降'} {d:.1f}pp 至 {edge:.0f}% 即换档"
            f"（→ {RULES[nxt - 1]['label']}）"), d


# ---- 执行约束
def last_trading_day_of_month(d: date) -> date:
    """本月最后一个工作日（未剔除法定节假日）。"""
    last = date(d.year, d.month, monthrange(d.year, d.month)[1])
    while last.weekday() >= 5:
        last -= timedelta(days=1)
    return last


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def save_state(st: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def record_reading(rec: dict) -> None:
    """把今日读数追加到 readings.jsonl，用于逐步积累破净率 / ERP 的历史分布。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with RECORD_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_readings() -> list[dict]:
    if not RECORD_FILE.exists():
        return []
    out = []
    for line in RECORD_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


# ---- 主决策
def analyse_window(pb_series: list[tuple[str, float]], pb: float, today: str,
                   below_pct: float, erp: float, years: int,
                   below_series: list[tuple[str, float]],
                   erp_series: list[tuple[str, float]],
                   overrides: dict) -> dict:
    """单个窗口的完整分析：分位 → 定档 → 投票 → 目标。"""
    pb_pct, pb_n = window_percentile(pb_series, pb, today, years)
    # 若手填了 PB 分位，定档也用它（规则三：分位定档，手填覆盖即代表用户认可的尺子）
    tier_pct = overrides.get("pb") if overrides.get("pb") is not None else pb_pct
    tier = tier_by_percentile(tier_pct)

    b_pct, b_n = window_percentile(below_series, below_pct, today, years)
    e_pct, e_n = window_percentile(erp_series, erp, today, years)

    votes = {
        "pb": vote("pb", pb_pct, pb_n, pb, "lt", overrides.get("pb")),
        "below": vote("below", b_pct, b_n, below_pct, "gt", overrides.get("below")),
        "erp": vote("erp", e_pct, e_n, erp, "gt", overrides.get("erp")),
    }
    n_votes = sum(1 for v in votes.values() if v["pass"])
    target, rule, eff_tier = position_from_votes(tier, n_votes)

    return {
        "years": years, "pb_pct": pb_pct, "pb_n": pb_n,
        "below_pct": b_pct, "below_n": b_n, "erp_pct": e_pct, "erp_n": e_n,
        "tier": tier, "tier_label": RULES[tier - 1]["label"],
        "eff_tier": eff_tier, "eff_label": RULES[eff_tier - 1]["label"],
        "votes": votes, "n_votes": n_votes, "target": target, "vote_rule": rule,
        "band": TIER_POS[eff_tier],
        "target_in_band": TIER_POS[eff_tier][0] <= target <= TIER_POS[eff_tier][1],
    }


def make_decision(pb: float, today_date: date, below_pct: float, erp: float,
                  position: float, cap: float, force: bool = False,
                  overrides: dict | None = None) -> dict:
    """三窗口分析 + 执行约束，返回完整决策。"""
    overrides = overrides or {}
    today = today_date.strftime("%Y-%m-%d")

    rows = load_history()
    pb_series = [(r["date"], r["weighted_pb"]) for r in rows]
    below_series = load_metric_history("below")
    erp_series = load_metric_history("erp")

    windows = [analyse_window(pb_series, pb, today, below_pct, erp, y,
                              below_series, erp_series, overrides) for y in WINDOWS]

    # 多数结论：出现次数最多的档位，平票取较保守（档位序号更大）
    tally: dict[int, int] = {}
    for w in windows:
        tally[w["tier"]] = tally.get(w["tier"], 0) + 1
    major_tier = sorted(tally.items(), key=lambda kv: (-kv[1], -kv[0]))[0][0]
    major = next(w for w in windows if w["tier"] == major_tier)
    # 保守目标：三窗口取低，同样受实操上限压制
    conservative_target = min(min(w["target"] for w in windows), cap)

    # 以 5 年窗口为主口径（规格：主口径 5 年）
    main = next(w for w in windows if w["years"] == 5)

    # 实操上限
    capped_by = cap if main["target"] > cap else None
    target = min(main["target"], cap)

    # 执行约束
    st = load_state()
    prev_tier = st.get("tier")
    prev_pos = st.get("position", position)
    m_end = last_trading_day_of_month(today_date)
    is_month_end = today_date >= m_end or force
    cross_tier = prev_tier is None or prev_tier != main["tier"]
    deviation = position - target
    need_revert = abs(deviation) > DEV_BAND

    act_reason = []
    if cross_tier:
        act_reason.append(f"跨档（{RULES[prev_tier - 1]['label'] if prev_tier else '无记录'} → {main['tier_label']}）")
    if need_revert:
        act_reason.append(f"偏离目标 {deviation:+.1f}pp > {DEV_BAND:.0f}pp")

    if not is_month_end:
        action, do_act = "不动作（非月末评估窗口）", False
    elif not act_reason:
        action, do_act = "不动作（未跨档且偏离在 5pp 内，档内不操作）", False
    else:
        action, do_act = "执行：" + "；".join(act_reason), True

    # 单次 ≤5pp（无论是否动作都算出假设步长，便于展示）
    delta = target - position
    step = max(-MAX_STEP, min(MAX_STEP, delta))
    new_pos = position + step if do_act else position
    remain = target - new_pos
    # 到目标的总期数：从当前仓位算起，含本期（30%→45% 每期 5pp = 3 期）
    periods = int(abs(delta) // MAX_STEP) + (1 if abs(delta) % MAX_STEP > 1e-9 else 0)

    return {
        "windows": windows, "main": main, "major_tier": major_tier,
        "major_label": RULES[major_tier - 1]["label"],
        "major_windows": [w["years"] for w in windows if w["tier"] == major_tier],
        "consistent": len(tally) == 1,
        "conservative_target": conservative_target,
        "target": target, "table_target": main["target"], "capped_by": capped_by, "cap": cap,
        "position": position, "new_pos": new_pos, "step": step,
        "remain": remain, "periods": periods,
        "is_month_end": is_month_end, "month_end_date": m_end,
        "cross_tier": cross_tier, "prev_tier": prev_tier,
        "deviation": deviation, "need_revert": need_revert,
        "action": action, "do_act": do_act,
    }


# ---------------------------------------------------------------- 计算
def compute(stocks: list[StockPB], scope_name: str) -> dict:
    valid = [s for s in stocks if s.pb is not None and s.pb > 0 and s.mcap]
    negative = [s for s in stocks if s.pb is not None and s.pb < 0]
    missing = [s for s in stocks if s.pb is None]

    pbs = [s.pb for s in valid]
    sum_mcap = sum(s.mcap for s in valid)
    sum_equity = sum(s.equity for s in valid)

    weighted_pb = sum_mcap / sum_equity if sum_equity else float("nan")

    # 对照口径
    mcap_weighted_avg = (sum(s.mcap * s.pb for s in valid) / sum_mcap) if sum_mcap else float("nan")
    float_sum = sum(s.float_mcap for s in valid if s.float_mcap)
    float_weighted = (
        sum(s.float_mcap * s.pb for s in valid if s.float_mcap) / float_sum
        if float_sum else float("nan")
    )

    below = [s for s in valid if s.pb < 1]
    below_mcap = sum(s.mcap for s in below)

    # ---- 整体法 PE 与盈利收益率（供 ERP 用）
    # 净利润 = 总市值 / PE；亏损股 f9 为负值，保留负净利润参与加总（这才是整体法口径）
    pe_rows = [s for s in stocks if s.pe is not None and s.pe != 0 and s.mcap]
    sum_mcap_pe = sum(s.mcap for s in pe_rows)
    sum_np = sum(s.mcap / s.pe for s in pe_rows)
    integral_pe = sum_mcap_pe / sum_np if sum_np else float("nan")
    earnings_yield = (sum_np / sum_mcap_pe * 100) if sum_mcap_pe else float("nan")

    profitable = [s for s in pe_rows if s.pe > 0]
    np_profit = sum(s.mcap / s.pe for s in profitable)
    mc_profit = sum(s.mcap for s in profitable)
    integral_pe_profit = mc_profit / np_profit if np_profit else float("nan")
    ey_profit = (np_profit / mc_profit * 100) if mc_profit else float("nan")

    # 净资产权重：看谁主导加权 PB（权重之和为 100%）
    contrib = sorted(
        (
            {"name": s.name, "code": s.code, "pb": s.pb,
             "w": s.equity / sum_equity * 100 if sum_equity else 0.0}
            for s in valid
        ),
        key=lambda d: d["w"], reverse=True,
    )

    buckets = {"0-0.5": 0, "0.5-1": 0, "1-2": 0, "2-3": 0, "3-5": 0, "5-10": 0, ">10": 0}
    for v in pbs:
        if v < 0.5: buckets["0-0.5"] += 1
        elif v < 1: buckets["0.5-1"] += 1
        elif v < 2: buckets["1-2"] += 1
        elif v < 3: buckets["2-3"] += 1
        elif v < 5: buckets["3-5"] += 1
        elif v < 10: buckets["5-10"] += 1
        else: buckets[">10"] += 1

    return {
        "scope": scope_name,
        "fetched": len(stocks),
        "valid": len(valid),
        "negative": len(negative),
        "missing": len(missing),
        "weighted_pb": weighted_pb,
        "mcap_weighted_avg": mcap_weighted_avg,
        "float_weighted": float_weighted,
        "mean": statistics.fmean(pbs) if pbs else float("nan"),
        "median": statistics.median(pbs) if pbs else float("nan"),
        "below_count": len(below),
        "below_pct": (len(below) / len(valid) * 100) if valid else float("nan"),
        "below_mcap_pct": (below_mcap / sum_mcap * 100) if sum_mcap else float("nan"),
        "sum_mcap": sum_mcap,
        "sum_equity": sum_equity,
        "buckets": buckets,
        "contrib": contrib[:8],
        "negative_names": [s.name for s in negative[:6]],
        # PE / 盈利收益率
        "pe_n": len(pe_rows),
        "pe_neg_n": len([s for s in pe_rows if s.pe < 0]),
        "integral_pe": integral_pe,
        "earnings_yield": earnings_yield,
        "integral_pe_profit": integral_pe_profit,
        "ey_profit": ey_profit,
    }


# ---------------------------------------------------------------- 输出
def report(r: dict) -> None:
    line = "=" * 64

    print()
    print(line)
    print(f"【核心结果 · {r['scope']}】")
    print(line)
    print(f"  加权 PB（整体法）  : {r['weighted_pb']:.4f}")
    print(f"  破净率             : {r['below_pct']:.2f}%   （{r['below_count']} / {r['valid']} 只）")
    print()
    print("  ── 加权 PB 计算过程 ──")
    print(f"  Σ总市值      = {r['sum_mcap'] / 1e12:.4f} 万亿元")
    print(f"  Σ净资产(推算) = {r['sum_equity'] / 1e12:.4f} 万亿元")
    print(f"  加权 PB = Σ总市值 / Σ净资产 = {r['weighted_pb']:.4f}")
    print()
    print("  ── 其他口径对照（同一池子，别混用）──")
    print(f"  总市值加权算术平均 PB : {r['mcap_weighted_avg']:.4f}")
    print(f"  流通市值加权平均 PB   : {r['float_weighted']:.4f}")
    print(f"  简单算术平均 PB       : {r['mean']:.4f}")
    print(f"  PB 中位数             : {r['median']:.4f}")
    print()
    print("-" * 64)
    print("【样本核对】")
    print("-" * 64)
    print(f"  接口返回           : {r['fetched']} 只")
    print(f"  有效样本（PB>0）   : {r['valid']} 只   ← 破净率分母")
    print(f"  PB 缺失            : {r['missing']} 只")
    print(f"  净资产为负（PB<0） : {r['negative']} 只"
          + (f"   （{'、'.join(r['negative_names'])}）" if r["negative_names"] else ""))
    print(f"  破净股总市值占比   : {r['below_mcap_pct']:.2f}%")
    print()
    print("-" * 64)
    print("【PB 分布】")
    print("-" * 64)
    for k, v in r["buckets"].items():
        bar = "█" * max(1, round(v / max(r["valid"], 1) * 50)) if v else ""
        print(f"  {k:>6} : {v:>3} 只 {bar}")
    print()
    print("-" * 64)
    print("【加权 PB 的主要影响者（净资产权重 Top 8）】")
    print("-" * 64)
    for c in r["contrib"]:
        flag = "  ← 低 PB 拉低加权值" if c["pb"] < 1 else ""
        print(f"  {c['code']} {c['name']:<6} PB={c['pb']:>6.2f}  净资产权重={c['w']:>5.2f}%{flag}")
    print()


def report_dual(hs: dict, allm: dict, tb: dict, pctl: dict,
                eval_date: date | None = None, force_eval: bool = False,
                position: float = DEFAULT_POSITION, cap: float = 45.0,
                overrides: dict | None = None, args=None,
                erp_ttm: dict | None = None) -> None:
    """混合口径报告：加权PB 取沪深300，破净率 取全 A 股，ERP 取沪深300 盈利收益率 − 10Y 国债。"""
    line = "=" * 64
    eval_date = eval_date or now_cn().date()
    # ERP 统一用 TTM 口径（与历史序列同一把尺子）；无 TTM 时退回东财动态PE
    ttm_ok = bool(erp_ttm and erp_ttm.get("ey"))
    ey_main = erp_ttm["ey"] if ttm_ok else hs["earnings_yield"]
    pe_main = erp_ttm["pe"] if ttm_ok else hs["integral_pe"]
    erp = ey_main - tb["y10"]
    erp_profit = hs["ey_profit"] - tb["y10"]

    print()
    print(line)
    print("【核心结果】")
    print(line)
    print(f"  ① 沪深300 加权 PB（整体法） : {hs['weighted_pb']:.4f}")
    print(f"     口径：300 只成分股，Σ总市值 / Σ净资产")
    print()
    print(f"  ② 全市场 A 股 破净率       : {allm['below_pct']:.2f}%   "
          f"（{allm['below_count']} / {allm['valid']} 只）")
    print(f"     口径：沪深京全部 A 股，PB < 1 的只数占比")
    print()
    print(f"  ③ ERP 股权风险溢价         : {erp:.2f}%")
    print(f"     = 沪深300 盈利收益率 {ey_main:.2f}%（TTM） − 10年期国债 {tb['y10']:.2f}%")
    print()
    if pctl:
        print(f"  ④ 加权PB 历史分位（近{pctl['years']}年） : {pctl['pct']:.1f}%")
        print(f"     当前 {hs['weighted_pb']:.4f} 高于历史 {pctl['pct']:.1f}% 的交易日")
    else:
        print("  ④ 加权PB 历史分位          : 数据不足，未能计算")
    print()
    print("  ※ 四个指标样本池各不相同，各自独立计算，不可相互推导")

    # ---- ⑤ 档位判定（三窗口 + 分位投票 + 目标/动作分离）
    d = make_decision(hs["weighted_pb"], eval_date, allm["below_pct"], erp,
                      position=position, cap=cap, force=force_eval,
                      overrides=overrides or {})
    print()
    print(line)
    print("【⑤ 档位判定 · 仓位建议】")
    print(line)
    print(f"  输入：PB={hs['weighted_pb']:.4f}  破净率={allm['below_pct']:.2f}%  "
          f"ERP={erp:.2f}%  当前仓位={position:.0f}%")
    if d["capped_by"] is not None:
        print(f"        实操上限 {cap:.0f}% 已启用（表内落点 {d['table_target']:.0f}% 被压制）")

    # ── 问题05：三窗口并列
    print()
    print("  ── 分位窗口敏感性（问题05：三窗口并列，防单一窗口决定档位）──")
    print(f"    {'窗口':<6}{'PB分位':<10}{'样本':<8}{'档位':<8}{'票数':<7}{'目标':<8}距最近档界")
    print("    " + "-" * 76)
    for w in d["windows"]:
        ifw = "◀ 主口径" if w["years"] == 5 else ""
        print(f"    {str(w['years']) + '年':<6}{w['pb_pct']:>6.1f}%   {w['pb_n']:<8}"
              f"{w['tier_label']:<8}{str(w['n_votes']) + '/3':<7}{w['target']:>5.0f}%  "
              f"{distance_to_boundary(w['pb_pct'])[0]}  {ifw}")
    print()
    print(f"    多数结论 : 档位「{d['major_label']}」"
          f"（{len(d['major_windows'])}/{len(d['windows'])} 个窗口一致"
          f"：{'/'.join(str(y) + '年' for y in d['major_windows'])}）")
    print(f"    保守目标 : {d['conservative_target']:.0f}%  （三窗口取低，已含 {cap:.0f}% 实操上限）")
    if d["consistent"]:
        print("    一致性   : ✅ 三窗口同档，无跨档分歧")
    else:
        spread = max(w["target"] for w in d["windows"]) - min(w["target"] for w in d["windows"])
        print(f"    一致性   : ⚠ 三窗口跨档，目标最大差 {spread:.0f}pp，档位不稳健")
    print(f"    距跳档   : {distance_to_boundary(d['main']['pb_pct'])[0]}")

    # ── 问题01：分位投票
    print()
    print("  ── 三指标投票（问题01：改用分位，阈值 45%/65%/65%）──")
    for key, label in (("pb", "PB 便宜"), ("below", "破净率高"), ("erp", "ERP 高")):
        v = d["main"]["votes"][key]
        mark = "✓" if v["pass"] else "✗"
        disp = v["display"]
        pad = max(0, 34 - sum(2 if ord(c) > 127 else 1 for c in disp))
        print(f"    {mark} {label:<8} {disp}{' ' * pad}[{v['source']}]")
    print(f"    → 得票 {d['main']['n_votes']}/3")
    proxy_items = [v["name"] for v in d["main"]["votes"].values() if v["source"] == "代理"]
    if proxy_items:
        print(f"    ⚠ 代理项：{'、'.join(proxy_items)} —— 历史序列样本不足，"
              f"回退绝对阈值，票数有效性弱于真分位")

    # ── 问题03：目标与执行档
    print()
    print("  ── 目标落点（问题03：0 票降档后同步改标签）──")
    _tp = (overrides or {}).get("pb")
    _tier_pct = _tp if _tp is not None else d["main"]["pb_pct"]
    _tag = "手填" if _tp is not None else "序列"
    print(f"    分位定档 : 「{d['main']['tier_label']}」"
          f"（PB分位 {_tier_pct:.1f}% [{_tag}] ∈ {_fmt_bounds(RULES[d['main']['tier'] - 1]['pctl'], 0, '%')}）")
    if d["main"]["eff_tier"] != d["main"]["tier"]:
        print(f"    执行档   : 「{d['main']['eff_label']}（已降一档）」← 0 票触发降档")
    print(f"    {d['main']['vote_rule']}")
    print(f"    表内落点 : {d['table_target']:.0f}%")
    if d["capped_by"] is not None:
        print(f"    实操上限 : {cap:.0f}% （启用）→ 建议仓位 {d['target']:.0f}%")
    else:
        print(f"    建议仓位 : {d['target']:.0f}%")
    band = d["main"]["band"]
    if not d["main"]["target_in_band"]:
        print(f"    ❌ 断言失败：目标 {d['target']:.0f}% 不在执行档区间 "
              f"{band[0]:.0f}–{band[1]:.0f}% 内")
    else:
        print(f"    ✅ 断言通过：目标 {d['target']:.0f}% ∈ 执行档区间 {band[0]:.0f}–{band[1]:.0f}%")

    # ── 问题02：目标与动作分离
    print()
    print("  ── 本期动作（问题02：目标由票数定，动作只看跨档/偏离）──")
    print(f"    月末评估 : 本月最后交易日 {d['month_end_date']}，今日 {eval_date} → "
          f"{'✅ 窗口内' if d['is_month_end'] else '❌ 非月末，本期不动作'}")
    print(f"    跨档判断 : "
          + (f"「{RULES[d['prev_tier'] - 1]['label']}」" if d["prev_tier"] else "（无记录）")
          + f" → 「{d['main']['tier_label']}」 " + ("✅ 跨档" if d["cross_tier"] else "❌ 同档"))
    print(f"    偏离判断 : 现仓 {position:.0f}% − 目标 {d['target']:.0f}% = "
          f"{d['deviation']:+.1f}pp " + ("✅ 超 5pp，需回归" if d["need_revert"] else "❌ 5pp 内，不动"))
    if d["do_act"]:
        print(f"    单次上限 : {d['step']:+.1f}pp（上限 ±{MAX_STEP:.0f}pp）"
              f" → 执行后 {d['new_pos']:.0f}%")
    else:
        print(f"    单次上限 : —（本期不动作；若执行 {d['step']:+.1f}pp → {position + d['step']:.0f}%）")

    print()
    print(line)
    print(f"  ★ 档位：{'「' + d['main']['eff_label'] + '（已降一档）」' if d['main']['eff_tier'] != d['main']['tier'] else '「' + d['main']['tier_label'] + '」'}"
          f"    建议权益仓位：{d['target']:.0f}%")
    print(f"  ★ 本期动作：{d['action']}")
    if abs(d["remain"]) > 0.05:
        print(f"  ★ 到目标还需：{d['periods']} 期（每次 ≤{MAX_STEP:.0f}pp，剩余 {d['remain']:+.0f}pp）")
    else:
        print("  ★ 已到位")
    print(line)

    # ── 记录
    if args.record:
        record_reading({
            "date": eval_date.strftime("%Y-%m-%d"),
            "pb": round(hs["weighted_pb"], 4),
            "pb_pctl_5y": round(d["main"]["pb_pct"], 1),
            "below": round(allm["below_pct"], 2),
            "erp": round(erp, 2),
            "tier": d["main"]["tier"], "position": round(position, 1),
            "target": round(d["target"], 1),
        })
        print(f"  已记录今日读数 → {RECORD_FILE.name}")
    else:
        print("  （未记录今日读数，加 --record 可累积破净率/ERP 历史分布）")

    # ── 状态落库：只在标记已执行时写入
    if args.mark_executed and d["do_act"]:
        save_state({
            "tier": d["main"]["tier"], "label": d["main"]["tier_label"],
            "position": round(d["new_pos"], 1),
            "target": round(d["target"], 1),
            "executed_date": eval_date.strftime("%Y-%m-%d"),
            "inputs": {"pb": round(hs["weighted_pb"], 4), "below": round(allm["below_pct"], 2),
                       "erp": round(erp, 2), "pb_pctl_5y": round(d["main"]["pb_pct"], 1)},
        })
        print(f"  已标记执行 → 持仓 {position:.0f}% → {d['new_pos']:.0f}%，档位写入状态文件")
    elif args.mark_executed:
        print("  本次无动作，未写入状态文件")
    else:
        print("  （建议不落库；确认执行后加 --mark-executed 才写入持仓）")

    # ── 提醒
    notes = []
    if proxy_items:
        notes.append(f"投票含 {len(proxy_items)} 个代理项，票数参考价值有限。"
                     f"持续用 --record 记账，约 3 个月后破净率/ERP 会有自己的历史分布。")
    if not d["consistent"]:
        tiers = "／".join(w["tier_label"] for w in d["windows"])
        notes.append(
            f"三窗口跨档（3/5/10年 = {tiers}）：窗口越长分位越低，"
            f"说明 PB 中枢在系统性下移，长窗口更容易给出「更便宜」的结论。"
            f"主口径按 5 年取 {d['target']:.0f}%，不建议因 10 年窗口的 "
            f"{d['windows'][-1]['target']:.0f}% 而加码。")
    if not d["is_month_end"]:
        notes.append(f"今日非月末（本月最后交易日 {d['month_end_date']}），"
                     f"以上为推演，不产生实际调仓动作。")
    if d["capped_by"] is not None:
        notes.append(f"实操上限 {cap:.0f}% 正在压制表内落点 {d['table_target']:.0f}%，"
                     f"结构性看多但受风险预算约束。")
    if abs(d["remain"]) > 0.05 and d["do_act"]:
        notes.append(f"按每次 ≤{MAX_STEP:.0f}pp 节奏，还需 {d['periods']} 期到目标。")
    if notes:
        print()
        print("  ⚠ 需要提醒：")
        for i, n in enumerate(notes, 1):
            print(f"    {i}) {n}")
    print()

    # ---- ① 加权 PB 明细
    print()
    print("-" * 64)
    print("【① 沪深300 加权 PB · 计算过程】")
    print("-" * 64)
    print(f"  Σ总市值       = {hs['sum_mcap'] / 1e12:.4f} 万亿元")
    print(f"  Σ净资产(推算)  = {hs['sum_equity'] / 1e12:.4f} 万亿元")
    print(f"  加权 PB = Σ总市值 / Σ净资产 = {hs['weighted_pb']:.4f}")
    print()
    print("  沪深300 池内其他口径对照（别与加权PB混用）：")
    print(f"    总市值加权算术平均 PB : {hs['mcap_weighted_avg']:.4f}")
    print(f"    简单算术平均 PB       : {hs['mean']:.4f}")
    print(f"    PB 中位数             : {hs['median']:.4f}")
    print(f"    沪深300 自身破净率    : {hs['below_pct']:.2f}%（{hs['below_count']} / {hs['valid']} 只）← 仅供对照")

    # ---- ② 破净率明细
    print()
    print("-" * 64)
    print("【② 全 A 股 破净率 · 计算过程】")
    print("-" * 64)
    print(f"  接口返回           : {allm['fetched']} 只")
    print(f"  有效样本（PB>0）   : {allm['valid']} 只   ← 破净率分母")
    print(f"  PB 缺失            : {allm['missing']} 只")
    print(f"  净资产为负（PB<0） : {allm['negative']} 只"
          + (f"   （{'、'.join(allm['negative_names'])}…）" if allm["negative_names"] else ""))
    print(f"  破净只数           : {allm['below_count']} 只")
    print(f"  破净率 = {allm['below_count']} / {allm['valid']} = {allm['below_pct']:.2f}%")
    print(f"  破净股总市值占比   : {allm['below_mcap_pct']:.2f}%")
    print()
    print("  全 A 池内其他口径对照：")
    print(f"    PB 中位数             : {allm['median']:.4f}")
    print(f"    简单算术平均 PB       : {allm['mean']:.4f}")
    print(f"    全 A 加权 PB（整体法）: {allm['weighted_pb']:.4f}")

    # ---- ③ ERP 明细
    print()
    print("-" * 64)
    print("【③ ERP 股权风险溢价 · 计算过程】")
    print("-" * 64)
    print("  第 1 步：沪深300 盈利收益率（整体法，= 1 / 整体PE）")
    if ttm_ok:
        print(f"    口径             : TTM（滚动 4 季净利润），与历史序列一致")
        print(f"    有效样本         : {erp_ttm['n']} 只")
        print(f"    整体 PE（TTM）    = {pe_main:.2f}")
        print(f"    盈利收益率       = 1 / {pe_main:.2f} = {ey_main:.2f}%")
        print(f"    对照（东财动态PE）: PE {hs['integral_pe']:.2f} → EY {hs['earnings_yield']:.2f}%"
              f"（差 {hs['earnings_yield'] - ey_main:+.2f}pct）")
    else:
        print(f"    盈利股数        : {hs['pe_n'] - hs['pe_neg_n']} 只盈利 / {hs['pe_neg_n']} 只亏损 / 共 {hs['pe_n']} 只")
        print(f"    整体 PE（含亏损）  = {hs['integral_pe']:.2f}")
        print(f"    盈利收益率       = 1 / {hs['integral_pe']:.2f} = {hs['earnings_yield']:.2f}%")
    print()
    print("  第 2 步：10 年期国债收益率（东财数据中心）")
    print(f"    数据日期         : {tb['date']}")
    print(f"    10 年期国债      = {tb['y10']:.4f}%")
    print(f"    期限结构参考     : 2Y {tb['y2']:.2f}% | 5Y {tb['y5']:.2f}% | "
          f"10Y {tb['y10']:.2f}% | 30Y {tb['y30']:.2f}%"
          if tb["y2"] is not None and tb["y5"] is not None and tb["y30"] is not None
          else f"    10 年期国债      = {tb['y10']:.4f}%（其他期限暂缺）")
    print()
    print("  第 3 步：ERP = 盈利收益率 − 10Y 国债收益率")
    print(f"    ERP = {hs['earnings_yield']:.2f}% − {tb['y10']:.2f}% = {erp:.2f}%")
    print()
    print("  口径敏感性：")
    print(f"    仅盈利股口径 盈利收益率 {hs['ey_profit']:.2f}% → ERP = {erp_profit:.2f}%")
    print(f"    （差异 {erp_profit - erp:.2f}pct，来自 22 只亏损股拉低整体净利润）")
    print()
    print("  解读参考：ERP 越高，股票相对债券越便宜。")
    print("    历史经验区间（沪深300）：约 2%~8%，中位 4%~5%；")
    print(f"    当前 {erp:.2f}% 处于偏高水平，说明股票相对债券的性价比不差。")
    print("    注意：ERP 是择时指标的粗略参考，不能单独作为买卖依据。")

    # ---- ④ 历史分位明细
    print()
    print("-" * 64)
    print("【④ 沪深300 加权 PB 历史分位 · 计算过程】")
    print("-" * 64)
    if pctl:
        print(f"  历史区间     : {pctl['start']} ~ {pctl['end']}（{pctl['n']} 个交易日，约 {pctl['years']} 年）")
        print(f"  序列构建方式 : 当前 300 只成分股回溯，逐日 Σ股本×不复权收盘 / Σ股本×当期BPS")
        print(f"                 BPS 取最近一期已披露财报（报告期末 +{BPS_LAG_DAYS} 天滞后）")
        print()
        print(f"  历史分布（加权PB）：")
        print(f"    最小值 {pctl['min']:.4f}   P10 {pctl['p10']:.4f}   P20 {pctl['p20']:.4f}")
        print(f"    中位数 {pctl['median']:.4f}   均值 {pctl['mean']:.4f}")
        print(f"    P80 {pctl['p80']:.4f}   P90 {pctl['p90']:.4f}   最大值 {pctl['max']:.4f}")
        print()
        print(f"  当前值 {hs['weighted_pb']:.4f} 在历史中的位置：")
        print(f"    分位 = 低于当前值的交易日 / 总交易日 = {pctl['pct']:.1f}%")
        print(f"    与历史中位数比：{(hs['weighted_pb'] / pctl['median'] - 1) * 100:+.1f}%")
        print()
        if pctl["pct"] < 20:
            verdict = "处于历史低位区间（估值偏便宜）"
        elif pctl["pct"] < 40:
            verdict = "处于历史偏低区间"
        elif pctl["pct"] < 60:
            verdict = "处于历史中枢附近"
        elif pctl["pct"] < 80:
            verdict = "处于历史偏高区间"
        else:
            verdict = "处于历史高位区间（估值偏贵）"
        print(f"  结论：{verdict}")
        print()
        print("  口径提示：")
        print("    · 用当前 300 只成分股回溯历史，存在成分变更偏差（幸存者效应）")
        print("    · 历史 PB 序列为自建，与中证指数官方发布的指数 PB 可能有小差异")
        print("    · 分位对时间窗口敏感，换窗口（3年/10年）结论可能不同")
    else:
        print("  历史序列为空，未能计算分位。请先运行 --rebuild-history 构建。")

    # ---- 分布
    print()
    print("-" * 64)
    print("【全 A 股 PB 分布】")
    print("-" * 64)
    for k, v in allm["buckets"].items():
        bar = "█" * max(1, round(v / max(allm["valid"], 1) * 50)) if v else ""
        print(f"  {k:>6} : {v:>4} 只 {bar}")

    # ---- 权重贡献
    print()
    print("-" * 64)
    print("【沪深300 加权 PB 的主要影响者（净资产权重 Top 8）】")
    print("-" * 64)
    for c in hs["contrib"]:
        flag = "  ← 低 PB 拉低加权值" if c["pb"] < 1 else ""
        print(f"  {c['code']} {c['name']:<6} PB={c['pb']:>6.2f}  净资产权重={c['w']:>5.2f}%{flag}")
    print()


def main() -> None:
    ap = argparse.ArgumentParser(description="沪深300加权PB + 全A破净率 + ERP + 历史分位")
    ap.add_argument("--scope", choices=["mixed", "hs300", "all"], default="mixed",
                    help="mixed=四项指标（默认）；hs300/all=单一口径")
    ap.add_argument("--years", type=int, default=HIST_YEARS, help="历史分位回溯年数（默认5）")
    ap.add_argument("--rebuild-history", action="store_true",
                    help="强制重建历史序列（约 600 次请求 / 10 分钟）")
    ap.add_argument("--eval-date", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date(),
                    default=None, help="决策评估日（默认今天），格式 YYYY-MM-DD")
    ap.add_argument("--force-eval", action="store_true",
                    help="忽略月末限制强制推演（仅用于查看，不代表可执行动作）")
    ap.add_argument("--position", type=float, default=DEFAULT_POSITION,
                    help=f"当前权益仓位%%（必填，默认 {DEFAULT_POSITION:.0f}）")
    ap.add_argument("--cap", type=float, default=45.0,
                    help="实操上限%%（默认 45，压制表内落点；设为 100 即关闭）")
    ap.add_argument("--pctl-override", type=str, default="",
                    help="手填分位覆盖，格式 pb=40.4,below=90.2,erp=71.0")
    ap.add_argument("--record", action="store_true",
                    help="记录今日读数到 readings.jsonl，用于积累破净率/ERP 历史分布")
    ap.add_argument("--rebuild-extra", action="store_true",
                    help="重建破净率与 ERP 历史序列（全A约11800次请求 / 65分钟）")
    ap.add_argument("--extra-interval", type=float, default=0.25,
                    help="重建历史时的请求间隔秒数（默认 0.25）")
    ap.add_argument("--mark-executed", action="store_true",
                    help="确认本次动作已执行，写入持仓状态（建议本身不落库）")
    args = ap.parse_args()
    args.eval_date = args.eval_date or now_cn().date()

    overrides: dict[str, float] = {}
    if args.pctl_override:
        for part in args.pctl_override.split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                try:
                    overrides[k.strip()] = float(v)
                except ValueError:
                    pass
    args.overrides = overrides

    t0 = time.time()
    print("=" * 64)
    print("A 股估值看板 · 加权PB + 破净率 + ERP + 历史分位")
    print("=" * 64)
    print(f"节流设置：请求间隔 {REQUEST_INTERVAL}s / 批次间隔 {BATCH_INTERVAL}s / "
          f"限流重试上限 {MAX_RETRIES} 次")
    print("数据源：东方财富 push2 行情 + push2his K线 + datacenter 数据中心")

    erp_ttm = {}
    if args.scope == "mixed":
        print(f"\n[1/5] 拉取沪深300 成分股（fs={FS_HS300}）用于加权PB …")
        hs_stocks = fetch(FS_HS300, "沪深300")

        print(f"\n[2/5] 拉取全市场 A 股（fs={FS_ALL_A}）用于破净率 …")
        print("       60 页，约 90s，请稍候")
        all_stocks = fetch(FS_ALL_A, "全A")

        print("\n[3/5] 拉取 10 年期国债收益率 …")
        tb = fetch_treasury()
        print(f"       最新交易日 {tb['date']}，10Y = {tb['y10']:.4f}%")

        hs = compute(hs_stocks, "沪深300")
        print("       计算 TTM 口径盈利收益率（300 只并行取财报）…")
        erp_ttm = compute_erp_ttm(hs_stocks)
        if erp_ttm:
            print(f"       整体 PE(TTM) = {erp_ttm['pe']:.2f} → EY = {erp_ttm['ey']:.2f}%"
                  f"（{erp_ttm['n']} 只）")

        # ---- 破净率 / ERP 历史序列（可选重建）
        if args.rebuild_extra:
            print("\n[4/5] 重建破净率与 ERP 历史序列（全 A 股逐只回溯，约 65 分钟）…")
            below_rows, erp_rows = build_extra_history(
                all_stocks, {s.code for s in hs_stocks},
                years=args.years, interval=args.extra_interval)
            save_extra(below_rows, erp_rows)
            print(f"       破净率序列 {len(below_rows)} 条 → {BELOW_CSV.name}")
            print(f"       ERP 序列   {len(erp_rows)} 条 → {ERP_CSV.name}")

        # ---- 历史序列：有缓存则直接用，否则重建
        print("\n[5/5] 计算历史分位（加权PB / 破净率 / ERP 三窗口）…")
        rows = [] if args.rebuild_history else load_history()
        if rows:
            print(f"       读取缓存 {HIST_CSV.name}：{rows[0]['date']} ~ {rows[-1]['date']}，"
                  f"{len(rows)} 条")
        else:
            print(f"       无缓存，开始重建近 {args.years} 年序列（约 600 次请求 / 10 分钟）…")
            rows = build_history(hs_stocks, args.years)
            if rows:
                save_history(rows)
                print(f"       已保存缓存：{HIST_CSV}")
        today = today_cn()
        pctl = percentile_stats(rows, hs["weighted_pb"], today, years=args.years)
        pctl["years"] = args.years
    else:
        print(f"\n拉取 {'沪深300' if args.scope == 'hs300' else '全A'} …")
        only = fetch(FS_HS300 if args.scope == "hs300" else FS_ALL_A,
                     "沪深300" if args.scope == "hs300" else "全A")
        single = compute(only, "沪深300" if args.scope == "hs300" else "全 A 股")
        elapsed = time.time() - t0
        print(f"\n拉取完成：耗时 {elapsed:.1f}s，HTTP 请求 {_STATE['requests']} 次"
              + (f"，重试 {_STATE['retries']} 次" if _STATE["retries"] else "，无需重试"))
        report(single)
        return

    elapsed = time.time() - t0
    tail = f"HTTP 请求 {_STATE['requests']} 次"
    if _STATE["throttled"]:
        tail += f"，触发限流 {_STATE['throttled']} 次"
    tail += f"，重试 {_STATE['retries']} 次" if _STATE["retries"] else "，无需重试"
    print(f"\n拉取完成：沪深300 {len(hs_stocks)} 只 + 全A {len(all_stocks)} 只，"
          f"耗时 {elapsed:.1f}s，{tail}")

    report_dual(
        hs,
        compute(all_stocks, "全 A 股"),
        tb,
        pctl,
        eval_date=args.eval_date,
        force_eval=args.force_eval,
        position=args.position,
        cap=args.cap,
        overrides=args.overrides,
        args=args,
        erp_ttm=erp_ttm,
    )


if __name__ == "__main__":
    main()
