# -*- coding: utf-8 -*-
"""
bili_guide.py — 手機設定的步驟：照廠牌寫出「開發人員選項」在哪裡。

每家把同一個選項放在不同的地方，名稱也不一樣，這是第一次用的人最容易卡住的
一步。手機用 USB 接著的時候，廠牌從 USB 的廠商代碼（VID）看得出來，不用使用者選。

路徑來源：Google 的 developer.android.com/studio/debug/dev-options、
華碩的 asus.com/tw/support/faq/1046846，其他廠牌參考網路上的整理。系統改版後
選單可能搬家，所以每份步驟都附上「在設定裡搜尋」這條退路。
"""

import re

OTHER = "其他／不確定"

# 廠牌 -> (版本號碼在哪, 要連點的項目, 開發人員選項在哪；空的是設定最下面)
_PATHS = {
    OTHER: ("關於手機", "版本號碼", "系統"),
    "Google Pixel": ("關於手機", "版本號碼", "系統"),
    "三星": ("關於手機 → 軟體資訊", "版本號碼", ""),
    "小米／Redmi／POCO": ("我的裝置 → 全部規格", "OS 版本」或「MIUI 版本", "更多設定"),
    "OPPO／realme／OnePlus": ("關於手機 → 版本資訊", "版本號碼", "系統與更新」或「其他設定"),
    "vivo": ("關於手機 → 軟體資訊", "軟體版本", "系統管理"),
    "ASUS": ("系統 → 關於手機 → 軟體資訊", "版本號碼", "系統"),
    "Sony": ("關於手機", "版本號碼", "系統"),
}
BRANDS = list(_PATHS)

# USB 廠商代碼。18d1（Google）不列：很多別家的手機也用它，猜錯比不猜糟
_VID = {
    "04e8": "三星",
    "2717": "小米／Redmi／POCO",
    "22d9": "OPPO／realme／OnePlus",
    "2a70": "OPPO／realme／OnePlus",
    "2d95": "vivo",
    "0b05": "ASUS",
    "0fce": "Sony",
}

FIND = "找不到的話，在手機的設定裡搜尋「%s」。"


def brand_of(usb_paths):
    r"""USB 裝置路徑（\\?\usb#vid_2d95&pid_6002#…）-> 廠牌，認不出來回 ""。"""
    for p in usb_paths:
        m = re.search(r"vid_([0-9a-f]{4})", p.lower())
        if m and m.group(1) in _VID:
            return _VID[m.group(1)]
    return ""


def _developer(brand):
    """打開開發人員選項、走到裡面的兩步。"""
    about, tap, dev = _PATHS.get(brand, _PATHS[OTHER])
    where = "設定 →「%s」→ 開發人員選項" % dev if dev else "設定最下面 → 開發人員選項"
    return ["設定 → %s，連點「%s」7 次" % (about, tap), where]


def _numbered(steps):
    return "\n".join("%d. %s" % (n, s) for n, s in enumerate(steps, 1))


def usb_steps(brand, plugged):
    first, where = _developer(brand)
    steps = [] if plugged else ["用傳輸線接上手機，先解鎖螢幕"]
    return _numbered(steps + [first, where + " → 打開「USB 偵錯」",
                              "手機問「允許 USB 偵錯嗎？」時，按「允許」"])


def wifi_steps(brand):
    first, where = _developer(brand)
    return _numbered(["手機連上 Wi-Fi", first, where + " → 打開「無線偵錯」",
                      "手機問要不要在這個網路上允許時，按「允許」"])


# Tailscale：前兩段只做一次，第三段每次出門要連的時候做。
# 步驟來源：tailscale.com/kb/1022/install-windows、/kb/1079/install-android
TS_PC = _numbered(["安裝 Tailscale",
                   "在螢幕右下角找到它的圖示（可能收在「^」裡）",
                   "在圖示上按右鍵，登入"])
TS_PHONE = _numbered(["在 Google Play 安裝 Tailscale",
                      "打開後按「Get Started」",
                      "手機問要不要建立 VPN 連線時，按同意",
                      "登入跟電腦同一個帳號"])
TS_USE = _numbered(["第一次先讓手機和電腦連同一個 Wi-Fi，在上面配對好",
                    "出門後，手機連上那邊的 Wi-Fi（不能只用行動網路）",
                    "在手機上打開 Tailscale，再打開「無線偵錯」",
                    "在上面的清單按「連線」"])

# WireGuard：設定由程式產生（bili_wireguard），手機掃 QR 圖碼。按鈕的名稱照
# WireGuard Android 版的繁體中文介面（wireguard-android 的 values-zh-rTW）
WG_PC = _numbered(["安裝 WireGuard",
                   "按「建立設定」，Windows 問權限時按「是」"])
WG_PHONE = _numbered(["在 Google Play 安裝 WireGuard",
                      "按「＋」→「掃描 QR code」，掃下面的圖",
                      "名稱隨便取，按「新建通道」",
                      "打開通道的開關。手機問要不要建立 VPN 連線時，按同意"])
WG_USE = _numbered(["手機連著 Wi-Fi（不能只用行動網路），打開「無線偵錯」",
                    "在手機的 WireGuard 打開通道的開關",
                    "第一次：在手機的「無線偵錯」點「使用 QR 圖碼配對裝置」，掃上面「配對新手機」的圖",
                    "之後：在上面的清單按「連線」"])

# ZeroTier 這類：程式問不到裝置清單，IP 要自己填
VPN_OTHER = _numbered(["電腦和手機連上同一個 VPN，而且 VPN 允許裝置互相連線",
                       "跟上面一樣先配對過、手機連著 Wi-Fi、打開「無線偵錯」",
                       "在「找不到手機？手動輸入」的「配對過」填手機的 VPN IP，按「連線」"])
