#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""项目专属 Python 环境：搭建 / 自愈脚本。

为什么需要它
------------
这台电脑上唯一的 Python 属于 WorkBuddy 安装目录
（D:\\workbuddy\\versions\\<版本>\\resources\\vendor\\python）。WorkBuddy 每次升级
都会换一个版本目录，新目录里的 Python 是「光板」的——requests / akshare 等
工具包全部消失（12-08、12-22 两次事故都是这个原因）。

解决办法：在**项目目录内部**复制一份独立的 Python（`.pyenv`），工具包装在
它自己的 site-packages 里。WorkBuddy 怎么升级都碰不到这里。

本脚本做四件事（可反复运行，健康时 1 秒内退出）：
  1. 找一个可用的「母体」Python（当前解释器 / PATH / WorkBuddy 各版本目录）；
  2. 把解释器本体（不含第三方包）复制到 .pyenv.tmp；
  3. 用 pip 按 requirements.txt 安装工具包；
  4. 验证四个关键包能 import；验证不过就把母体的 site-packages 整体复制
     过来兜底（体积大一点，但保证和「已验证可用」的环境完全一致）。
最后原子改名 .pyenv.tmp → .pyenv。

用法
----
    python scripts/setup_env.py            # 搭建或自愈
    python scripts/setup_env.py --check    # 只体检，不改动；退出码 0=健康 1=需重建

只用标准库，任何一套 Python（哪怕没有 requests）都能跑起来。
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".pyenv"
TMP = ROOT / ".pyenv.tmp"
REQUIREMENTS = ROOT / "requirements.txt"
MUST_HAVE = ["requests", "akshare", "pandas", "tzdata"]

PIP_MIRRORS = [
    "https://pypi.tuna.tsinghua.edu.cn/simple",     # 国内快
    None,                                            # 官方源兜底
]


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=env)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def _imports_ok(python: str, mods: list[str]) -> bool:
    code = "import " + ", ".join(mods)
    rc, _ = _run([python, "-c", code], timeout=60)
    return rc == 0


def _env_ok(root: Path) -> bool:
    """root 下的环境是否健康：四个关键包可导入，**且确实是从 root 自己的目录**导入的。

    为什么必须校验目录：Windows 上一个「光杆 python.exe」（旁边的 Lib 丢了）
    会通过注册表退回到 WorkBuddy 那套库，import 照样成功——不校验目录就会把
    一个坏掉的环境误判成健康（12-22 实测踩到）。
    """
    exe = root / "python.exe"
    if not exe.is_file():
        return False
    code = ("import sys, os; print(os.path.realpath(sys.prefix)); "
            "import " + ", ".join(MUST_HAVE))
    rc, out = _run([str(exe), "-c", code], timeout=90)
    if rc != 0:
        return False
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return False
    try:
        prefix = os.path.normcase(os.path.realpath(lines[0]))
    except OSError:
        return False
    return os.path.normcase(str(root)) in prefix


def local_healthy() -> bool:
    return _env_ok(LOCAL)


# ---------------------------------------------------------------- 母体探测
def find_base_pythons() -> list[str]:
    """按优先级列出可能可用的 Python（去重，排除我们自己的 .pyenv）。"""
    seen: list[str] = []

    def add(p: str | None) -> None:
        if not p:
            return
        try:
            rp = os.path.realpath(p)
        except OSError:
            return
        if Path(rp).is_file() and rp not in seen:
            # 不能以自己为母体
            if os.path.normcase(str(LOCAL)) not in os.path.normcase(rp):
                seen.append(rp)

    add(sys.executable)
    add(shutil.which("python"))
    add(shutil.which("python3"))
    home = Path.home()
    # WorkBuddy 各版本目录（真实路径；.workbuddy 下的多半是链接）
    for pat in (
        r"D:/workbuddy/versions/*/resources/vendor/python/python.exe",
        str(home / ".workbuddy" / "binaries" / "python" / "versions" / "*" / "python.exe"),
        r"C:/Program Files/Python3*/python.exe",
        str(home / "AppData" / "Local" / "Programs" / "Python" / "Python3*" / "python.exe"),
    ):
        for p in glob.glob(pat):
            add(p)
    return seen


# ---------------------------------------------------------------- 搭建
def _copy_interpreter(base: str) -> None:
    """复制解释器本体，跳过第三方包与缓存（第三方包由 pip 重新安装）。"""
    src = Path(base).parent
    if TMP.exists():
        shutil.rmtree(TMP, ignore_errors=True)

    def ignore(d: str, names: list[str]) -> list[str]:
        rel = os.path.relpath(d, src).replace("\\", "/")
        skip = set()
        if rel == "Lib":
            skip |= {"site-packages"}
        skip |= {n for n in names if n == "__pycache__"}
        return list(skip)

    shutil.copytree(src, TMP, ignore=ignore, symlinks=False)
    log(f"  解释器已复制：{src} → {TMP}")


def _pip_install() -> bool:
    py = str(TMP / "python.exe")
    rc, out = _run([py, "-m", "ensurepip", "--upgrade"], timeout=300)
    if rc != 0:
        log(f"  [警告] ensurepip 失败：{out.strip()[-200:]}")
    for idx, mirror in enumerate(PIP_MIRRORS):
        cmd = [py, "-m", "pip", "install", "--disable-pip-version-check",
               "--no-warn-script-location", "-r", str(REQUIREMENTS)]
        if mirror:
            cmd += ["-i", mirror]
        log(f"  pip install（{'清华镜像' if mirror else '官方源'}）…")
        rc, out = _run(cmd, timeout=1800)
        if rc == 0:
            return True
        log(f"  [警告] pip 失败：{out.strip()[-300:]}")
    return False


def _copy_site_packages(base: str) -> bool:
    """兜底：把母体的第三方包整体复制过来。"""
    sp = Path(base).parent / "Lib" / "site-packages"
    if not sp.is_dir():
        return False
    dst = TMP / "Lib" / "site-packages"
    dst.mkdir(parents=True, exist_ok=True)
    for item in sp.iterdir():
        target = dst / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink()
        try:
            if item.is_dir():
                shutil.copytree(item, target, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(item, target)
        except OSError as exc:
            log(f"  [警告] 跳过 {item.name}：{exc}")
    log(f"  site-packages 整体复制完成（{sp}）")
    return True


def build() -> int:
    if local_healthy():
        log(f"[OK] 专属环境健康：{LOCAL / 'python.exe'}")
        return 0

    # 安全约束：不能在 .pyenv 自己运行时替换它（会删掉正在使用的文件）。
    # 请换一套 Python 来跑本脚本，例如 WorkBuddy 自带的那套。
    try:
        me = os.path.normcase(os.path.realpath(sys.executable))
        if os.path.normcase(str(LOCAL)) in me:
            log("[拒绝] 当前解释器就是 .pyenv 自己，不能在它运行时替换它。\n"
                "        请用其他 Python 运行本脚本，例如：python scripts\\setup_env.py")
            return 1
    except OSError:
        pass

    bases = find_base_pythons()
    if not bases:
        log("[ERROR] 找不到任何可用的 Python 作为母体")
        return 1

    last_err = ""
    for base in bases:
        ver_rc, ver_out = _run([base, "-c", "import sys;print(sys.version.split()[0])"], timeout=30)
        if ver_rc != 0:
            continue
        log(f"[搭建] 母体：{base}（{ver_out.strip()}）")
        try:
            _copy_interpreter(base)
        except OSError as exc:
            last_err = f"复制解释器失败：{exc}"
            log(f"  [警告] {last_err}")
            continue

        ok = _pip_install() and _env_ok(TMP)
        if not ok:
            log("  [降级] pip 安装未通过验证，改为整体复制母体的第三方包 …")
            ok = _copy_site_packages(base) and _env_ok(TMP)
        if not ok:
            last_err = "工具包验证未通过"
            shutil.rmtree(TMP, ignore_errors=True)
            continue

        # 记录来源，便于以后排查
        (TMP / "SOURCE.txt").write_text(
            f"built: {datetime.now():%Y-%m-%d %H:%M}\nbase: {base}\n"
            f"base_version: {ver_out.strip()}\n", encoding="utf-8")

        # 原子替换：旧的先挪走再改名，避免半成品被启动脚本选中。
        # 安全约束：绝不删除/替换「正在被使用」的旧环境——删了会让运行中的
        # 程序缺文件而崩溃。挪不动就放弃本次替换，保留 TMP 清理后退出。
        old = ROOT / f".pyenv.old.{os.getpid()}"
        can_swap = True
        if LOCAL.exists():
            try:
                LOCAL.rename(old)
            except OSError:
                can_swap = False
                log("  [提示] 旧 .pyenv 正被其他程序占用，本次不替换；关闭相关窗口后重跑即可")
        if not can_swap:
            shutil.rmtree(TMP, ignore_errors=True)
            return 1
        TMP.rename(LOCAL)
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception as exc:                       # noqa: BLE001  清理失败不影响新环境
            log(f"  [提示] 旧环境目录未能自动清理：{old.name}（{type(exc).__name__}），可手动删除")
        log(f"[OK] 专属环境已就绪：{LOCAL / 'python.exe'}")
        return 0

    log(f"[ERROR] 搭建失败：{last_err or '所有母体均不可用'}")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="项目专属 Python 环境：搭建 / 自愈")
    ap.add_argument("--check", action="store_true", help="只体检，不改动")
    args = ap.parse_args()
    if args.check:
        if local_healthy():
            log(f"[OK] {LOCAL / 'python.exe'}")
            return 0
        log(f"[!] 专属环境缺失或缺包：{LOCAL}")
        return 1
    return build()


if __name__ == "__main__":
    raise SystemExit(main())
