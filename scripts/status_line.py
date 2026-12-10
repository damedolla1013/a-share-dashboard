#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一行状态摘要，供「启动.bat」在刷新结束后直接显示。

为什么单独做一个
----------------
双击启动的人关心三件事：**数据更新到哪天**、**关键读数是多少**、
**这次到底有没有成功**。日志太啰嗦，所以从已生成的页面里把内嵌
payload（`const D = {...};`）解析出来，压成两三行。

只读，不抓数、不写文件；任何解析失败都返回 0，绝不阻断启动流程。

用法
----
    python scripts\\status_line.py
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "择时-评估体系(权益).html"

PAYLOAD_RE = re.compile(r"const D = (\{.*?\});\s*\n", re.S)


def weekdays_between(start: date, end: date) -> int:
    """(start, end] 之间有几个工作日，用来判断数据是否明显滞后。"""
    n = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            n += 1
        cur += timedelta(days=1)
    return n


def main() -> int:
    # Windows 控制台在 chcp 65001 下仍可能用 GBK 写入，这里兜一层，避免
    # 中文摘要把整个启动流程拖崩。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # type: ignore[attr-defined]
    except Exception:                                                # noqa: BLE001
        pass

    if not HTML.is_file():
        print(f"    [!] 页面文件不存在：{HTML.name}")
        return 0

    text = HTML.read_text(encoding="utf-8", errors="replace")
    m = PAYLOAD_RE.search(text)
    if not m:
        print("    [!] 页面里找不到数据块，可能未生成完整")
        return 0

    try:
        d = json.loads(m.group(1))
    except ValueError:
        print("    [!] 页面数据块解析失败")
        return 0

    as_of = d.get("asOf") or "-"
    generated = d.get("generated") or "-"
    latest = d.get("latest") or {}
    today = d.get("today") or {}
    sse = d.get("sse") or {}

    print(f"    数据日期 {as_of} · 页面生成 {generated}")

    pb = latest.get("pb")
    below = latest.get("below")
    erp = latest.get("erp")
    parts = []
    if pb is not None:
        parts.append(f"PB {float(pb):.4f}")
    if below is not None:
        parts.append(f"破净率 {float(below):.2f}%")
    if erp is not None:
        parts.append(f"ERP {float(erp):.2f}%")
    if sse.get("last") is not None:
        chg = float(sse.get("chg") or 0.0) * 100
        sign = "+" if chg >= 0 else ""
        parts.append(f"上证 {float(sse['last']):.2f} ({sign}{chg:.2f}%)")
    if parts:
        print("    " + " | ".join(parts))

    label = today.get("label")
    if label:
        line = (f"    档位 {label} · {today.get('votes')} 票"
                f" · 目标 {today.get('target')}%")
        if today.get("position_actual") is not None:
            line += f" | 实际 {today.get('position_actual')}%"
        if today.get("deviation") is not None:
            line += f" · 偏离 {today.get('deviation'):+.1f}%"
        act = today.get("action") or ""
        if act:
            line += f" · 动作 {act}"
        print(line)

    # 滞后提示：只按工作日算，周末不算落后；留 1 天余量给节假日。
    try:
        lag = weekdays_between(date.fromisoformat(as_of), date.today())
    except ValueError:
        lag = 0
    if lag >= 2:
        print(f"    [!] 数据落后 {lag} 个工作日，抓取可能失败（看上面日志尾）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
