# -*- coding: utf-8 -*-
"""
bili_tailnet.py — 手機跟電腦不在同一個網路時，從 Tailscale 知道手機在哪。

區網廣播（mDNS）過不了 VPN，bili_mdns 看不到遠端的手機；但 Tailscale 自己知道
同一個帳號底下有哪些裝置，問它的命令列就好，使用者不用抄 IP。只讀狀態，
不登入、不改任何 Tailscale 的設定。

WireGuard 走 bili_wireguard；別的 VPN（ZeroTier…）沒有這種清單，走「手動輸入」填 IP。
"""

import ipaddress
import json
import os
import shutil
import subprocess
from pathlib import Path

DOWNLOAD_URL = "https://tailscale.com/download"

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_NET = ipaddress.ip_network("100.64.0.0/10")


def is_tailnet(host):
    """這個 IP 是不是 Tailscale 發的（100.64.0.0/10）。"""
    try:
        return ipaddress.ip_address(host) in _NET
    except ValueError:
        return False


def exe():
    found = shutil.which("tailscale")
    if found:
        return found
    for var in ("ProgramFiles", "ProgramW6432"):
        base = os.environ.get(var)
        if base:
            p = Path(base) / "Tailscale" / "tailscale.exe"
            if p.is_file():
                return str(p)
    return None


def parse(text):
    """
    tailscale status --json 的輸出 -> (狀態, 手機清單)。
    狀態："on" 可以用、"off" 裝了但沒登入或沒打開。
    手機：{"ip", "name", "online", "lan"}；lan 是它走區網直連時的區網 IP。
    """
    try:
        data = json.loads(text)
    except ValueError:
        return "off", []
    if not isinstance(data, dict) or data.get("BackendState") != "Running":
        return "off", []
    phones = []
    for peer in (data.get("Peer") or {}).values():
        if (peer.get("OS") or "").lower() != "android":
            continue
        ip = next((a for a in peer.get("TailscaleIPs") or [] if is_tailnet(a)), "")
        if ip:
            phones.append({"ip": ip, "name": peer.get("HostName") or "",
                           "online": bool(peer.get("Online")),
                           "lan": (peer.get("CurAddr") or "").rsplit(":", 1)[0]})
    return "on", phones


def status(timeout=4):
    """（背景執行緒）同 parse()，沒裝 Tailscale 時狀態是 "missing"。"""
    path = exe()
    if path is None:
        return "missing", []
    try:
        r = subprocess.run([path, "status", "--json"], capture_output=True,
                           timeout=timeout, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return "off", []
    return parse(r.stdout.decode("utf-8", "replace"))
