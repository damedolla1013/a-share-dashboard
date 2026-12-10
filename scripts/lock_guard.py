#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日作业的锁守卫（替代批处理里的 mkdir 锁 + 陈旧判定）。

为什么单独用 Python
------------------
批处理里不能在 if 块内放「for /f 调用 PowerShell 且命令含括号」——
cmd 在解析阶段就会把内层括号当成块结束，整个脚本以 255 退出且一行日志都不写
（2026-12-09/10 就是这么连续两天没更新的）。所以把「锁是否陈旧」的判断
搬到 Python，bat 只保留一句无括号的调用。

退出码
------
0 = 已获得锁，可以继续跑
1 = 另一个实例正在运行，本次应跳过

陈旧阈值 3 小时：任务被强制关闭/断电时不会清理锁目录，超过阈值自动接管，
否则之后每天都会被一个幽灵锁挡住（2026-12-05~08 的故障）。
"""
from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "logs" / ".running"
STALE_SECONDS = 3 * 3600


def main() -> int:
    if LOCK.exists():
        try:
            age = time.time() - LOCK.stat().st_mtime
        except OSError:
            age = 0.0
        if age > STALE_SECONDS:
            shutil.rmtree(LOCK, ignore_errors=True)
            print(f"[lock] stale lock removed (age {age / 3600:.1f}h)")
        else:
            print(f"[lock] another run is active (age {age / 3600:.1f}h), skip this round")
            return 1
    LOCK.mkdir(parents=True, exist_ok=True)
    print(f"[lock] acquired: {LOCK}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
