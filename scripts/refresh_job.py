"""每日刷新作业：抓数 → 重建页面 → 提交并推送（驱动 GitHub Pages 重新部署）。

为什么是这个流程
----------------
原本设想让 GitHub Actions 每天自己抓数再部署。但实测发现：**东财会对触发
风控的 IP 做临时封锁**（连接被直接掐断，而非返回 429）。GitHub 的 runner 在
海外机房 IP，被封的概率远高于家用宽带。

所以改成：**本地机器负责抓数（已有计划任务），抓完推送到 GitHub，
Pages 随之自动重新部署。** 仓库只承担「存数据 + 托管页面」的角色，
不在 CI 里碰东财接口。

抗封锁重试
----------
东财的封锁是临时的（通常几十分钟到几小时）。本作业不会因为一次失败就放弃：
按 5 / 15 / 30 / 45 分钟的冷却间隔重试，累计最长等待约 1.5 小时，
足够等到封锁解除。

用法
----
    python scripts/refresh_job.py            # 抓数 + 重建 + 提交推送
    python scripts/refresh_job.py --no-push  # 只抓数重建，不推送
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as B          # noqa: E402

# 重试冷却（分钟）：抓取失败后的等待时间
# 外层长冷却：扛住东财的 IP 级封锁
COOLDOWN_MIN = [5, 15, 30]
# 可用环境变量覆盖（仅用于测试/排障，例如设为 0 可立即重试）
_env_cd = os.environ.get("REFRESH_COOLDOWN_MIN")
if _env_cd:
    try:
        COOLDOWN_MIN = [float(x) for x in _env_cd.split(",")]
    except ValueError:
        pass
MAX_ROUNDS = len(COOLDOWN_MIN) + 1


def log(msg: str) -> None:
    print(msg, flush=True)


def find_git() -> str | None:
    """定位 git 可执行文件。

    Windows 计划任务的 PATH 与交互式命令行不同：git 往往**不在**持久化
    PATH 里（只在 WorkBuddy / GitHub Desktop 的私有目录中）。
    与 refresh_only.bat 定位 Python 的做法一致，这里做多级探测，
    找不到就明确返回 None 并在日志里说明，而不是让整条推送链静默失败。
    """
    exe = "git.exe" if os.name == "nt" else "git"
    found = shutil.which(exe)
    if found:
        return found

    home = Path.home()
    local = os.environ.get("LOCALAPPDATA", "")
    candidates: list[Path] = []

    # 1) GitHub Desktop 自带的 git
    if local:
        candidates += sorted(
            Path(local).glob("GitHubDesktop/app-*/resources/app/git/cmd/git.exe"),
            reverse=True)
    # 2) WorkBuddy 自带的 PortableGit
    candidates += sorted(
        (home / ".workbuddy" / "binaries" / "PortableGit" / "versions").glob("*/bin/git.exe"),
        reverse=True)
    # 3) 标准安装位置
    candidates += [
        Path(r"C:/Program Files/Git/cmd/git.exe"),
        Path(r"C:/Program Files (x86)/Git/cmd/git.exe"),
        Path(local) / "Programs" / "Git" / "cmd" / "git.exe" if local else Path("."),
    ]
    # 4) WorkBuddy 安装目录内的 PortableGit
    candidates += sorted(
        Path(r"D://workbuddy//resources//vendor//PortableGit").glob("*/bin/git.exe"),
        reverse=True)

    for c in candidates:
        try:
            if c and c.is_file():
                return str(c)
        except OSError:
            continue
    return None


GIT = None


def _git(*args: str) -> tuple[int, str]:
    global GIT
    if GIT is None:
        GIT = find_git()
    if GIT is None:
        return 127, "找不到 git 可执行文件"
    p = subprocess.run([GIT, *args], cwd=str(ROOT),
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def has_remote() -> bool:
    rc, out = _git("remote")
    return rc == 0 and "origin" in out


def _head_message() -> str:
    """取最新提交的完整信息，供 API 推送复用。"""
    rc, out = _git("log", "-1", "--pretty=%B")
    return (out or "").strip() or "data: refresh"


def commit_and_push() -> tuple[bool, str]:
    """把 data/、data.json 与 择时-评估体系(权益).html 提交并推送。返回 (是否推送成功, 说明)。"""
    global GIT
    if not has_remote():
        return True, "未配置远程仓库，跳过推送（本地数据已更新）"

    if GIT is None:
        GIT = find_git()
    log(f"  git = {GIT or '（未找到）'}")
    if GIT is None:
        return False, ("未找到 git 可执行文件（计划任务的 PATH 里通常没有 git）。"
                       "数据已保存在本地，可手动在命令行执行 git push。")

    # 发布范围：数据 + 页面 + 生成物 + **代码**。
    # 为什么代码必须一起发：页面是 scripts/build_dashboard.py 生成的，
    # 如果只发页面不发票据，云端定时任务下次重建时用的是远端那份旧脚本，
    # 刚发布的新能力会被悄悄回退掉。
    # data.json 是页面 L2 层的云端兜底快照；version.json 是页面的版本探针。
    rc, out = _git("add", "data", "择时-评估体系(权益).html", "data.json", "version.json",
                   "scripts", ".github", "index.html", "dashboard.html", "README.md")
    if rc != 0:
        return False, f"git add 失败：{out.strip()[:200]}"

    rc, out = _git("diff", "--staged", "--quiet")
    if rc == 0:
        return True, "数据无变化，无需提交"

    stamp = B.now_cn().strftime("%Y-%m-%d %H:%M")
    rc, out = _git("commit", "-m", f"data: refresh {stamp}")
    if rc != 0:
        return False, f"git commit 失败：{out.strip()[:200]}"

    rc, out = _git("push")
    if rc != 0:
        # git 走 https://github.com 可能被链路掐断；api.github.com 往往还通，
        # 用 Git Data API 把同样的内容写进远端分支，Pages 照样重新部署。
        log("  git push 不可用，改用 GitHub API 推送 …")
        try:
            import gh_api
            ok, msg = gh_api.push_files(GIT, _head_message(), log=log)
        except Exception as exc:                   # noqa: BLE001
            ok, msg = False, f"API 兜底异常（{type(exc).__name__}: {str(exc)[:120]}）"
        if ok:
            _resync_to_remote(log=log)
            return True, f"git push 失败，已改用 API 推送：{msg}"
        return False, (f"git push 失败：{out.strip()[:150]}；"
                       f"API 兜底也失败：{msg}")
    return True, "已提交并推送到 GitHub，Pages 将自动重新部署"


def _resync_to_remote(log=print) -> None:
    """API 推送后，把本地分支重新锚到远端最新提交上。

    为什么必须做：API 兜底推送是在远端**新建**一个提交（内容与本地 HEAD
    相同、SHA 不同），本地与远端的历史从此对不上——git 认不出两边是同一个
    提交，于是下次合并会大面积冲突（页面/data.json/scripts 全撞），
    而且两边会互相覆盖。推完立刻重锚一次，这条链就不会再分叉。
    注意：重锚的前提是工作区没有未提交改动（有的话放弃重锚）。
    """
    rc, out = _git("status", "--porcelain")
    if rc == 0 and out.strip():
        log("  工作区有未提交改动，跳过重锚（避免丢改动）")
        return
    rc, out = _git("rev-parse", "--abbrev-ref", "HEAD")
    branch = out.strip() if rc == 0 and out.strip() else "master"
    rc, out = _git("fetch", "origin", branch)
    if rc != 0:
        log(f"  重锚失败（fetch 失败）：{out.strip()[:120]}")
        return
    rc, out = _git("reset", "--hard", f"origin/{branch}")
    if rc != 0:
        log(f"  重锚失败（reset 失败）：{out.strip()[:120]}")
        return
    log(f"  已重锚到 origin/{branch}（消除本地与远端的历史分叉）")


def data_lag() -> tuple[str | None, str | None]:
    """返回 (本地序列最新日期, 应到的最新完整交易日)，用于判断数据是否落后。"""
    import pb_snapshot as P
    target = B.last_complete_trading_day(B.fetch_calendar(P))
    return B._last_cached_date(), target


def _weekday_lag(cached: str) -> int:
    """(cached, 今天] 之间的工作日数——日历不可用时的兜底估算。"""
    try:
        start = date.fromisoformat(cached)
    except (ValueError, TypeError):
        return 0
    n = 0
    cur = start + timedelta(days=1)
    today = date.today()
    while cur <= today:
        if cur.weekday() < 5:
            n += 1
        cur = cur + timedelta(days=1)
    return n


def _notify(title: str, msg: str) -> None:
    """失败/落后时弹桌面通知。通知失败绝不阻断刷新流程本身。"""
    try:
        import notify
        notify.toast(title, msg, log=log)
    except Exception as exc:                           # noqa: BLE001
        log(f"  [通知] 弹窗失败（{type(exc).__name__}: {str(exc)[:80]}）")


def env_selfheal() -> bool:
    """项目专属 Python（.pyenv）缺失或缺包时，后台重建一份，下次运行自动切换。

    为什么在刷新作业里做：18:00 的计划任务是唯一「每天一定会跑」的入口，
    由它发现环境坏了并顺手修好，用户不必等到某天发现数据没更新再来处理。
    只在 .pyenv 不健康时才触发；重建在独立后台进程里进行，不拖慢本次刷新。
    """
    local = ROOT / ".pyenv" / "python.exe"
    try:
        # 本次刷新若正运行在 .pyenv 里，就不能在它运行时替换它（setup_env 也会拒绝）
        me = os.path.normcase(os.path.realpath(sys.executable))
        if os.path.normcase(str(local)) in me:
            return False
        if local.is_file():
            # 必须确认工具包来自 .pyenv 自己（光杆 exe 会经注册表退回别的库，造成假健康）
            r = subprocess.run(
                [str(local), "-c",
                 "import sys, os, requests, akshare, pandas, tzdata; "
                 "assert os.path.normcase(sys.argv[1]) in "
                 "os.path.normcase(os.path.realpath(sys.prefix))",
                 str(local)],
                capture_output=True, timeout=90)
            if r.returncode == 0:
                return False
        log("  [环境] 项目专属 Python 缺失或缺包，正在后台重建（logs\\setup_env.log）…")
        logdir = ROOT / "logs"
        logdir.mkdir(exist_ok=True)
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0   # DETACHED | NEW_PROCESS_GROUP
        with open(logdir / "setup_env.log", "ab") as out:
            subprocess.Popen(
                [sys.executable, str(ROOT / "scripts" / "setup_env.py")],
                cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
        return True
    except Exception as exc:                           # noqa: BLE001
        log(f"  [环境] 自愈检查跳过（{type(exc).__name__}: {str(exc)[:80]}）")
        return False


def run_once() -> bool:
    """跑一轮刷新。返回 True 表示数据已更新到最新交易日。"""
    try:
        import pb_snapshot as P
        # 先检测并回补历史空洞（有洞补、无洞跳过）；失败不阻断当日常规抓取。
        try:
            gaps = B.detect_gaps(P)
            # 「当天」不算空洞：收盘后由实时快照直接写入（口径与平时一致，只发少量
            # 快照请求）。此前把当天也拿去回溯重建，等于每天白跑一遍 300 只股票的
            # 历史复算（数分钟、无输出），东财 K 线中途被封时更会卡死（12-23 事故）。
            # 只有「过去遗漏的交易日」才需要回溯补数；若当天实时抓取失败没写成，
            # 明天它会变成历史空洞被自动补回。
            hist_gaps = [d for d in gaps if d < B.today_cn()]
            if hist_gaps:
                B.backfill_gaps(P, hist_gaps)
            elif gaps:
                log(f"  空洞检测：仅缺当日 {gaps[0]}，由实时快照写入（无需历史回溯）")
            else:
                log("  空洞检测：三条序列完整，无需补数")
        except Exception as ge:
            log(f"  [警告] 空洞补数失败（{type(ge).__name__}: {str(ge)[:120]}），继续常规刷新")

        cal = B.fetch_calendar(P)
        target = B.last_complete_trading_day(cal)
        cached = B._last_cached_date()
        if target and cached and target <= cached:
            log(f"  数据已是最新交易日 {cached}，无需抓取")
            B.build_payload(live=False, auto=False)
            return True
        if target:
            log(f"  目标交易日 {target}（本地 {cached}），开始抓取 …")
        else:
            log(f"  交易日历获取失败（可能同样被封禁），本地 {cached}，仍尝试抓取 …")
        B.build_payload(live=True, auto=False)
        return True
    except Exception as exc:                       # noqa: BLE001
        log(f"  [失败] {type(exc).__name__}: {str(exc)[:220]}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="每日刷新作业（抓数 + 重建 + 推送）")
    ap.add_argument("--no-push", action="store_true", help="不提交推送")
    args = ap.parse_args()

    # 环境自愈：专属 Python 坏了就后台重建（本次用现有解释器跑完，下次自动切换）
    env_selfheal()

    ok = False
    for rnd in range(1, MAX_ROUNDS + 1):
        log(f"=== 第 {rnd}/{MAX_ROUNDS} 轮 ===")
        ok = run_once()
        if ok:
            break
        if rnd < MAX_ROUNDS:
            wait = COOLDOWN_MIN[rnd - 1] * 60
            log(f"  抓取失败，等待 {COOLDOWN_MIN[rnd - 1]} 分钟后重试"
                f"（东财可能临时封禁了本机 IP）…")
            time.sleep(wait)

    if not ok:
        log("[ERROR] 所有重试均失败，保留现有数据不变")
        _notify("择时看板 · 抓取失败",
                "连续多轮抓取都失败了（接口封锁或网络问题），数据未更新。"
                "可稍后双击 启动.bat 重试。")
        return 2

    # 无论是否抓到新数据，都重建一次页面（页面数据整块内嵌，重算即最新）
    try:
        payload = B.build_payload(live=False, auto=False)
        out = B.write_dashboard(payload)          # 必须真正落盘，只算 payload 页面不会变
        log(f"页面已重建：{out.name}（{payload['meta']['range']}）")
    except Exception as exc:                       # noqa: BLE001
        log(f"[警告] 页面重建失败：{exc}")

    # 数据是否真的追上「最近完整交易日」：没追上不许报 OK。
    # 12-22：补数因缺 akshare 失败，脚本仍 exit 0 并打印 [OK]，启动脚本照常提示
    # 成功，页面却停在 12-17。沉默失败必须变响：落后就 exit 4，让启动脚本报 [!]。
    # 12-22 晚：再加两层兜底——
    #   a) 交易日历拿不到（东财+腾讯都不通）时改按工作日估算，不再静默放过；
    #   b) 自检本身抛异常也按「落后」处理，宁可疑心不放过；
    #   c) 判定落后/推送失败时弹桌面通知，不等用户自己打开页面才发现。
    behind = False
    behind_msg = ""
    try:
        cached, target = data_lag()
        if target and cached:
            if cached < target:
                behind = True
                behind_msg = f"数据停留在 {cached}，落后目标交易日 {target}"
                log(f"[警告] {behind_msg}；请看上面的 [警告]/[失败] 行")
        elif cached:
            lag = _weekday_lag(cached)
            if lag >= 3:
                behind = True
                behind_msg = f"交易日历不可用，数据停留在 {cached}（约落后 {lag} 个工作日，估算）"
                log(f"[警告] {behind_msg}")
            else:
                log(f"  [警告] 日历不可用，数据 {cached} 工作日估算落后 {lag} 天，暂判正常")
        else:
            behind = True
            behind_msg = "本地数据序列读取失败，无法确认新鲜度"
            log(f"[警告] {behind_msg}")
    except Exception as exc:                       # noqa: BLE001
        behind = True
        behind_msg = f"新鲜度自检异常（{type(exc).__name__}），按落后处理"
        log(f"  [警告] {behind_msg}：{str(exc)[:100]}")

    if args.no_push:
        log("--no-push：跳过提交推送")
        if behind:
            _notify("择时看板 · 数据没更新", behind_msg + "。请查看日志或双击 启动.bat。")
        return 4 if behind else 0

    ok2, msg = commit_and_push()
    log(f"  推送：{msg}")
    if not ok2:
        _notify("择时看板 · 推送失败",
                "数据已更新到本地，但没能同步到线上页面（GitHub 推送异常）。"
                "明天会自动重试推送。")
        return 3
    if behind:
        _notify("择时看板 · 数据没更新", behind_msg + "。请查看日志或双击 启动.bat。")
    return 4 if behind else 0


if __name__ == "__main__":
    raise SystemExit(main())
