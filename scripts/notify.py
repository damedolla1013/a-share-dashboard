#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 桌面弹窗（Toast 通知）：数据落后 / 抓取失败时主动喊人。

为什么要这个
--------------
18:00 的定时任务在后台悄悄跑，失败只写进日志，人不打开日志根本不知道
（12-18、12-21 两天任务没跑，用户直到打开页面才发现）。所以把「人工发现」
换成「机器主动通知」。

实现方式
--------
调 Windows 自带的 Toast 通知（屏幕右下角弹卡片）。用 PowerShell 的
WinRT 接口，不需要装任何额外软件。中文内容通过 UTF-8 BOM 的临时 .ps1
文件传给 PowerShell，避免命令行参数乱码。

设计原则：通知失败绝不能拖垮刷新流程本身——所有异常都吞掉并返回 False，
调用方最多把它写进日志。

用法
----
    import notify
    notify.toast("择时看板", "数据停在 12-17，落后 2 个交易日")
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

# 用 PowerShell 自己的 AppId 发通知：系统认得它，无需在开始菜单建快捷方式
APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

_PS_TEMPLATE = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$AppId = '{app_id}'
$XmlText = @'
{toast_xml}
'@
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($XmlText)
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId).Show($toast)
"""


def toast(title: str, message: str, log=None) -> bool:
    """弹一条桌面通知。返回是否成功（失败只记日志，绝不抛异常）。"""
    try:
        # title / message 里不允许换行（会破坏 here-string），统一压成一行
        title = " ".join(str(title).split())
        message = " ".join(str(message).split())

        toast_xml = (
            '<toast scenario="reminder" duration="long">'
            "<visual><binding template=\"ToastGeneric\">"
            f"<text>{escape(title)}</text>"
            f"<text>{escape(message)}</text>"
            "</binding></visual>"
            "</toast>"
        )

        ps = _PS_TEMPLATE.format(app_id=APP_ID, toast_xml=toast_xml)

        # UTF-8 带 BOM：Windows PowerShell 5.1 只认 BOM 才当 UTF-8 读，
        # 否则中文按 GBK 解析直接乱码。
        with tempfile.NamedTemporaryFile(
                "w", suffix=".ps1", delete=False, encoding="utf-8-sig") as fh:
            fh.write(ps)
            tmp = Path(fh.name)

        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(tmp)],
                capture_output=True, timeout=25)
            ok = r.returncode == 0
            if not ok and log:
                err = (r.stderr or b"").decode("utf-8", errors="replace")[:150]
                log(f"  [通知] toast 失败（code {r.returncode}）：{err}")
            return ok
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except Exception as exc:                                    # noqa: BLE001
        if log:
            log(f"  [通知] toast 异常（{type(exc).__name__}: {str(exc)[:100]}）")
        return False


if __name__ == "__main__":
    # 手动测试：python scripts\notify.py
    ok = toast("择时看板 · 通知测试", "如果你看到这条弹窗，说明通知功能正常。")
    print("toast sent" if ok else "toast failed")
