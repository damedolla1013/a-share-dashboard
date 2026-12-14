#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日作业的锁守卫（替代批处理里的 mkdir 锁 + 陈旧判定）。

为什么单独用 Python
------------------
批处理里不能在 if 块内放「for /f 调用 PowerShell 且命令含括号」——
cmd 在解析阶段就会把内层括号当成块结束，整个脚本以 255 退出且一行日志都不写
（2026-12-09/10 就是这么连续两天没更新的）。所以把「锁是否陈旧」的判断
搬到 Python，bat 只保留一句无括号的调用。

两级接管（2026-12-14 修）
------------------------
1. **持有者已死**：锁目录里的 owner.txt 记着 PID，起来先看这个 PID 还在不在。
   不在就立刻接管——不用等。典型场景：手动跑 `启动.bat` 时按 Ctrl+C、
   或直接关掉那个黑窗口，`rmdir` 那行永远执行不到，锁就留在原地。
2. **超时兜底**：PID 查不出来（旧锁、文件被删、PID 被复用查不准）或
   PID 还活着但已超过 3 小时，按陈旧处理直接接管，防止幽灵锁挡掉后面几天。

记的是哪个 PID
--------------
**父进程**（跑 refresh_only.bat 的 cmd.exe），不是本脚本自己。
本脚本拿到锁后一秒就退出，若记自己的 PID，下一轮会立刻被判成「已死」而抢锁，
锁就形同虚设。父 cmd 窗口会一直活到整轮跑完；用户 Ctrl+C 或直接关窗口时它随之
死掉，正好就是我们要的「立刻可接管」信号。父 PID 拿不到时才退回记自己。

退出码
------
0 = 已获得锁，可以继续跑
1 = 另一个实例确实在跑，本次应跳过
"""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "logs" / ".running"
OWNER = LOCK / "owner.txt"
STALE_SECONDS = 3 * 3600

# OpenProcess 权限：只要拿到句柄就能证明进程存在，不需要读写它的内存
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259


def _pid_alive(pid: int) -> bool | None:
    """PID 是否还活着。返回 None 表示这项检查不可用（交给超时兜底）。"""
    if pid <= 0:
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)          # POSIX：signal 0 只探测，不发送
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return None
    try:
        k32 = ctypes.windll.kernel32
        # 注意：Windows 上 os.kill(pid, 0) 会真的 TerminateProcess，
        # 所以只能用 OpenProcess 探测，绝不能走 os.kill。
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    except Exception:                # noqa: BLE001 - 探测失败不算「已死」
        return None


def _owner_pid() -> int | None:
    try:
        txt = OWNER.read_text(encoding="utf-8").strip().splitlines()[0]
        return int(txt)
    except (OSError, ValueError, IndexError):
        return None


def _live_owner_pid() -> int:
    """要写进锁里的 PID：优先父进程（活整轮），退而求其次用自己。"""
    try:
        ppid = os.getppid()
    except (AttributeError, OSError):
        ppid = 0
    return ppid if ppid and ppid > 0 else os.getpid()


def _take_lock() -> str:
    LOCK.mkdir(parents=True, exist_ok=True)
    pid = _live_owner_pid()
    try:
        OWNER.write_text(f"{pid}\n{time.strftime('%Y-%m-%d %H:%M:%S')}\n",
                         encoding="utf-8")
    except OSError:
        pass
    return f"{LOCK} (owner pid {pid})"


def main() -> int:
    if LOCK.exists():
        try:
            age = time.time() - LOCK.stat().st_mtime
        except OSError:
            age = 0.0

        pid = _owner_pid()
        alive = _pid_alive(pid) if pid else None

        if alive is False:
            print(f"[lock] stale lock removed (owner pid {pid} is gone, age {age / 3600:.1f}h)")
        elif age > STALE_SECONDS:
            print(f"[lock] stale lock removed (age {age / 3600:.1f}h > 3h)")
        else:
            who = f"pid {pid}" if pid else "unknown pid"
            print(f"[lock] another run is active ({who}, age {age / 3600:.1f}h), skip this round")
            return 1
        shutil.rmtree(LOCK, ignore_errors=True)
        if LOCK.exists():            # 极端情况：删不掉（被占用），别硬来
            print("[lock] cannot remove stale lock, giving up this round")
            return 1

    print(f"[lock] acquired: {_take_lock()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
