# -*- coding: utf-8 -*-
"""
bili_device.py — 手機端的 B站 緩存：找得到、列得出、拉得下來、推得回去。

只依賴 adb 與標準庫。所有對外函式都丟例外（AdbError）而不是 sys.exit，
這樣 GUI 才能把錯誤顯示在畫面上而不是整個關掉。

緩存目錄長相（三種 B站 都一樣）：

    <root>/<avid>/<cid>/entry.json          ← 這支影片的中介資料
    <root>/<avid>/<cid>/danmaku.xml
    <root>/<avid>/<cid>/<type_tag>/index.json
    <root>/<avid>/<cid>/<type_tag>/video.m4s
    <root>/<avid>/<cid>/<type_tag>/audio.m4s
"""

import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import unicodedata
from pathlib import Path

import bili_env as ENV
import bili_tailnet as TAIL
import bili_wireguard as WG
from bili_font import clean_text


class AdbError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# 已知的 B站 版本與緩存位置
# --------------------------------------------------------------------------- #

PACKAGES = (
    ("com.bilibili.app.in", "國際版 Bilibili"),
    ("tv.danmaku.bili", "大陸版 哔哩哔哩"),
    ("com.bilibili.app.blue", "概念版 哔哩哔哩"),
)

# {pkg} 會被套上套件名。順序有意義：先找到的優先。
# /sdcard 與 /storage/emulated/0 是同一個地方，所以同一個套件只留第一個找到的。
ROOT_TEMPLATES = (
    "/storage/emulated/0/Android/data/{pkg}/download",
    "/sdcard/Android/data/{pkg}/download",
    "/storage/emulated/0/Android/data/{pkg}/files/download",
    "/sdcard/Android/data/{pkg}/files/download",
)


# --------------------------------------------------------------------------- #
# 檔名
# --------------------------------------------------------------------------- #

_WIN_BAD = '<>:"/\\|?*'
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | \
                {"COM%d" % i for i in range(1, 10)} | \
                {"LPT%d" % i for i in range(1, 10)}


def safe_name(text, limit=80):
    """把影片標題變成可以當檔名的字串（Windows 規則最嚴，照它來）。"""
    text = unicodedata.normalize("NFC", text or "")
    text = "".join("_" if (c in _WIN_BAD or ord(c) < 32) else c for c in text)
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    if not text:
        text = "untitled"
    if len(text) > limit:
        text = text[:limit].rstrip().rstrip(".") + "~"
    if text.split(".")[0].upper() in _WIN_RESERVED:
        text = "_" + text
    return text


# --------------------------------------------------------------------------- #
# adb
# --------------------------------------------------------------------------- #

def adb_exe():
    return ENV.find("adb")


def _adb_env():
    """
    不讓 Git Bash / MSYS 把 /sdcard/... 這種參數改寫成 Windows 路徑。
    （實測不設這兩個，adb 會收到 C:/Program Files/Git/sdcard/...）
    """
    env = dict(os.environ)
    env["MSYS_NO_PATHCONV"] = "1"
    env["MSYS2_ARG_CONV_EXCL"] = "*"
    return env


_NO_WINDOW = 0
if os.name == "nt":
    _NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _run(args, timeout=None):
    exe = adb_exe()
    if exe is None:
        raise AdbError(ENV.missing_hint("adb"))
    try:
        r = subprocess.run([exe] + list(args), capture_output=True,
                           env=_adb_env(), timeout=timeout,
                           creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise AdbError("adb %s 逾時。" % " ".join(args[:2]))
    out = r.stdout.decode("utf-8", "replace")
    err = r.stderr.decode("utf-8", "replace").strip()
    if r.returncode:
        raise AdbError("adb %s 失敗：%s" % (" ".join(args[:2]), err[:400] or "(無訊息)"))
    return out


def check_adb():
    """回傳 (可用, 說明文字)。給 GUI 開場時顯示。"""
    exe = adb_exe()
    if exe is None:
        return False, ENV.missing_hint("adb")
    try:
        ver = _run(["version"], timeout=20).splitlines()[0].strip()
    except AdbError as e:
        return False, str(e)
    return True, "%s（%s）" % (ver, exe)


# adb devices 第二欄：手機接上了，但還在等人在手機上按「允許 USB 偵錯」
WAITING = ("unauthorized", "authorizing")


def device_states():
    """[(序號, 狀態, 型號)]。狀態就是 adb devices 的第二欄：device / unauthorized / offline …"""
    out = _run(["devices", "-l"], timeout=30)
    rows = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        model = ""
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p[6:].replace("_", " ")
        rows.append((parts[0], parts[1], model))
    return rows


def list_devices():
    """回傳 [Device, ...]，只含狀態為 device（可以用）的。"""
    return [Device(serial, model) for serial, state, model in device_states()
            if state == "device"]


def waiting_devices():
    """接上了、但手機還沒按「允許 USB 偵錯」的序號。"""
    return [serial for serial, state, _ in device_states() if state in WAITING]


# --------------------------------------------------------------------------- #
# Windows：adb 看不到手機的時候，看 Windows 自己看到什麼
# --------------------------------------------------------------------------- #
#
# adb 只回答「看得到 / 看不到」。看不到的原因有三種，使用者要做的事完全不同：
#
#   1. USB 偵錯沒開         手機只以「傳輸檔案」（MTP）出現，根本沒有 adb 介面
#   2. adb 介面在，但找不到  Windows 用內建的 WinUSB 驅動接上了 adb 介面，可是手機
#                           沒附上 adb 認得的介面 GUID（部分手機常見）。
#                           補上 DeviceInterfaceGUIDs 這個設定、重啟介面就好 →「補上設定」
#   3. adb 介面沒有驅動      要裝 Google USB Driver（或手機廠商的驅動）
#
# 全部直接問 SetupAPI，幾毫秒，可以放在每 2 秒一次的檢查裡。

# adb（AdbWinApi）用來找手機的介面 GUID；Google USB Driver 的 inf 寫的就是它
ADB_IFACE_GUID = "{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}"
_WPD_IFACE_GUID = "{6AC27878-A6FA-4155-BA85-F98F491D4F33}"
# USB 介面描述的 class / subclass / protocol：ff/42/01 就是 adb
_ADB_COMPAT = "class_ff&subclass_42&prot_01"


def usb_phones():
    r"""
    用「傳輸檔案」（MTP）接著的 USB 裝置路徑（\\?\usb#vid_2d95&pid_6002#…），沒有就 []。
    adb 看不到、這裡又有東西，多半就是 USB 偵錯沒開。
    """
    if os.name != "nt":
        return []
    try:
        return [p for p in _iface_paths(_WPD_IFACE_GUID)
                if p.lower().startswith("\\\\?\\usb#")]
    except Exception:
        return []


def adb_usb_problems():
    """
    接著、而且是 adb 介面（ff/42/01），但 adb 找不到的 USB 介面。
    回傳 [(裝置實例 ID, 驅動服務名稱)]：服務是 "WINUSB" 的可以「補上設定」，
    空字串表示沒有驅動。
    """
    if os.name != "nt":
        return []
    try:
        seen = set(p.lower() for p in _iface_paths(ADB_IFACE_GUID))
        out = []
        for inst, compat, service in _usb_devices():
            if not any(_ADB_COMPAT in c.lower() for c in compat):
                continue
            # 介面路徑是實例 ID 把 \ 換成 #：\\?\usb#vid_..&mi_01#6&...#{guid}
            key = "\\\\?\\" + inst.replace("\\", "#").lower() + "#"
            if any(p.startswith(key) for p in seen):
                continue
            out.append((inst, service.upper()))
        return out
    except Exception:
        return []


# 實例 ID 只會有這些字元；要放進以系統管理員身分執行的指令，多驗一次
_SAFE_INST = re.compile(r"^USB\\[A-Za-z0-9_&.\\-]+$")


def fix_adb_usb(instance_ids, log=lambda s: None):
    """
    幫 adb 介面補上 DeviceInterfaceGUIDs、重啟介面。要系統管理員權限，
    Windows 會跳出「是否允許這個 App 變更你的裝置？」。
    回傳 (成功, 給使用者看的一句話)。

    只動這幾個介面在登錄檔裡的 Device Parameters（Google USB Driver 的 inf 裝好後
    寫的也是同一個值），不裝任何驅動、不改其他設定。
    """
    ids = [i for i in instance_ids if _SAFE_INST.match(i)]
    if not ids:
        return False, "找不到要修的 USB 介面。"
    lines = ["$ErrorActionPreference = 'Stop'", "$rc = 0"]
    for i in ids:
        lines.append(
            "New-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Enum\\%s"
            "\\Device Parameters' -Name DeviceInterfaceGUIDs "
            "-PropertyType MultiString -Value '%s' -Force | Out-Null"
            % (i, ADB_IFACE_GUID))
    for i in ids:
        lines.append("pnputil /restart-device '%s' | Out-Null; "
                     "if ($LASTEXITCODE -ne 0) { $rc = 3 }" % i)
    lines.append("exit $rc")
    rc = _run_elevated_powershell("\n".join(lines))
    if rc is None:
        return False, "沒有補上：Windows 問要不要允許的時候按了「否」。"
    if rc == 0:
        return True, "補好了。"
    if rc == 3:
        return True, "設定補上了，但 Windows 沒辦法自己重新接上：把手機的線拔掉再插一次。"
    return False, "沒補上（結束碼 %s）。可以改裝 Google USB Driver。" % rc


def _run_elevated_powershell(script):
    """以系統管理員身分跑一段 PowerShell，等它結束。回傳結束碼；使用者按「否」回 None。"""
    import base64
    import ctypes
    from ctypes import wintypes

    class SEI(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
                    ("hwnd", wintypes.HWND), ("lpVerb", ctypes.c_wchar_p),
                    ("lpFile", ctypes.c_wchar_p),
                    ("lpParameters", ctypes.c_wchar_p),
                    ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int),
                    ("hInstApp", ctypes.c_void_p), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", ctypes.c_void_p),
                    ("hProcess", ctypes.c_void_p)]

    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    sei = SEI()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x40 | 0x400            # NOCLOSEPROCESS | FLAG_NO_UI
    sei.lpVerb = "runas"
    sei.lpFile = "powershell.exe"
    sei.lpParameters = ("-NoProfile -NonInteractive -ExecutionPolicy Bypass "
                        "-WindowStyle Hidden -EncodedCommand " + encoded)
    sei.nShow = 0
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SEI)]
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        if ctypes.GetLastError() == 1223:       # ERROR_CANCELLED：按了「否」
            return None
        raise OSError("ShellExecuteEx 失敗（%d）" % ctypes.GetLastError())
    k32 = ctypes.windll.kernel32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p,
                                       ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        k32.WaitForSingleObject(sei.hProcess, 120000)
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return code.value
    finally:
        k32.CloseHandle(sei.hProcess)


def _setupapi():
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16),
                    ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

    api = ctypes.windll.setupapi
    api.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    api.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                         ctypes.c_void_p, wintypes.DWORD]
    api.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p]
    api.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    api.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.c_void_p]
    api.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.SetupDiGetDeviceInstanceIdW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD)]
    api.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    return ctypes, wintypes, api, GUID


def _iface_paths(iface_guid):
    """現在接著、登記成 iface_guid 這種介面的裝置路徑。"""
    ctypes, wintypes, api, GUID = _setupapi()

    class IfaceData(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("guid", GUID),
                    ("flags", wintypes.DWORD), ("reserved", ctypes.c_void_p)]

    g = GUID()
    ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(iface_guid),
                                        ctypes.byref(g))
    # DIGCF_PRESENT | DIGCF_DEVICEINTERFACE：只要現在接著的
    h = api.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x12)
    if not h or h == ctypes.c_void_p(-1).value:
        return []
    out = []
    try:
        i = 0
        while True:
            d = IfaceData()
            d.cbSize = ctypes.sizeof(d)
            if not api.SetupDiEnumDeviceInterfaces(h, None, ctypes.byref(g), i,
                                                   ctypes.byref(d)):
                break
            i += 1
            need = wintypes.DWORD()
            api.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(d), None, 0,
                                                 ctypes.byref(need), None)
            if need.value < 8:
                continue
            buf = ctypes.create_string_buffer(need.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize：64 位元是 8、32 位元是 6
            ctypes.c_uint32.from_buffer(buf).value = \
                8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if api.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(d), buf, need,
                                                    None, None):
                out.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
    finally:
        api.SetupDiDestroyDeviceInfoList(h)
    return out


def _usb_devices():
    """現在接著的 USB 裝置：[(實例 ID, [相容 ID…], 驅動服務名稱)]。"""
    ctypes, wintypes, api, GUID = _setupapi()

    class DevInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("guid", GUID),
                    ("devinst", wintypes.DWORD), ("reserved", ctypes.c_void_p)]

    def prop(h, d, key):
        need = wintypes.DWORD()
        api.SetupDiGetDeviceRegistryPropertyW(h, ctypes.byref(d), key, None,
                                              None, 0, ctypes.byref(need))
        if not need.value:
            return []
        buf = ctypes.create_unicode_buffer(need.value // 2 + 2)
        if not api.SetupDiGetDeviceRegistryPropertyW(
                h, ctypes.byref(d), key, None, buf, need.value + 4, None):
            return []
        raw = ctypes.wstring_at(ctypes.addressof(buf), need.value // 2)
        return [x for x in raw.split("\0") if x]

    # DIGCF_PRESENT | DIGCF_ALLCLASSES，只列 USB 匯流排上的
    h = api.SetupDiGetClassDevsW(None, "USB", None, 0x2 | 0x4)
    if not h or h == ctypes.c_void_p(-1).value:
        return []
    out = []
    try:
        i = 0
        while True:
            d = DevInfo()
            d.cbSize = ctypes.sizeof(d)
            if not api.SetupDiEnumDeviceInfo(h, i, ctypes.byref(d)):
                break
            i += 1
            buf = ctypes.create_unicode_buffer(512)
            if not api.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(d), buf, 512,
                                                   None):
                continue
            compat = prop(h, d, 2)          # SPDRP_COMPATIBLEIDS
            service = (prop(h, d, 4) or [""])[0]    # SPDRP_SERVICE
            out.append((buf.value, compat, service))
    finally:
        api.SetupDiDestroyDeviceInfoList(h)
    return out


def usb_diagnosis(rows):
    """
    adb 沒有可用的手機時，說得出原因的話是哪一種：
        ("waiting", [])    手機在問「允許 USB 偵錯嗎？」
        ("driver", ids)    adb 介面在，Windows 少了設定 → fix_adb_usb(ids) 修得好
        ("nodriver", ids)  adb 介面沒有驅動
        ("off", [])        只有「傳輸檔案」，USB 偵錯沒開
        (None, [])         看不出來（沒接、或只接著充電）
    rows 是 device_states() 的結果。
    """
    if any(state in WAITING for _, state, _ in rows):
        return "waiting", []
    probs = adb_usb_problems()
    fix = [inst for inst, service in probs if service == "WINUSB"]
    if fix:
        return "driver", fix
    if probs:
        return "nodriver", [inst for inst, _ in probs]
    if usb_phones():
        return "off", []
    return None, []


def ask_again():
    """
    讓手機再跳一次「允許 USB 偵錯嗎？」。那個問題是 adb 連上手機時觸發的，
    使用者按掉（或沒看到就逾時）之後不會自己再問；把 adb 的背景服務重開，
    它重新連上的時候手機就會再問一次。
    """
    _run_any(["kill-server"], 15)
    _run_any(["start-server"], 30)


# --------------------------------------------------------------------------- #
# 無線偵錯（Wi-Fi）
# --------------------------------------------------------------------------- #
#
# Android 11 以上的「無線偵錯」讓 adb 改走 Wi-Fi，USB 能做的它都能做。
# 流程有兩段，各用一組不同的埠號，這是使用者最容易填錯的地方：
#
#   配對（只有第一次）：手機上「使用配對碼配對裝置」的視窗給一組 IP:埠號
#                       和 6 位數配對碼 -> adb pair
#   連線（之後每次）：  「無線偵錯」主畫面上的「IP 位址和通訊埠」 -> adb connect
#
# 手機重開機或換 Wi-Fi 之後無線偵錯會關掉、埠號會變；配對不用重做。
# 埠號可以不必手打：手機開著無線偵錯時會在區網廣播（mDNS），bili_mdns 看得到
# —— 配對視窗開著的時候連配對用的那組也看得到。
#
# 最省事的配對是 QR 圖碼：電腦畫一張 WIFI:T:ADB;S:<名稱>;P:<密碼>;; 的 QR，
# 手機「使用 QR 圖碼配對裝置」掃了之後，會用 <名稱> 廣播一個配對服務，
# 電腦看到就用 <密碼> 配對。使用者什麼都不用打。
#
# 藍芽沒有這條路：adb 只能走 USB 或網路。

_ADDR = re.compile(r"^\s*([0-9]{1,3}(?:\.[0-9]{1,3}){3})\s*:\s*([0-9]{1,5})\s*$")
_ADDR_ANY = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,3}){3}):([0-9]{1,5})")


def parse_addr(text):
    """「192.168.1.23:37165」-> 同一個字串（容許空白和全形冒號）；看不懂丟 ValueError。"""
    t = (text or "").strip().replace("：", ":").replace(" ", "")
    m = _ADDR.match(t)
    if not m:
        raise ValueError("要填「IP:埠號」，像 192.168.1.23:37165")
    if any(int(p) > 255 for p in m.group(1).split(".")):
        raise ValueError("IP 位址不對：%s" % m.group(1))
    port = int(m.group(2))
    if not 0 < port < 65536:
        raise ValueError("埠號不對：%s" % port)
    return "%s:%d" % (m.group(1), port)


def host_of(addr):
    return (addr or "").rsplit(":", 1)[0]


def vpn_of(host):
    """這個 IP 是走哪個 VPN 的手機："Tailscale"／"WireGuard"，不是就回空字串。"""
    return "Tailscale" if TAIL.is_tailnet(host) else \
        "WireGuard" if WG.is_tunnel(host) else ""


def _run_any(args, timeout):
    """跑 adb，不管結束碼，回傳 (結束碼, stdout+stderr)。"""
    exe = adb_exe()
    if exe is None:
        raise AdbError(ENV.missing_hint("adb"))
    try:
        r = subprocess.run([exe] + list(args), capture_output=True,
                           env=_adb_env(), timeout=timeout,
                           creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    text = (r.stdout + b"\n" + r.stderr).decode("utf-8", "replace").strip()
    return r.returncode, text


def _adb_log_path():
    """adb 背景服務自己的記錄檔：Windows 是暫存資料夾裡的 adb.log，其他系統 /tmp/adb.<uid>.log。"""
    import tempfile
    if os.name == "nt":
        return os.path.join(tempfile.gettempdir(), "adb.log")
    return "/tmp/adb.%d.log" % os.getuid()


def _log_size():
    try:
        return os.path.getsize(_adb_log_path())
    except OSError:
        return None


def _log_since(size):
    """記錄檔從 size 之後新寫進去的部分（拿不到就空字串）。"""
    if size is None:
        return ""
    try:
        with open(_adb_log_path(), "rb") as f:
            f.seek(size)
            return f.read(64 * 1024).decode("utf-8", "replace")
    except OSError:
        return ""


def _pair_raw(addr, password, timeout=30):
    """
    跑一次 adb pair。回傳 (成功?, 原因)。原因是 "code"（配對碼不對）、
    "reach"（連不到配對埠）或 adb 的原話。

    實測（adb 37.0.3，Windows）：配對失敗時 adb 一律只印
    「protocol fault (couldn't read status message)」，連 IP 打錯都是這句。
    真正的原因只寫在背景服務的記錄檔裡，所以失敗了去那裡看：
      Failed to decrypt / Unable to decrypt data   -> 配對碼不對（SPAKE2 對不起來）
      Failed to start pairing connection client     -> 連不到
    """
    before = _log_size()
    rc, out = _run_any(["pair", addr, password], timeout)
    if "successfully paired" in out.lower():
        return True, ""
    low = (out + " " + _log_since(before)).lower()
    if ("wrong password" in low or "decrypt" in low
            or "connection was dropped" in low):
        return False, "code"
    if (rc == -1 or "unable to start pairing" in low or "failed to connect" in low
            or "failed to start pairing" in low or "cannot connect" in low):
        return False, "reach"
    return False, (out.splitlines()[-1] if out else "（沒有訊息）")


def parse_code(text):
    """使用者填的配對碼 -> 6 個數字；不對丟 ValueError。"""
    code = re.sub(r"\D", "", text or "")
    if len(code) != 6:
        raise ValueError("配對碼是手機上顯示的 6 位數字")
    return code


def pair(addr, code, timeout=30):
    """用 6 位數配對碼配對。成功就安靜回來，失敗丟 AdbError（訊息講下一步怎麼做）。"""
    addr = parse_addr(addr)
    code = parse_code(code)
    ok, why = _pair_raw(addr, code, timeout)
    if ok:
        return
    if why == "code":
        why = "配對碼不對，或手機上的配對視窗關了。重新點一次「使用配對碼配對裝置」再試。"
    elif why == "reach":
        why = ("連不到手機。要填「使用配對碼配對裝置」視窗裡的 IP 位址和通訊埠"
               "（不是無線偵錯主畫面那組），而且視窗要開著。")
    else:
        why = "adb 說：%s" % why
    raise AdbError("配對失敗。" + why)


def pair_qr(addr, password, quoted, timeout=30):
    """
    QR 圖碼配對：手機掃了電腦畫的 QR 之後，用 QR 裡的密碼配對一次。
    回傳 (成功?, 原因)，原因同 _pair_raw。

    實測（部分手機）：手機把 QR 裡的名稱和密碼都包上一層雙引號（把它當成 Wi-Fi
    的 SSID／密碼處理），真正的密碼是 "123456" 連引號；原生 Android 不包。
    手機廣播的服務名稱有沒有引號就看得出是哪一種，呼叫端照那個傳 quoted。
    密碼不對時手機會換一個埠重開配對服務（還在轉圈），呼叫端可以等它重新
    廣播後，用另一種再試一次。
    """
    return _pair_raw(addr, '"%s"' % password if quoted else password, timeout)


def known_hosts_path():
    home = os.environ.get("ANDROID_USER_HOME") or \
        os.path.join(os.path.expanduser("~"), ".android")
    return os.path.join(home, "adb_known_hosts.pb")


def paired_guids():
    """
    這台電腦配對過的手機（無線偵錯的 guid，像 adb-<序號>-<亂碼>）。
    adb 配對成功會把手機的 guid 寫進 ~/.android/adb_known_hosts.pb（protobuf，
    裡面就是一串 guid 字串），手機廣播的「連線」服務名稱就是同一個 guid。
    """
    try:
        with open(known_hosts_path(), "rb") as f:
            data = f.read()
    except OSError:
        return set()
    return set(m.decode("ascii") for m in re.findall(rb"adb-[A-Za-z0-9]+-[A-Za-z0-9]+", data))


# ---- 清除配對 ----
#
# 配對其實是兩邊各記一筆：
#   電腦：adb_known_hosts.pb 裡手機的 guid。adb 只會自動連這裡面有的手機。
#   手機：這台電腦的公鑰（~/.android/adbkey.pub）。手機認得公鑰就讓它連。
#
# 實測：電腦這邊拿掉 guid 之後，adb 就不再自動連它；但手機還認得
# 公鑰，所以 adb connect IP:埠號 照樣連得上。手機那邊沒辦法從電腦清：
# cmd adb 只有 is-wifi-supported 之類的查詢，存公鑰的 /data/misc/adb 要 root
# 才讀得到。只能請使用者在手機上「已配對的裝置」裡按「忘記」。

def _varint(b, i):
    n = shift = 0
    while True:
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        shift += 7
        if not c & 0x80:
            return n, i


def _pb_fields(data):
    """protobuf 最外層的欄位 -> [(欄位編號, 這個欄位的原始位元組), ...]。"""
    i, out = 0, []
    while i < len(data):
        start = i
        key, i = _varint(data, i)
        wt = key & 7
        if wt == 2:
            n, i = _varint(data, i)
            i += n
        elif wt == 0:
            _, i = _varint(data, i)
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        else:
            raise ValueError("wire type %d" % wt)
        if i > len(data):
            raise ValueError("truncated")
        out.append((key >> 3, data[start:i]))
    return out


def forget_paired(guid):
    """
    把手機的 guid 從 adb_known_hosts.pb 拿掉（電腦這邊的配對）。檔案格式是
    AdbKnownHosts { repeated HostInfo host_infos = 1; }，HostInfo 裡只有 guid。
    只拿掉含這個 guid 的那幾筆，其他原封不動。回傳有沒有拿掉東西。
    """
    path = known_hosts_path()
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return False
    try:
        fields = _pb_fields(data)
    except (ValueError, IndexError):
        raise AdbError("看不懂 %s，沒有動它。" % path)
    want = guid.encode("ascii")
    keep = [raw for no, raw in fields if not (no == 1 and want in raw)]
    if len(keep) == len(fields):
        return False
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b"".join(keep))
    os.replace(tmp, path)
    return True


def pc_name():
    """手機「已配對的裝置」裡顯示的這台電腦的名字（adbkey.pub 最後那段，像 user@HOST）。"""
    try:
        with open(os.path.join(os.path.dirname(known_hosts_path()), "adbkey.pub"),
                  encoding="utf-8", errors="replace") as f:
            parts = f.read().split()
        return parts[-1] if len(parts) >= 2 else ""
    except OSError:
        return ""


def guid_of(serial):
    """
    一條 Wi-Fi 連線是哪支配對過的手機。mDNS 連的序號本身就是 guid；IP:埠號 連的
    就問手機的 ro.serialno，去配對清單裡找 adb-<序號>-xxx。找不到回空字串。
    """
    inst = serial.split("._adb-tls-", 1)[0]
    if "._adb-tls-" in serial and inst.startswith("adb-"):
        return inst
    if not _ADDR.match(serial):
        return ""
    sn = _SERIALNO.get(serial)
    if sn is None:
        try:
            sn = _run(["-s", serial, "shell", "getprop", "ro.serialno"], timeout=8).strip()
        except AdbError:
            sn = ""
        _SERIALNO[serial] = sn
    if not sn:
        return ""
    return next((g for g in paired_guids() if g.startswith("adb-%s-" % sn)), "")


def connect(addr, timeout=20):
    """連線。成功（或本來就連著）安靜回來，失敗丟 AdbError。"""
    addr = parse_addr(addr)
    rc, out = _run_any(["connect", addr], timeout)
    low = out.lower()
    if ("connected to" in low and "failed" not in low and "cannot" not in low
            and "unable" not in low):
        return addr
    if "authenticate" in low or "unauthorized" in low:
        why = "這台電腦還沒跟手機配對，先配對一次。"
    # Windows 上 adb 直接轉述系統訊息（中文）加 socket 錯誤碼：10061 拒絕、10060 逾時
    elif "refused" in low or "10061" in low:
        why = ("通訊埠可能換了，看一下手機「無線偵錯」主畫面上的那組"
               "（跟配對用的不一樣）。")
    elif (rc == -1 or "timed out" in low or "timeout" in low or "no route" in low
          or "10060" in low or "10065" in low or "10051" in low):
        why = "手機沒有回應。確認連的是同一個網路，而且無線偵錯開著。"
    else:
        why = "adb 說：%s" % (out.splitlines()[-1] if out else "（沒有訊息）")
    raise AdbError("連線失敗。" + why)


def disconnect(serial):
    _run_any(["disconnect", serial], 15)


def parse_mdns(text):
    """adb mdns services 的輸出 -> {"pair": [(名稱, 位址)], "connect": [...]}。"""
    found = {"pair": [], "connect": []}
    for line in (text or "").splitlines():
        m = _ADDR_ANY.search(line)
        if not m:
            continue
        addr = "%s:%s" % (m.group(1), m.group(2))
        name = line.split()[0] if line.split() else ""
        if "_adb-tls-pairing." in line:
            found["pair"].append((name, addr))
        elif "_adb-tls-connect." in line:
            found["connect"].append((name, addr))
    return found


def discover(timeout=3):
    """
    區網上開著無線偵錯的手機。adb 太舊或 mDNS 不能用就回空的，不丟例外。
    先用自己的 mDNS（每張網卡都問，見 bili_mdns），再併上 adb 自己看到的。
    """
    import bili_mdns
    found = {"pair": [], "connect": []}
    try:
        for sv in bili_mdns.browse(min(timeout, 3)):
            key = "pair" if sv.kind == "pairing" else "connect"
            found[key].append((sv.instance, sv.addr))
    except OSError:
        pass
    try:
        rc, out = _run_any(["mdns", "services"], timeout)
        extra = parse_mdns(out)
    except AdbError:
        extra = {"pair": [], "connect": []}
    for key in found:
        have = set(a for _, a in found[key])
        found[key] += [(n, a) for n, a in extra[key] if a not in have]
    return found


# ---- 自己找埠號 ----
#
# 部分手機不在區網廣播無線偵錯的服務，有些網路（學校、公司）
# 也會擋廣播，上面的 discover() 就什麼都找不到。但手機的 IP 通常不變，只有
# 埠號會變（手機重開、無線偵錯關掉再開、在手機上點「重新連線」都會變）。
#
# 所以直接試那支手機的高位埠號（Android 的臨時埠範圍 32768–60999）。開著的
# 埠不一定是 adb，所以每個開著的埠都送一個 adb 的開頭封包（CNXN）：無線偵錯
# 會回 STLS（要求改走 TLS），舊式的 adb tcpip 會回 AUTH 或 CNXN，別的程式不會。
# 這個握手不會配對、不會授權任何東西，送完就斷。
#
# 速度（實測，一支手機）：Windows 碰到「拒絕連線」會自己重試，一個關著的埠
# 要將近 2 秒才回報失敗；但開著的埠在區網裡幾十毫秒就連上。所以每個埠最多
# 等 0.3 秒、同時試 3000 個，整段 28k 個埠約 3 秒，找到 adb 就提早停（通常 2 秒）。
# 一定要快：掃得比手機螢幕自動熄滅還久的話，下面這個問題會讓它白掃。
#
# 實測到的陷阱：手機螢幕鎖過之後，部分手機會悄悄停掉無線偵錯，
# 設定畫面卻還寫著開著、還顯示舊的埠號 —— 那個埠其實拒絕連線。這時候怎麼找
# 都找不到，只能在手機上把無線偵錯關掉再打開（會換一個新的埠號）。

A_CNXN, A_STLS, A_AUTH = 0x4E584E43, 0x534C5453, 0x48545541
PORT_LO, PORT_HI = 32768, 60999


def _cnxn_packet():
    data = b"host::\0"
    return struct.pack("<6I", A_CNXN, 0x01000001, 256 * 1024, len(data), 0,
                       A_CNXN ^ 0xFFFFFFFF) + data


def _sweep(host, ports, ask, concurrency, timeout, stop_at_first, progress):
    """
    同時連很多個埠。連上的交給 ask(reader, writer)，它回傳的東西不是 None 就算找到。
    回傳 [(埠號, ask 回傳的東西), ...]。progress 回傳 True 就提早停。
    """
    import asyncio
    total = len(ports)
    found, state = [], {"next": 0, "done": 0, "stop": False, "t": 0.0}

    async def probe(port):
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        except Exception:
            return
        try:
            got = await ask(r, w)
            if got is not None:
                found.append((port, got))
                if stop_at_first:
                    state["stop"] = True
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    async def worker():
        while not state["stop"] and state["next"] < total:
            port = ports[state["next"]]
            state["next"] += 1
            await probe(port)
            state["done"] += 1
            now = time.time()
            if progress and now - state["t"] > 0.25:
                state["t"] = now
                if progress(state["done"], total) is True:
                    state["stop"] = True

    async def main():
        await asyncio.gather(*(worker() for _ in range(min(concurrency, total))))

    asyncio.run(main())
    if progress:
        progress(total, total)
    return sorted(found)


def find_adb_ports(host, lo=PORT_LO, hi=PORT_HI, extra=(5555,), concurrency=3000,
                   timeout=0.3, stop_at_first=True, progress=None):
    """
    回傳這台主機上有 adb 在聽的埠號 [(埠號, "STLS"/"AUTH"/"CNXN"), ...]。
    progress(已試, 總數) 會被節流呼叫。在背景執行緒呼叫（會跑一陣子）。
    """
    import asyncio
    names = {A_STLS: "STLS", A_AUTH: "AUTH", A_CNXN: "CNXN"}
    packet = _cnxn_packet()

    async def ask(r, w):
        w.write(packet)
        await w.drain()
        hdr = await asyncio.wait_for(r.readexactly(24), 2.0)
        return names.get(struct.unpack("<I", hdr[:4])[0])
    ports = list(extra) + [p for p in range(lo, hi + 1) if p not in extra]
    return _sweep(host, ports, ask, concurrency, timeout, stop_at_first, progress)


def _is_pairing(host, port, timeout=4):
    """
    這個埠是不是配對服務：它一連上就談 TLS，憑證寫的是 O=Android、CN=Adb（見 adb 的
    x509_generator.cpp）。只看憑證，不送配對碼。連線用的那個埠要先講 adb 的開頭
    封包才談 TLS，不會被認成這個。
    """
    import ssl
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE     # 自簽的，每次開視窗都換一張；真假由配對碼把關
    try:
        with socket.create_connection((host, port), timeout) as raw:
            with ctx.wrap_socket(raw) as s:
                der = s.getpeercert(True) or b""
    except (OSError, ValueError):       # ssl.SSLError 是 OSError
        return False
    return b"Android" in der and b"Adb" in der


def find_pair_port(host, timeout=0.3, progress=None, rounds=2, skip=None):
    """
    手機的配對服務（配對碼視窗，或剛掃了 QR 圖碼）開在哪個埠，沒開回 None。在背景
    執行緒呼叫。VPN 上收不到廣播，靠這個就不用請使用者抄埠號。
    skip 是一個集合：問過、不是配對服務的埠記在裡面，下次不再問（有些 App 的埠連得上
    卻不出聲，每問一次要等好幾秒）。
    手機對失敗的配對連線有次數上限，每找到一次會用掉兩次，找到了就要馬上配對。
    """
    skip = set() if skip is None else skip
    from concurrent.futures import ThreadPoolExecutor

    async def ask(r, w):
        return True
    for n in range(rounds):                     # 第一輪可能掉封包，慢一點再找一次
        ports = [p for p, _ in _sweep(host, list(range(PORT_LO, PORT_HI + 1)), ask,
                                      3000, timeout * (n + 1), False, progress)]
        skip &= set(ports)                      # 關掉了，之後再打開可能是別人
        ports = [p for p in ports if p not in skip]
        if ports:
            with ThreadPoolExecutor(8) as pool:
                hits = list(pool.map(lambda p: _is_pairing(host, p), ports))
            skip.update(p for p, hit in zip(ports, hits) if not hit)
            for port, hit in zip(ports, hits):
                if hit:
                    return port
    return None


def drop_stale(host=None):
    """
    adb 還掛著、但已經連不到的 Wi-Fi 連線（狀態 offline）先拿掉。不清的話，
    手機換了埠號之後 adb devices 會一直列著那條死掉的，看起來像連著。
    """
    try:
        out = _run(["devices"], timeout=15)
    except AdbError:
        return
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2 or parts[1] == "device":
            continue
        serial = parts[0]
        if not (_ADDR.match(serial) or "._adb-tls-connect." in serial):
            continue
        if host is None or host_of(serial) == host:
            disconnect(serial)


_SERIALNO = {}          # IP:埠號 -> 手機的 ro.serialno（問過就記著）


def drop_duplicate_wifi(devs):
    """
    同一支手機用 Wi-Fi 連了兩條（一條 IP:埠號，一條 adb 用 mDNS 自己連的
    adb-<序號>-xxx._adb-tls-connect._tcp）時，中斷 IP:埠號 那條，回傳剩下的。
    mDNS 那條留著：手機換埠號之後 adb 會自己跟著連，IP:埠號 那條不會。
    手機的序號只有問了才知道（ro.serialno），每條 IP 連線只問一次。
    """
    by_guid = set()
    for d in devs:
        inst = d.serial.split("._adb-tls-", 1)[0]
        if "._adb-tls-connect." in d.serial and inst.startswith("adb-") \
                and inst.count("-") >= 2:
            by_guid.add(inst[4:].rsplit("-", 1)[0])
    if not by_guid:
        return devs
    keep = []
    for d in devs:
        if _ADDR.match(d.serial):
            sn = _SERIALNO.get(d.serial)
            if sn is None:
                try:
                    sn = _run(["-s", d.serial, "shell", "getprop", "ro.serialno"],
                              timeout=8).strip()
                except AdbError:
                    sn = ""
                _SERIALNO[d.serial] = sn
            if sn and sn in by_guid:
                disconnect(d.serial)
                continue
        keep.append(d)
    return keep


def ping_ms(host, patient=False):
    """
    ping 一下，回傳來回幾毫秒，沒回應是 None。手機不在網路上就別花十幾秒掃它的埠。
    patient：走 VPN 的手機可能睡著了，第一個封包要等通道接起來，多給一次比較久的。
    """
    for wait in (800, 2500) if patient else (800,):
        flag = ["-n", "1", "-w", str(wait)] if os.name == "nt" \
            else ["-c", "1", "-W", str(max(wait // 1000, 1))]
        try:
            r = subprocess.run(["ping"] + flag + [host], capture_output=True,
                               timeout=wait / 1000.0 + 3, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        # 「時間=12ms」「time<1ms」：不管哪種語言，等號或小於後面接數字和 ms。
        # 閘道回「無法連線」時結束碼也是 0，但沒有這個數字
        m = re.search(rb"[=<]\s*([0-9.]+)\s*ms", r.stdout)
        if r.returncode == 0 and m:
            return float(m.group(1))
    return None


def scan_timeout(ms):
    """試埠號時每個埠等多久（秒）：區網 0.3 秒就夠，遠端照來回時間放寬。"""
    return min(max(0.3, ms * 3 / 1000.0), 2.0)


# --------------------------------------------------------------------------- #
# 緩存項目
# --------------------------------------------------------------------------- #

class CacheRoot(object):
    def __init__(self, package, label, path):
        self.package = package
        self.label = label
        self.path = path

    def __repr__(self):
        return "<CacheRoot %s %s>" % (self.label, self.path)


class CacheItem(object):
    """一支緩存影片。entry 是 entry.json 原封不動的內容。"""

    def __init__(self, root, device_path, entry):
        self.root = root
        self.device_path = device_path.rstrip("/")
        self.entry = entry or {}
        e = self.entry
        page = e.get("page_data") or {}
        ep = e.get("ep") or {}

        self.avid = e.get("avid") or e.get("spid") or 0
        self.bvid = e.get("bvid") or ""
        self.cid = page.get("cid") or ep.get("cid") or 0
        # 標題裡常有變化選擇器之類的隱形字元（❤︎ 後面那個），字型沒有字形，
        # 畫出來就是個「?」。它們本來就看不見，清掉不會改變標題的樣子。
        self.title = clean_text((e.get("title") or "").strip())
        part = clean_text((page.get("part") or ep.get("index_title") or "").strip())
        self.part = part if part and part != self.title else ""
        self.owner = clean_text((e.get("owner_name") or "").strip())
        self.duration_ms = e.get("total_time_milli") or 0
        self.total_bytes = e.get("total_bytes") or 0
        self.downloaded_bytes = e.get("downloaded_bytes")
        self.used_bytes = None       # 在手機上實際占用多少，bili_space 掃描時填
        self.quality_dir = str(e.get("type_tag") or "").strip()
        self.quality_desc = (e.get("quality_pithy_description") or "").strip()
        self.media_type = e.get("media_type")
        self.has_dash_audio = e.get("has_dash_audio")
        self.is_completed = e.get("is_completed") is not False
        self.cover = e.get("cover") or ""

    # ---- 顯示 ----

    @property
    def display_name(self):
        if self.part:
            return "%s - %s" % (self.title, self.part)
        return self.title or ("cid %s" % self.cid)

    @property
    def duration_s(self):
        return (self.duration_ms or 0) / 1000.0

    @property
    def quality_path(self):
        return "%s/%s" % (self.device_path, self.quality_dir)

    def remote_files(self):
        """這支影片要處理的檔案，相對於 cid 目錄。"""
        q = self.quality_dir
        return ["entry.json", "%s/index.json" % q,
                "%s/video.m4s" % q, "%s/audio.m4s" % q]

    @property
    def backup_stem(self):
        """備份檔名（不含副檔名）：用標題，不用 cid。"""
        stem = safe_name(self.display_name)
        return stem

    def unsupported_reason(self):
        """不是本工具能處理的格式時回傳原因，否則 None。"""
        if not self.quality_dir:
            return "entry.json 沒有 type_tag，找不到畫質目錄"
        if self.media_type not in (None, 2):
            return "media_type=%s，不是 DASH 緩存（舊版 FLV 分段格式不支援）" \
                   % self.media_type
        if self.has_dash_audio is False:
            return "這支沒有獨立音軌（has_dash_audio=false）"
        if not self.is_completed:
            return "還沒下載完（is_completed=false）"
        db, tb = self.downloaded_bytes, self.total_bytes
        if isinstance(db, int) and isinstance(tb, int) and 0 < db < tb:
            return "還沒下載完（%d / %d bytes）" % (db, tb)
        return None

    def __repr__(self):
        return "<CacheItem %s %s>" % (self.cid, self.display_name[:30])


# --------------------------------------------------------------------------- #
# 裝置
# --------------------------------------------------------------------------- #

class Device(object):
    def __init__(self, serial, model=""):
        self.serial = serial
        self.model = model

    def __repr__(self):
        return "<Device %s %s>" % (self.serial, self.model)

    @property
    def wireless(self):
        """用 Wi-Fi 連著的：序號是 IP:埠號，或 adb 自動連上時用的 mDNS 服務名稱。"""
        return bool(_ADDR.match(self.serial)) or "._adb-tls-connect." in self.serial

    @property
    def label(self):
        if self.wireless:
            host = host_of(self.serial) if _ADDR.match(self.serial) else ""
            where = ("%s %s" % (vpn_of(host) or "Wi-Fi", host)).strip()
            return "%s（%s）" % (self.model, where) if self.model else where
        return "%s（%s）" % (self.serial, self.model) if self.model else self.serial

    # ---- 低階 ----

    def _args(self, *rest):
        return ["-s", self.serial] + list(rest)

    def shell(self, cmd, timeout=180):
        return _run(self._args("shell", cmd), timeout=timeout)

    def force_stop(self, package):
        """把 App 關掉，讓它下次開啟重新讀緩存目錄。"""
        self.shell("am force-stop %s" % package, timeout=30)

    def poke_awake(self):
        """
        讓手機重新計算螢幕自動關閉的時間，回傳下次最晚幾秒後要再叫一次。
        送的是不代表任何按鍵的 KEYCODE_UNKNOWN：不改手機的設定，也不會把
        使用者自己關掉的螢幕點亮。不再送之後，手機照原本的時間關螢幕。
        """
        out = self.shell("input keyevent 0; "
                         "settings get system screen_off_timeout", timeout=15)
        last = (out.split() or [""])[-1]
        secs = int(last) / 1000.0 if last.isdigit() else 30.0
        return max(4.0, min(secs / 3.0, 60.0))

    # ---- 探測 ----

    def find_roots(self):
        """掃描三種 B站 的緩存目錄，回傳實際存在的那些。"""
        probes = []
        for pkg, label in PACKAGES:
            for tpl in ROOT_TEMPLATES:
                probes.append((pkg, label, tpl.format(pkg=pkg)))
        script = "".join('[ -d %s ] && echo OK %s;' % (p, p)
                         for _, _, p in probes)
        out = self.shell(script + " echo DONE", timeout=60)
        alive = set()
        for line in out.splitlines():
            if line.startswith("OK "):
                alive.add(line[3:].strip())
        roots, seen = [], set()
        for pkg, label, path in probes:
            if path in alive and pkg not in seen:
                seen.add(pkg)
                roots.append(CacheRoot(pkg, label, path))
        return roots

    def list_caches(self, roots, progress=None):
        """列出所有 root 底下的緩存影片。"""
        paths = []
        for root in roots:
            out = self.shell("find %s -maxdepth 3 -name entry.json 2>/dev/null; "
                             "echo DONE" % root.path, timeout=120)
            for line in out.splitlines():
                line = line.strip()
                if line.endswith("/entry.json"):
                    paths.append((root, line))
        if progress:
            progress(0, len(paths), "讀取 %d 支影片的中介資料" % len(paths))

        items, done = [], 0
        by_root = {}
        for root, p in paths:
            by_root.setdefault(id(root), (root, []))[1].append(p)
        for root, plist in by_root.values():
            texts = self._cat_many(plist)
            for p in plist:
                done += 1
                if progress:
                    progress(done, len(paths), "讀取中介資料 %d/%d" % (done, len(paths)))
                raw = texts.get(p)
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                items.append(CacheItem(root, p[:-len("/entry.json")], entry))

        items.sort(key=lambda x: -(x.entry.get("time_update_stamp") or 0))
        return items

    def _cat_many(self, paths, chunk=20):
        """
        一次 cat 多個檔案，用 @@@ 當分隔。路徑都是純數字與 c_ 開頭，
        不會有空白，所以不需要引號（避開 Windows -> adb -> sh 的三重跳脫）。
        """
        out = {}
        for i in range(0, len(paths), chunk):
            part = paths[i:i + chunk]
            cmd = "for f in %s; do echo @@@$f; cat $f; echo; done" % " ".join(part)
            txt = self.shell(cmd, timeout=120)
            cur, buf = None, []
            for line in txt.splitlines():
                if line.startswith("@@@"):
                    if cur is not None:
                        out[cur] = "\n".join(buf)
                    cur, buf = line[3:].strip(), []
                elif cur is not None:
                    buf.append(line)
            if cur is not None:
                out[cur] = "\n".join(buf)
        return out

    # ---- 查詢 ----

    def sizes(self, remote_paths):
        """{路徑: 位元組數}，讀不到的不會出現在結果裡。"""
        if not remote_paths:
            return {}
        # 注意：這裡是字串串接而不是 % 格式化，所以 %s/%n 只能寫一個百分號
        out = self.shell("stat -c '%s %n' " + " ".join(remote_paths), timeout=60)
        got = {}
        for line in out.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                got[parts[1].strip()] = int(parts[0])
        return got

    def md5s(self, remote_paths):
        """{路徑: md5}。在裝置上算，大檔會花幾十秒。"""
        if not remote_paths:
            return {}
        out = self.shell("md5sum " + " ".join(remote_paths), timeout=900)
        got = {}
        for line in out.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and len(parts[0]) == 32:
                got[parts[1].strip()] = parts[0].lower()
        return got

    def head_bytes(self, remote_path, n=262144):
        """
        讀裝置上某個檔案的前 n 個位元組（原始位元組，exec-out 不會動 CRLF）。
        用來在決定要不要拉整支影片之前，先看它的 ftyp/moov/sidx。
        """
        exe = adb_exe()
        if exe is None:
            raise AdbError("找不到 adb。")
        try:
            r = subprocess.run(
                [exe] + self._args("exec-out",
                                   "dd if=%s bs=%d count=1 2>/dev/null"
                                   % (remote_path, n)),
                capture_output=True, env=_adb_env(), timeout=120,
                creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise AdbError("讀取 %s 開頭逾時。" % remote_path)
        if r.returncode or not r.stdout:
            raise AdbError("讀不到 %s 的開頭：%s"
                           % (remote_path,
                              r.stderr.decode("utf-8", "replace").strip()[:200]))
        return r.stdout

    def exists(self, remote_path):
        out = self.shell("[ -e %s ] && echo YES || echo NO" % remote_path,
                         timeout=30)
        return "YES" in out

    # ---- 傳輸 ----

    def pull_file(self, remote, local, expect_size=None, progress=None,
                  label=""):
        """
        拉單一檔案。進度用「本機檔案長多大」來算 —— 比解析 adb 的輸出可靠，
        adb 的進度是用 \\r 刷同一行的，跨平台解析很脆。
        """
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        tmp = local.parent / (local.name + ".part")
        if tmp.exists():
            tmp.unlink()
        exe = adb_exe()
        if exe is None:
            raise AdbError("找不到 adb。")
        proc = subprocess.Popen(
            [exe] + self._args("pull", remote, str(tmp)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_adb_env(), creationflags=_NO_WINDOW)
        self._watch(proc, lambda: tmp.stat().st_size if tmp.exists() else 0,
                    expect_size, progress, label)
        out, err = proc.communicate()
        if proc.returncode:
            if tmp.exists():
                tmp.unlink()
            raise AdbError("拉取 %s 失敗：%s"
                           % (remote, err.decode("utf-8", "replace").strip()[:300]))
        if expect_size is not None and tmp.stat().st_size != expect_size:
            got = tmp.stat().st_size
            tmp.unlink()
            raise AdbError("拉取 %s 不完整（裝置 %d bytes，拿到 %d）"
                           % (remote, expect_size, got))
        if local.exists():
            local.unlink()
        tmp.replace(local)
        if progress:
            progress(local.stat().st_size, expect_size or local.stat().st_size, label)

    def push_file(self, local, remote, progress=None, label=""):
        """推單一檔案。進度用裝置上的檔案大小來算。"""
        local = Path(local)
        total = local.stat().st_size
        exe = adb_exe()
        if exe is None:
            raise AdbError("找不到 adb。")
        proc = subprocess.Popen(
            [exe] + self._args("push", str(local), remote),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_adb_env(), creationflags=_NO_WINDOW)

        def on_device():
            try:
                return self.sizes([remote]).get(remote, 0)
            except AdbError:
                return 0

        # 推的時候每問一次 stat 就是一次 adb 往返，所以問得稀疏一點
        self._watch(proc, on_device, total, progress, label, interval=1.0)
        out, err = proc.communicate()
        if proc.returncode:
            raise AdbError("推送 %s 失敗：%s"
                           % (remote, err.decode("utf-8", "replace").strip()[:300]))
        if progress:
            progress(total, total, label)

    @staticmethod
    def _watch(proc, measure, total, progress, label, interval=0.35):
        """proc 跑的時候定期回報進度。"""
        if not progress or not total:
            return
        while proc.poll() is None:
            try:
                progress(min(measure(), total), total, label)
            except OSError:
                pass
            time.sleep(interval)

    # ---- 整支影片 ----

    def pull_cache(self, item, dest_dir, progress=None):
        """
        把一支緩存影片拉到 dest_dir/<cid 目錄名>，回傳本機路徑。
        只拉需要的四個檔案，外加 cid 目錄下的彈幕等小檔。
        """
        dest_dir = Path(dest_dir)
        local = dest_dir / item.device_path.rsplit("/", 1)[-1]
        rels = list(item.remote_files())
        # 彈幕與其他小檔（剪完要跟著平移）
        try:
            out = self.shell("ls -p %s" % item.device_path, timeout=30)
            for name in out.split():
                if not name.endswith("/") and name not in rels:
                    rels.append(name)
        except AdbError:
            pass

        remote_abs = ["%s/%s" % (item.device_path, r) for r in rels]
        sizes = self.sizes(remote_abs)
        grand = sum(sizes.get(p, 0) for p in remote_abs) or 1
        base = [0]

        for rel in rels:
            rp = "%s/%s" % (item.device_path, rel)
            if rp not in sizes:
                continue
            size = sizes[rp]
            start = base[0]

            def sub(done, _total, _label, start=start, rel=rel):
                if progress:
                    progress(start + done, grand, "拉取 %s" % rel)

            self.pull_file(rp, local / rel, expect_size=size, progress=sub,
                           label=rel)
            base[0] += size
            if progress:
                progress(base[0], grand, "拉取 %s" % rel)
        return local

    def push_cache(self, local, item, rels=None, progress=None):
        """
        把本機改好的檔案推回裝置，並在裝置上重算 md5 核對。
        回傳 [(rel, 本機 md5, 裝置 md5, 是否相符), ...]。
        """
        import hashlib
        local = Path(local)
        rels = list(rels or item.remote_files())
        rels = [r for r in rels if (local / r).is_file()]
        grand = sum((local / r).stat().st_size for r in rels) or 1
        base = [0]

        for rel in rels:
            size = (local / rel).stat().st_size
            start = base[0]

            def sub(done, _total, _label, start=start, rel=rel):
                if progress:
                    progress(start + done, grand, "推送 %s" % rel)

            self.push_file(local / rel, "%s/%s" % (item.device_path, rel),
                           progress=sub, label=rel)
            base[0] += size
            if progress:
                progress(base[0], grand, "推送 %s" % rel)

        big = [r for r in rels if r.endswith(".m4s")]
        if not big:
            return []
        if progress:
            progress(grand, grand, "在裝置上重算 md5 核對")
        dev = self.md5s(["%s/%s" % (item.device_path, r) for r in big])
        report = []
        for rel in big:
            h = hashlib.md5()
            with open(local / rel, "rb") as f:
                while True:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    h.update(b)
            mine = h.hexdigest()
            theirs = dev.get("%s/%s" % (item.device_path, rel), "")
            report.append((rel, mine, theirs, mine == theirs))
        return report


# --------------------------------------------------------------------------- #
# 本機暫存
# --------------------------------------------------------------------------- #

STAGE_SIDECAR = ".bili_gui_stage.json"


def stage_state(local):
    """讀暫存目錄旁邊記的狀態（原始 md5、剪過沒有）。"""
    p = Path(local) / STAGE_SIDECAR
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def write_stage_state(local, data):
    p = Path(local) / STAGE_SIDECAR
    merged = stage_state(local)
    merged.update(data)
    p.write_text(json.dumps(merged, ensure_ascii=False, indent=1),
                 encoding="utf-8")
    return merged
