# -*- coding: utf-8 -*-
"""
bili_wireguard.py — 不用帳號的 VPN：電腦開一條 WireGuard 通道，手機掃 QR 圖碼加入。

跟 Tailscale 的差別：沒有中間的伺服器幫忙牽線，所以手機要能直接連到電腦。
同一個內網但隔著 Wi-Fi 分享器的情況剛好可以：分享器擋的是「電腦連手機」，
手機往外連電腦不會擋。通道由手機先連，連上之後兩邊就能互連，adb 走得過去。

誰拿著什麼：
  電腦的私鑰   只在提權的那一步產生，寫進 ProgramData 底下只有系統和管理員讀得到
               的資料夾。這支程式平常也讀不到。
  手機的私鑰   要畫成 QR 圖碼，所以由程式產生，留在這個使用者自己的資料夾。

通道只通這兩個位址（AllowedIPs 是 /32），手機其他的網路流量不會經過電腦。

需要管理員權限的動作（建立、打開、移除）都是把自己用 UAC 再開一次：
    python -I bili_wireguard.py setup <手機公鑰> <埠號>
    bili-trim.exe --wireguard setup <手機公鑰> <埠號>
只用標準庫：提權跑的那一份不應該再去載入別的東西。
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

DOWNLOAD_URL = "https://www.wireguard.com/install/"

NAME = "bili-trim"                      # 通道名稱，也是服務名稱的後半段
SERVICE = "WireGuardTunnel$" + NAME
RULE = "bili-trim WireGuard"            # 防火牆規則的名稱
PC_IP, PHONE_IP = "10.213.47.1", "10.213.47.2"
PORT = 51820

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_KEY = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,60}[A-Za-z0-9])?$")

ROOT = Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "bili-trim" / "wireguard"
INFO = ROOT / "info.json"               # 公鑰和埠號，誰都能讀
CONF = ROOT / "private" / (NAME + ".conf")
LOG = ROOT / "setup.log"


class WgError(Exception):
    pass


class Cancelled(WgError):
    """使用者在 UAC 視窗按了「否」。"""


def is_tunnel(host):
    """這個 IP 是不是通道裡的手機。"""
    return host == PHONE_IP


def _tool(name):
    # 只認 Program Files 裡的：提權時不能照 PATH 去跑一個誰都能放的 wg.exe
    for var in ("ProgramFiles", "ProgramW6432"):
        base = os.environ.get(var)
        if base:
            p = Path(base) / "WireGuard" / name
            if p.is_file():
                return str(p)
    return None


def _run(args, data=None, timeout=30):
    try:
        r = subprocess.run(args, input=data, capture_output=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)
    raw = r.stdout + r.stderr
    try:
        text = raw.decode("utf-8")      # WireGuard 的工具
    except UnicodeDecodeError:          # icacls、netsh 這些照系統的舊編碼（繁中是 cp950）
        text = raw.decode("oem" if os.name == "nt" else "latin-1", "replace")
    return r.returncode, text.strip()


def new_keys():
    """一組 (私鑰, 公鑰)，用 WireGuard 自己的 wg.exe 產生。"""
    wg = _tool("wg.exe")
    if wg is None:
        raise WgError("找不到 WireGuard。")
    rc, private = _run([wg, "genkey"])
    rc2, public = _run([wg, "pubkey"], private.encode("ascii", "replace"))
    if rc or rc2 or not _KEY.match(private) or not _KEY.match(public):
        raise WgError("WireGuard 產生金鑰失敗：%s" % (public or private)[:200])
    return private, public


# --------------------------------------------------------------------------- #
# 一般權限：狀態、手機那一半的設定
# --------------------------------------------------------------------------- #

def _phone_path():
    from bili_config import local_dir   # 提權跑的時候用不到，也載入不到（-I）
    return local_dir() / "wireguard-phone.json"


def _read(path):
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def load_phone():
    return _read(_phone_path())


def save_phone(d):
    p = _phone_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=1), encoding="utf-8")


def is_up():
    """通道開著嗎：電腦有沒有通道的那個 IP（綁得上去就是有）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((PC_IP, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _installed():
    return _run(["sc.exe", "query", SERVICE], timeout=10)[0] == 0


def status(ping):
    """
    （背景執行緒）(狀態, 手機清單)，跟 bili_tailnet.status() 同一種格式。
    "missing" 沒裝 WireGuard、"new" 還沒建立設定、"off" 設定好了但通道沒開、"on"。
    ping(ip) 回傳毫秒或 None。手機沒連上過就不列（還沒掃 QR，列出來只會誤會）。
    """
    if os.name != "nt" or _tool("wireguard.exe") is None or _tool("wg.exe") is None:
        return "missing", []
    info, phone = _read(INFO), load_phone()
    if not phone.get("private") or phone.get("public") != info.get("phone") \
            or not _KEY.match(info.get("pc") or ""):
        return "new", []
    if not is_up():
        return ("off" if _installed() else "new"), []
    online = ping(PHONE_IP) is not None
    now = endpoint(info, phone)
    if online and phone.get("worked") != now:
        phone["worked"] = now           # 手機用這個位址連得到電腦
        save_phone(phone)
    if not phone.get("worked"):
        return "on", []
    return "on", [{"ip": PHONE_IP, "name": "", "online": online, "lan": None}]


def lan_ip():
    """電腦對外走的那張網卡的 IP（UDP connect 不會真的送出封包）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def parse_host(text):
    """
    「電腦的位址」那一格 -> "主機" 或 "主機:埠號"。空的就是照 lan_ip()。
    看不懂丟 ValueError。
    """
    t = (text or "").strip().replace("：", ":")
    if not t:
        return ""
    host, colon, port = t.partition(":")
    if not _HOST.match(host) or (colon and not (port.isdigit() and 0 < int(port) < 65536)):
        raise ValueError("看不懂這個位址。填 IP 或網址，像 192.168.1.10。")
    if re.match(r"^[0-9.]+$", host):
        parts = host.split(".")
        if len(parts) != 4 or any(not p or int(p) > 255 for p in parts):
            raise ValueError("IP 位址不對：%s" % host)
    return host + colon + port


def listen_port():
    """電腦這邊的通道在聽哪個 UDP 埠（手機連的可以是分享器上另一個埠）。"""
    return _read(INFO).get("port") or PORT


def endpoint(info=None, phone=None):
    """手機要連的「位址:埠號」。使用者沒指定就用電腦現在的 IP；沒有網路回空字串。"""
    info = _read(INFO) if info is None else info
    phone = load_phone() if phone is None else phone
    host = phone.get("host") or lan_ip()
    if not host:
        return ""
    return host if ":" in host else "%s:%d" % (host, info.get("port") or PORT)


def address_changed():
    """手機以前連得到，但電腦的位址已經跟那時候不一樣：要重新掃 QR 才連得回來。"""
    phone = load_phone()
    return bool(phone.get("worked")) and phone["worked"] != endpoint(phone=phone)


def phone_config():
    """
    手機的設定檔內容（畫成 QR 圖碼用），還沒建立或沒有網路回空字串。
    等號兩邊不留空白，QR 圖碼的格子才不會太密。
    """
    info, phone = _read(INFO), load_phone()
    where = endpoint(info, phone)
    if not where or not info.get("pc") or not phone.get("private"):
        return ""
    # 手機在分享器後面：每 25 秒送一次，分享器才不會把通道關掉，電腦才連得回去
    return "\n".join(["[Interface]", "PrivateKey=" + phone["private"],
                      "Address=%s/32" % PHONE_IP,
                      "[Peer]", "PublicKey=" + info["pc"],
                      "AllowedIPs=%s/32" % PC_IP,
                      "Endpoint=" + where, "PersistentKeepalive=25"])


# --------------------------------------------------------------------------- #
# 一般權限 -> 提權：把自己用 UAC 再開一次
# --------------------------------------------------------------------------- #

def _elevate(*args):
    """用管理員權限跑 main(args)，等它跑完。按「否」丟 Cancelled，失敗丟 WgError。"""
    import ctypes
    from ctypes import wintypes as W

    class Info(ctypes.Structure):
        _fields_ = [("cbSize", W.DWORD), ("fMask", W.ULONG), ("hwnd", W.HWND),
                    ("lpVerb", W.LPCWSTR), ("lpFile", W.LPCWSTR),
                    ("lpParameters", W.LPCWSTR), ("lpDirectory", W.LPCWSTR),
                    ("nShow", ctypes.c_int), ("hInstApp", W.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", W.LPCWSTR),
                    ("hkeyClass", W.HKEY), ("dwHotKey", W.DWORD),
                    ("hIcon", W.HANDLE), ("hProcess", W.HANDLE)]
    if getattr(sys, "frozen", False):
        cmd = ["--wireguard"]
    else:
        cmd = ["-I", str(Path(__file__).resolve())]
    sh = Info()
    sh.cbSize = ctypes.sizeof(Info)
    # NOCLOSEPROCESS：要拿 hProcess 來等；NOASYNC：這條執行緒沒有訊息迴圈
    sh.fMask = 0x40 | 0x100
    sh.lpVerb, sh.lpFile = "runas", sys.executable
    sh.lpParameters = subprocess.list2cmdline(cmd + list(args))
    sh.nShow = 0
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    if not shell.ShellExecuteExW(ctypes.byref(sh)):
        err = ctypes.get_last_error()
        if err == 1223:                 # ERROR_CANCELLED
            raise Cancelled("沒有取得權限，什麼都沒改。")
        raise WgError("沒辦法取得管理員權限（錯誤 %d）。" % err)
    try:
        code = W.DWORD(259)
        if kernel.WaitForSingleObject(sh.hProcess, 90000) == 0:
            kernel.GetExitCodeProcess(sh.hProcess, ctypes.byref(code))
    finally:
        kernel.CloseHandle(sh.hProcess)
    if code.value:
        why = ""
        if code.value == 1:             # main() 自己回報的失敗；逾時的話 LOG 是上次的
            try:
                why = LOG.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        raise WgError(why or "WireGuard 沒有回應，再試一次。")


def create():
    """（背景執行緒）產生兩邊的設定、打開通道。會跳一次 UAC。"""
    private, public = new_keys()
    _elevate("setup", public, str(_free_port()))
    save_phone({"private": private, "public": public,
                "host": load_phone().get("host") or ""})


def start():
    """（背景執行緒）設定好了但通道沒開：打開它。會跳一次 UAC。"""
    _elevate("start")


def remove():
    """（背景執行緒）關掉通道，把設定、金鑰和防火牆規則都清掉。會跳一次 UAC。"""
    _elevate("remove")
    try:
        _phone_path().unlink()
    except OSError:
        pass


def _free_port():
    """51820 可能被使用者自己的 WireGuard 用掉了，往後找一個空的。"""
    for port in range(PORT, PORT + 20):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(("0.0.0.0", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise WgError("UDP %d 到 %d 都被別的程式用掉了。" % (PORT, PORT + 19))


# --------------------------------------------------------------------------- #
# 提權之後跑的
# --------------------------------------------------------------------------- #

def pc_config(private, phone_public, port):
    return "\r\n".join(["[Interface]", "PrivateKey = " + private,
                        "ListenPort = %d" % port, "Address = %s/24" % PC_IP, "",
                        "[Peer]", "PublicKey = " + phone_public,
                        "AllowedIPs = %s/32" % PHONE_IP, ""])


def _wait(test, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.3)
    return test()


def _lock_folder(path, users):
    """
    資料夾只給系統和管理員（users：一般使用者可以讀）。ProgramData 底下誰都能
    先建好資料夾，所以連擁有者也改掉，不沿用別人設的權限。
    """
    path.mkdir(parents=True, exist_ok=True)
    grant = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]
    if users:
        grant.append("*S-1-5-32-545:(OI)(CI)RX")
    for args in (["/setowner", "*S-1-5-32-544"], ["/reset"],
                 ["/inheritance:r", "/grant:r"] + grant):
        rc, out = _run(["icacls.exe", str(path)] + args)
        if rc:
            raise WgError("設定資料夾權限失敗：%s" % out)


def _drop_tunnel():
    _run(["netsh.exe", "advfirewall", "firewall", "delete", "rule", "name=" + RULE])
    if _installed():
        _run([_tool("wireguard.exe") or "wireguard.exe", "/uninstalltunnelservice", NAME])
        if not _wait(lambda: not _installed(), 20):
            raise WgError("舊的通道關不掉，重新開機再試一次。")


def _do_setup(phone_public, port):
    if not _KEY.match(phone_public) or not 1024 <= port < 65536:
        raise WgError("參數不對。")
    exe = _tool("wireguard.exe")
    if exe is None:
        raise WgError("找不到 WireGuard。")
    _drop_tunnel()
    private, public = new_keys()
    _lock_folder(CONF.parent, users=False)      # 先鎖好資料夾，私鑰才寫進去
    CONF.write_bytes(pc_config(private, phone_public, port).encode("ascii"))
    try:
        # 只開這一個 UDP 埠。沒有金鑰的人敲這個埠，WireGuard 不會有任何回應
        rc, out = _run(["netsh.exe", "advfirewall", "firewall", "add", "rule",
                        "name=" + RULE, "dir=in", "action=allow", "protocol=UDP",
                        "localport=%d" % port])
        if rc:
            raise WgError("防火牆規則加不進去：%s" % out)
        rc, out = _run([exe, "/installtunnelservice", str(CONF)])
        if rc:
            raise WgError("通道建立失敗：%s" % (out or "錯誤 %d" % rc))
        if not _wait(is_up, 20):
            raise WgError("通道建立了，但是沒有打開。看一下 WireGuard 的日誌。")
    except WgError:
        _drop_tunnel()                  # 不留做到一半的東西
        CONF.unlink()
        raise
    INFO.write_text(json.dumps({"pc": public, "phone": phone_public, "port": port}),
                    encoding="utf-8")


def _do_start():
    _run(["net.exe", "start", SERVICE])
    if not _wait(is_up, 20):
        raise WgError("通道打不開。先按「移除設定」，再重新建立。")


def _do_remove():
    _drop_tunnel()
    for p in (CONF, INFO):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def main(args):
    """提權的入口。成功回 0；失敗回 1，原因寫進 LOG 給原本那個視窗讀。"""
    why = ""
    try:
        _lock_folder(ROOT, users=True)
        if len(args) == 3 and args[0] == "setup" and args[2].isdigit():
            _do_setup(args[1], int(args[2]))
        elif args == ["start"]:
            _do_start()
        elif args == ["remove"]:
            _do_remove()
        else:
            why = "參數不對。"
    except WgError as e:
        why = str(e)
    except Exception as e:
        why = "出錯了：%s" % e
    try:
        LOG.write_text(why, encoding="utf-8")
    except OSError:
        pass
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
