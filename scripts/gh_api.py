"""GitHub API 推送兜底（git push 失败时使用）。

为什么需要
----------
本项目每天 18:00 由计划任务推送一次，驱动 GitHub Pages 重新部署。
但 `git push` 走的是 `https://github.com`，本机网络环境下常被代理/链路掐断
（schannel: server closed abruptly / CONNECT tunnel 502），而
`https://api.github.com` 仍然可达。于是补一条 API 通道：git 推不上去时，
用 Git Data API 直接把文件写进远端分支，Pages 照样重新部署。

实现要点
--------
不做「整个仓库重传」，而是先比对本地 HEAD 与远端 branch 的 tree：
- 本地有、远端没有 → 新增
- blob sha 不同 → 修改
- 远端有、本地没有 → 删除
git 的 blob sha 与 GitHub 的 blob sha 算法一致，所以能直接比 sha，
只有真正变化的文件才上传内容（每天通常 3~7 个）。

token 来源（按优先级）
--------------------
1. 环境变量 GITHUB_TOKEN / GH_TOKEN
2. 项目根目录 github_token.txt（**已加入 .gitignore，不进仓库**）

用法
----
    from gh_api import push_files
    ok, msg = push_files(git_exe, message, log=print)
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKEN_FILE = ROOT / "github_token.txt"
API = "https://api.github.com"
BRANCH = "master"


def read_token() -> str | None:
    """按 环境变量 → github_token.txt 的顺序取 token。"""
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        v = (os.environ.get(key) or "").strip()
        if v:
            return v
    if TOKEN_FILE.exists():
        v = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if v:
            return v
    return None


def _git(git_exe: str, *args: str) -> str:
    p = subprocess.run([git_exe, *args], cwd=str(ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "").strip()[:200])
    return p.stdout or ""


def _git_bytes(git_exe: str, *args: str) -> bytes:
    """二进制安全地取 git 对象内容（不能用 text=True，行尾会被改写）。"""
    p = subprocess.run([git_exe, *args], cwd=str(ROOT), capture_output=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or b"").decode("utf-8", "replace").strip()[:200])
    return p.stdout


def _repo_slug(git_exe: str) -> tuple[str, str]:
    """从 origin 的 URL 解析 owner/repo。"""
    url = _git(git_exe, "remote", "get-url", "origin").strip()
    s = url[:-4] if url.endswith(".git") else url
    s = s.replace(":", "/")
    parts = [p for p in s.split("/") if p]
    if len(parts) < 2:
        raise RuntimeError(f"无法解析仓库地址：{url}")
    return parts[-2], parts[-1]


def _api(method: str, path: str, token: str, data: dict | None = None,
         retries: int = 3) -> dict:
    url = API + path
    body = json.dumps(data).encode("utf-8") if data is not None else None
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, method=method, data=body, headers={
            "Authorization": "token " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "ashare-dashboard-refresh",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"API {method} {path} 失败：{last}")


def _local_blobs(git_exe: str) -> dict[str, str]:
    """本地 HEAD 的 path → blob sha（只取普通文件）。"""
    out = _git(git_exe, "ls-tree", "-r", "-z", "HEAD")
    blobs: dict[str, str] = {}
    for rec in out.split("\x00"):
        if not rec.strip():
            continue
        meta, _, path = rec.partition("\t")
        bits = meta.split()
        if len(bits) >= 3 and bits[1] == "blob":
            blobs[path] = bits[2]
    return blobs


def _remote_blobs(owner: str, repo: str, tree_sha: str, token: str) -> dict[str, str]:
    data = _api("GET", f"/repos/{owner}/{repo}/git/trees/{tree_sha}?recursive=1", token)
    blobs: dict[str, str] = {}
    for item in data.get("tree", []):
        if item.get("type") == "blob":
            blobs[item["path"]] = item["sha"]
    return blobs


def _remote_blob_bytes(owner: str, repo: str, sha: str, token: str) -> bytes | None:
    """取远端某个 blob 的原始字节（取不到返回 None）。"""
    try:
        d = _api("GET", f"/repos/{owner}/{repo}/git/blobs/{sha}", token)
        return base64.b64decode(d.get("content") or "")
    except Exception:                                   # noqa: BLE001
        return None


def remote_file_bytes(path: str, git_exe: str, ref: str = BRANCH) -> bytes | None:
    """读远端分支上某个文件的原始字节（走 API，不依赖 git fetch）。

    为什么不用 git fetch：本机到 github.com 的链路不稳——实测多次出现
    `schannel: server closed abruptly` / `CONNECT tunnel failed 502`，
    而 api.github.com 一直可达。这条读通道必须独立于 git 链路，
    否则「先看远端再决定要不要抓数」这一步会在最需要的时候失效。

    返回原始字节（BOM、行尾都原样保留），取不到返回 None。
    """
    token = read_token()
    if not token:
        return None
    try:
        owner, repo = _repo_slug(git_exe)
        d = _api("GET", f"/repos/{owner}/{repo}/contents/{path}?ref={ref}", token)
        raw = d.get("content")
        if raw:
            return base64.b64decode(raw)
        url = d.get("download_url")
        if url:
            with urllib.request.urlopen(url, timeout=90) as r:
                return r.read()
        return None
    except Exception:                                   # noqa: BLE001
        return None


def remote_file_text(path: str, git_exe: str, ref: str = BRANCH) -> str | None:
    """remote_file_bytes 的文本版本（解码为 UTF-8，忽略 BOM）。"""
    b = remote_file_bytes(path, git_exe, ref)
    if b is None:
        return None
    return b.decode("utf-8-sig", "replace")


def _is_series_csv(path: str) -> bool:
    """是不是十年历史序列文件（data/*.csv）。"""
    return path.startswith("data/") and path.endswith(".csv")


def _in_scope(path: str, only_prefixes: list[str] | None) -> bool:
    """只同步指定路径前缀时，判断该文件是否在范围内。None 表示全量同步。"""
    if only_prefixes is None:
        return True
    return any(path.startswith(p) for p in only_prefixes)


def push_files(git_exe: str, message: str, log=print,
               only_prefixes: list[str] | None = None) -> tuple[bool, str]:
    """把本地 HEAD 的内容同步到远端分支。返回 (是否成功, 说明)。

    only_prefixes
    -------------
    只同步这些路径前缀下的文件，其余文件在远端保持原样（不动、不删）。

    为什么需要它：2026-12-30 起云端是线上页面的**唯一构建者**，本机只负责
    抓数、只提交数据。本机工作区里的 HTML / version.json 是上一次构建的旧产物
    ——如果 API 兜底按整树同步，就会用本机的旧页面覆盖掉云端刚构建好的新页面，
    线上产物随之倒退。本机调用时传 only_prefixes=["data/", "data.json"]，
    数据照推，页面绝不动。
    """
    token = read_token()
    if not token:
        return False, (f"未找到 GitHub token：请在项目根目录放 github_token.txt"
                       f"（已加入 .gitignore），或设置环境变量 GITHUB_TOKEN")

    try:
        owner, repo = _repo_slug(git_exe)
        ref = _api("GET", f"/repos/{owner}/{repo}/git/ref/heads/{BRANCH}", token)
        head_sha = ref["object"]["sha"]
        base_tree = _api("GET", f"/repos/{owner}/{repo}/git/commits/{head_sha}", token)["tree"]["sha"]

        local = _local_blobs(git_exe)
        remote = _remote_blobs(owner, repo, base_tree, token)

        entries: list[dict] = []
        added = changed = removed = 0
        skipped: list[str] = []
        for path, sha in local.items():
            if not _in_scope(path, only_prefixes):
                continue
            if path not in remote:
                added += 1
            elif remote[path] != sha:
                changed += 1
            else:
                continue
            # 用 git 里的 blob 内容（不是工作区字节）：工作区可能被 autocrlf
            # 换成 CRLF，直接上传会让远端 sha 与本地 sha 永远不相等，
            # 结果每次都把这批文件重新判成「已修改」重复上传。
            content = _git_bytes(git_exe, "cat-file", "blob", sha)
            # 保护：历史序列是「只增不减」的。若远端同一文件的行数比本地多，
            # 说明远端那份更新（多半是云端定时任务先取到了新一天的数据），
            # 这时若用本地覆盖，远端多出来的那些交易日会被抹掉。
            # 这道检查是 2026-12-30 排查「本机与云端两个构建者互相覆盖」时加的。
            if _is_series_csv(path) and path in remote:
                rb = _remote_blob_bytes(owner, repo, remote[path], token)
                if rb is not None and rb.count(b"\n") > content.count(b"\n"):
                    skipped.append(f"{path}(远端 {rb.count(chr(10).encode())} 行 > 本地 {content.count(chr(10).encode())} 行)")
                    changed -= 1
                    continue
            blob = _api("POST", f"/repos/{owner}/{repo}/git/blobs",
                        token, {"content": base64.b64encode(content).decode(),
                                "encoding": "base64"})
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})

        for path in remote:
            if not _in_scope(path, only_prefixes):
                continue
            if path not in local:
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                removed += 1

        if skipped:
            log("  远端更新的序列文件保持不动：" + "；".join(skipped))
        if not entries:
            return True, f"远端已与本地一致（{head_sha[:8]}），无需推送"

        tree = _api("POST", f"/repos/{owner}/{repo}/git/trees", token,
                    {"base_tree": base_tree, "tree": entries})
        commit = _api("POST", f"/repos/{owner}/{repo}/git/commits", token,
                      {"message": message, "tree": tree["sha"], "parents": [head_sha]})
        _api("PATCH", f"/repos/{owner}/{repo}/git/refs/heads/{BRANCH}", token,
             {"sha": commit["sha"]})
        log(f"  API 推送成功：{commit['sha'][:8]}（新增 {added} / 修改 {changed} / 删除 {removed}）")
        return True, f"已用 API 推送 {commit['sha'][:8]}（+{added} ~{changed} -{removed}）"
    except Exception as exc:                       # noqa: BLE001
        return False, f"API 推送失败：{type(exc).__name__}: {str(exc)[:200]}"
