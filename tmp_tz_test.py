"""模拟 GitHub Actions runner：系统时区 = UTC，UTC 10:30 = 北京 18:30。
验证修复后当天数据能被正确纳入统计（修复前会永远判定为「未收盘」而跳过）。"""
import os, sys
os.environ['TZ'] = 'UTC'            # 模拟 runner 的系统时区
sys.path.insert(0, 'scripts')
import build_dashboard as B
from datetime import datetime, timezone

REAL = datetime
FAKE_UTC = REAL(2026, 11, 30, 10, 30, 0)   # = 北京 18:30

class FakeDT(REAL):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return FAKE_UTC.replace(tzinfo=None)   # 系统本地时间 = UTC
        return FAKE_UTC.replace(tzinfo=timezone.utc).astimezone(tz)

B.datetime = FakeDT

cal = ['2026-11-26', '2026-11-27', '2026-11-30']

print("=== 环境 ===")
print(f"  系统本地时区 TZ = {os.environ['TZ']}（模拟 runner）")
print(f"  系统本地时间   = {FakeDT.now().strftime('%Y-%m-%d %H:%M')}  ← UTC")
print(f"  北京时间 now_cn() = {B.now_cn().strftime('%Y-%m-%d %H:%M')}  ← 修复后")
print(f"  今日 today_cn()   = {B.today_cn()}")
print()

print("=== 旧逻辑（用系统本地时间）会怎么判 ===")
old_verdict = "已收盘 ✓" if FakeDT.now().time() >= B.MARKET_CLOSE else "未收盘 ✗ → 当天被剔除"
print(f"  datetime.now().time() = {FakeDT.now().strftime('%H:%M')}  vs MARKET_CLOSE = {B.MARKET_CLOSE}")
print(f"  旧逻辑判定：{old_verdict}")
print()

print("=== 新逻辑实际行为 ===")
d = B.last_complete_trading_day(cal)
print(f"  last_complete_trading_day() = {d}")
print(f"  wait_until_close_ready()     = {B.wait_until_close_ready(cal)}  （False=不需要等，已过 18:00）")
print()

ok = (d == '2026-11-30') and (B.now_cn().strftime('%H:%M') == '18:30')
print(f"{'✅ 通过：CI 环境下当天数据会被正确纳入' if ok else '❌ 失败'}")
sys.exit(0 if ok else 1)
