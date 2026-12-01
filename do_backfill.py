# -*- coding: utf-8 -*-
"""独立补数：只补空洞 + 重建页面，不碰常规增量抓取（避开乐咕日期边界问题）。

用法：
  python do_backfill.py          # 检测空洞并补数，然后重建页面
  python do_backfill.py --dry    # 只检测空洞，不补数不重建
"""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import pb_snapshot as P
import build_dashboard as B

DRY = "--dry" in sys.argv

print("=" * 60, flush=True)
print("独立补数（补空洞 + 重建页面）", flush=True)
print("=" * 60, flush=True)

gaps = B.detect_gaps(P)
print(f"空洞检测：{gaps or '无'}", flush=True)
if not gaps:
    print("无空洞，仅重建页面确认。", flush=True)

if gaps and not DRY:
    n = B.backfill_gaps(P, gaps)
    print(f"补数完成：{n}/{len(gaps)} 天", flush=True)
    # 复核：补完再检测一次
    remain = B.detect_gaps(P)
    print(f"补后复核：{'已补齐' if not remain else '仍有空洞 ' + str(remain)}", flush=True)

if not DRY:
    print("重建页面 …", flush=True)
    import json
    payload = B.build_payload(live=False, auto=False)
    html = B.TEMPLATE.replace("__DATA__", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    out = ROOT / "择时-评估体系(权益).html"
    out.write_text(html, encoding="utf-8")
    print(f"页面已重建：{out.name} ({out.stat().st_size/1024:.0f}KB)", flush=True)
    print(f"  数据区间 {payload['meta']['range']} | 当日读数 PB={payload['latest']['pb']} "
          f"破净率={payload['latest']['below']}% ERP={payload['latest']['erp']}%", flush=True)

    # 打印三条序列末行确认
    for f in ["hs300_pb_history.csv", "all_a_below_history.csv", "hs300_erp_history.csv"]:
        lines = (ROOT / "data" / f).read_text(encoding="utf-8-sig").strip().splitlines()
        print(f"  {f}: {lines[-1]}", flush=True)
