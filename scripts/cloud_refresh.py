"""云端每日刷新的唯一入口（GitHub Actions 专用）。

分工（2026-12-30 起）
--------------------
云端（GitHub runner）：补历史空洞 → 抓当天 → 重建页面 → 产出 data.json/version.json
    线上页面的**唯一构建者**。
本机（Windows 计划任务 18:00）：只抓数、只提交数据（--data-only），不再重建页面
    降级为「云端被接口封住时的替补」。

为什么云端必须自己补洞
----------------------
补洞逻辑原先只在本机 refresh_job.py 里跑，云端 workflow 执行的是
`build_dashboard.py --auto`——**只抓「当天」，不补历史空洞**。
一旦某天云端也抓失败（接口被封、runner 被限流、runner 恰好在维护窗口），
那天数据就永久缺失：分位样本一天天变少，而且没有任何人会补回来。
这正是 12-04 / 12-08 / 12-18 / 12-21 / 12-22 / 12-23 六次停滞的共同机制。

现在云端自己具备补洞能力，「本机关机 → 当天缺数 → 无人补」这条链被切断。

用法
----
    python scripts/cloud_refresh.py                # 补洞 + 抓当天 + 重建页面
    python scripts/cloud_refresh.py --no-backfill  # 只抓当天（排障用）

退出码
------
    0  成功，数据已至最近完整交易日
    2  彻底失败（抓数或建页抛异常），workflow 应当报错退出
    4  页面已建，但数据仍落后于最近完整交易日（warning，workflow 继续提交）
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as B          # noqa: E402


def log(msg: str) -> None:
    print(msg, flush=True)


def backfill_missing() -> int:
    """补历史空洞，返回成功补入的天数（失败不抛异常，不阻断当日抓取）。

    「当天」不算空洞：收盘后由实时快照直接写入（口径与平时一致）。
    只有**过去遗漏的交易日**才需要回溯补数；万一当天实时抓取失败没写成，
    明天它会变成历史空洞被自动补回。
    """
    import pb_snapshot as P
    try:
        gaps = B.detect_gaps(P)
    except Exception as exc:                       # noqa: BLE001
        log(f"  [补数] 空洞检测失败（{type(exc).__name__}: {str(exc)[:120]}），跳过")
        return 0

    if not gaps:
        log("  [补数] 三条序列完整，无需补数")
        return 0

    today = B.today_cn()
    hist_gaps = [d for d in gaps if d < today]
    if not hist_gaps:
        log(f"  [补数] 仅缺当日 {gaps[0]}，由实时快照写入（无需历史回溯）")
        return 0

    log(f"  [补数] 发现 {len(hist_gaps)} 个历史空洞：{hist_gaps[:5]}")
    try:
        n = B.backfill_gaps(P, hist_gaps)
    except Exception as exc:                       # noqa: BLE001
        log(f"  [补数] 补数失败（{type(exc).__name__}: {str(exc)[:150]}），"
            f"不影响当日抓取")
        return 0
    log(f"  [补数] 完成 {n}/{len(hist_gaps)} 天")
    return n


def main() -> int:
    import pb_snapshot as P

    log(f"=== 云端刷新开始（北京时间 {B.now_cn().strftime('%Y-%m-%d %H:%M')}）===")

    # 1) 补历史空洞（云端自建的能力，与本机同口径）
    backfill_missing()

    # 2) 抓当天数据。auto=True 时，只有序列落后于最近完整交易日才会真去抓；
    #    已是最新则直接出图，避免每次都白跑一遍接口。
    try:
        payload = B.build_payload(live=True, auto=True)
    except Exception as exc:                       # noqa: BLE001
        log(f"[严重] 抓数失败：{type(exc).__name__}: {str(exc)[:200]}")
        return 2

    # 3) 重建页面（write_dashboard 顺带产出 data.json 与 version.json）
    try:
        out = B.write_dashboard(payload)
    except Exception as exc:                       # noqa: BLE001
        log(f"[严重] 页面重建失败：{type(exc).__name__}: {str(exc)[:200]}")
        return 2

    latest = payload.get("latest") or {}
    log(f"  页面已重建：{out.name}（{payload['meta']['range']}）")
    log(f"  当日读数：{latest.get('date')}  PB={latest.get('pb')}  "
        f"破净率={latest.get('below')}%  ERP={latest.get('erp')}%")

    # 4) 新鲜度自检：数据没追上最近完整交易日 → 退出码 4（workflow 标警告但仍提交）
    target = None
    try:
        target = B.last_complete_trading_day(B.fetch_calendar(P))
    except Exception as exc:                       # noqa: BLE001
        log(f"  [警告] 交易日历获取失败（{type(exc).__name__}），跳过新鲜度比对")
    cached = B._last_cached_date()
    if target and cached and cached < target:
        log(f"[警告] 数据停留在 {cached}，落后目标交易日 {target}")
        return 4
    log(f"[OK] 数据已至 {cached or '?'}（目标 {target or '未知'}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
