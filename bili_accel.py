"""
電腦代下載：手機 App 下載很慢的緩存，改由電腦把同一份檔案下載好、推回手機。

做法（2026-11 在國際版 6.9.0 上實測）：

1. 使用者在 App 裡按緩存。App 立刻把這支的下載網址、大小、md5 寫進
   <cid 目錄>/<type_tag>/index.json，網址大約兩小時後過期（deadline 參數）。
   App 之後續傳會換新網址，但只放在記憶體，不會寫回 index.json（2026-12 實測：
   index.json 停在按緩存那時，App 照樣在下載）。所以網址過期時，這裡改向
   B站 網頁版的 playurl 拿新網址，只挑檔名（例如 <cid>-1-30033.m4s）跟
   index.json 一模一樣的那份 —— 同一個檔名就是同一個檔案，最後再用 md5 確認。
2. 這裡把 App 關掉（等於暫停下載），照 index.json 在電腦上下載同一份檔案，
   核對大小和 md5。
3. 刪掉手機上下載到一半的暫存檔，把檔案推成 video.m4s / audio.m4s。
4. 使用者在 App 裡按「繼續」，App 發現檔案已經在、md5 也對，直接判定完成。

App 只沿用「跟伺服器那份一模一樣」的檔案：它下載前會比 md5，下載後也會再驗。
所以這裡只能下載 index.json 指定的那份，不能拿別的來源（例如電腦版客戶端的
緩存，那是另一種編碼）代替。

整個過程沒有離開 App 的緩存：電腦上的檔案推完就刪，不另存。
"""

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import bili_device as DEV
import bili_env as ENV

# App 自己下載用的 User-Agent。CDN 對這個網址不看 Cookie，看簽名參數。
USER_AGENT = "Bilibili Freedoooooom/MarkII"

# 網址剩不到這麼多秒就換新的：下載到一半過期只會白跑。
MIN_URL_LIFE = 120

# 網址過期時向這裡拿新的（一般投稿影片；不用登入）。
PLAYURL_API = "https://api.bilibili.com/x/player/playurl"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
WEB_REFERER = "https://www.bilibili.com/"

STREAM_NAMES = {"video": "video.m4s", "audio": "audio.m4s"}


class AccelError(RuntimeError):
    pass


class Stream(object):
    """index.json 裡的一條串流（視訊或音訊）。"""

    def __init__(self, kind, raw):
        self.kind = kind
        self.name = STREAM_NAMES[kind]
        self.id = raw.get("id")
        urls = [raw.get("base_url") or ""] + list(raw.get("backup_url") or [])
        self.urls = [u for u in urls if u]
        self.size = int(raw.get("size") or 0)
        self.md5 = (raw.get("md5") or "").lower()
        # 從網頁版拿的新網址才有：有些鏡像不帶 Referer 會回 403
        self.referer = None
        # 網址路徑的檔名，例如 <cid>-1-30033.m4s；網址換了它也不會變
        self.file_name = _url_file(self.urls[0]) if self.urls else ""

    @property
    def deadline(self):
        """網址最早什麼時候過期（unix 秒）；看不出來就 None。"""
        best = None
        for u in self.urls:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
            for key in ("deadline", "e_deadline"):
                v = (q.get(key) or [""])[0]
                if v.isdigit():
                    best = int(v) if best is None else max(best, int(v))
        return best

    def __repr__(self):
        return "<Stream %s id=%s %d bytes>" % (self.kind, self.id, self.size)


# --------------------------------------------------------------------------- #
# 哪些可以代下載
# --------------------------------------------------------------------------- #

def is_pending(item):
    """這支是不是還沒下載完、而且是我們處理得了的 DASH 緩存。"""
    if item.is_completed:
        return False
    if not item.quality_dir:
        return False
    if item.media_type not in (None, 2):
        return False
    return True


def pending_items(items):
    return [it for it in items if is_pending(it)]


def parse_index(text):
    """index.json 的文字 → [Stream, ...]（視訊在前）。"""
    try:
        data = json.loads(text)
    except ValueError:
        raise AccelError("index.json 不是合法的 JSON —— App 可能還沒寫完，"
                         "在 App 裡按一下繼續、等幾秒再暫停。")
    out = []
    for kind in ("video", "audio"):
        rows = data.get(kind) or []
        if rows:
            out.append(Stream(kind, rows[0]))
    if not out or out[0].kind != "video":
        raise AccelError("index.json 裡沒有視訊串流（可能是舊版 FLV 格式，不支援）。")
    for s in out:
        if not s.urls:
            raise AccelError("index.json 的 %s 沒有下載網址。" % s.kind)
        if s.size <= 0:
            raise AccelError("index.json 的 %s 沒有檔案大小。" % s.kind)
        if not re.fullmatch(r"[0-9a-f]{32}", s.md5):
            raise AccelError("index.json 的 %s 沒有 md5，沒辦法確認下載的檔案"
                             "跟 App 要的一樣。" % s.kind)
    return out


def read_streams(device, item):
    text = device.shell("cat %s/index.json" % item.quality_path, timeout=60)
    if not text.strip() or "No such file" in text:
        raise AccelError("手機上還沒有 index.json —— 在 App 裡按緩存，"
                         "等它開始下載再回來。")
    return parse_index(text)


def _url_file(url):
    return urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]


def url_life(streams, now=None):
    """網址還剩幾秒過期（看不出來就 None）。"""
    now = time.time() if now is None else now
    ds = [s.deadline for s in streams if s.deadline]
    return None if not ds else min(ds) - now


def fetch_playurl(item, timeout=20):
    """向 B站 網頁版要這支的 DASH 串流清單（dash 那一層的 dict）。"""
    if item.entry.get("ep") or item.entry.get("season_id"):
        raise AccelError("番劇的網址電腦還拿不到新的，這支只能讓 App 自己下載完。")
    q = {"cid": item.cid, "qn": item.entry.get("video_quality") or 127,
         "fnval": 4048, "fourk": 1}
    if item.bvid:
        q["bvid"] = item.bvid
    elif item.avid:
        q["avid"] = item.avid
    else:
        raise AccelError("entry.json 裡沒有影片編號，拿不到新網址。")
    req = urllib.request.Request(
        PLAYURL_API + "?" + urllib.parse.urlencode(q),
        headers={"User-Agent": WEB_UA, "Referer": WEB_REFERER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise AccelError("跟 B站 拿新網址失敗：%s" % e)
    if data.get("code") != 0:
        raise AccelError("B站 不給新網址：%s（代碼 %s）"
                         % (data.get("message") or "沒有說明", data.get("code")))
    dash = (data.get("data") or {}).get("dash")
    if not dash:
        raise AccelError("B站 回的不是 DASH 格式，拿不到同一份檔案。")
    return dash


def refresh_urls(item, streams):
    """把過期的網址換成新的；只認檔名跟 index.json 一樣的那份。"""
    dash = fetch_playurl(item)
    rows = list(dash.get("video") or []) + list(dash.get("audio") or [])
    rows += list((dash.get("dolby") or {}).get("audio") or [])
    flac = (dash.get("flac") or {}).get("audio")
    if flac:
        rows.append(flac)
    fresh = {}
    for row in rows:
        urls = [row.get("base_url") or row.get("baseUrl") or ""] \
            + list(row.get("backup_url") or row.get("backupUrl") or [])
        urls = [u for u in urls if u]
        if urls:
            fresh.setdefault(_url_file(urls[0]), urls)
    for s in streams:
        urls = fresh.get(s.file_name)
        if not urls:
            raise AccelError(
                "下載網址已經過期，B站 給電腦的新網址裡沒有同一份%s檔案（%s）。"
                "大會員或要登入才能看的畫質電腦拿不到，這支只能讓 App 自己下載完。"
                % ("視訊" if s.kind == "video" else "音訊", s.file_name))
        s.urls = urls
        s.referer = WEB_REFERER


# --------------------------------------------------------------------------- #
# 下載
# --------------------------------------------------------------------------- #

def file_md5(path, progress=None):
    h = hashlib.md5()
    total = os.path.getsize(str(path)) or 1
    done = 0
    with open(str(path), "rb") as f:
        while True:
            b = f.read(4 << 20)
            if not b:
                break
            h.update(b)
            done += len(b)
            if progress:
                progress(done, total)
    return h.hexdigest()


_SIZE = re.compile(r"\[#\w+\s+([\d.]+)([KMG]i)?B/([\d.]+)([KMG]i)?B")
_UNIT = {None: 1, "Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30}


def _aria2_download(exe, stream, dest, progress):
    """用 aria2 多連線下載。網址都給它，它會把備用網址當鏡像一起用。"""
    cmd = [str(exe), "-x", "16", "-s", "16", "-k", "1M",
           "--file-allocation=none", "--allow-overwrite=true",
           "--auto-file-renaming=false", "--continue=false",
           "--max-tries=5", "--retry-wait=2",
           "--summary-interval=1", "--console-log-level=warn",
           "--download-result=hide", "--enable-color=false",
           "-U", USER_AGENT, "-d", str(dest.parent), "-o", dest.name] \
        + stream.urls
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            creationflags=DEV._NO_WINDOW)
    tail = []
    for raw in iter(proc.stdout.readline, b""):
        line = raw.decode("utf-8", "replace").strip()
        if line:
            tail.append(line)
            del tail[:-8]
        m = _SIZE.search(line)
        if m and progress:
            done = float(m.group(1)) * _UNIT[m.group(2)]
            progress(min(int(done), stream.size), stream.size)
    proc.wait()
    if proc.returncode:
        raise AccelError("aria2 下載 %s 失敗（代碼 %d）：\n  %s"
                         % (stream.name, proc.returncode, "\n  ".join(tail)))


def _open(url, start, end, referer=None, timeout=30):
    headers = {"User-Agent": USER_AGENT, "Range": "bytes=%d-%d" % (start, end)}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _py_download(stream, dest, progress, threads=8, piece=8 << 20):
    """標準庫分段平行下載：沒有 aria2 時的備案，也用在網頁版的網址。"""
    size = stream.size
    with open(str(dest), "wb") as f:
        f.truncate(size)
    pieces = [(a, min(a + piece, size) - 1) for a in range(0, size, piece)]
    lock = threading.Lock()
    state = {"done": 0, "next": 0, "error": None}

    def take():
        with lock:
            if state["error"] is not None or state["next"] >= len(pieces):
                return None
            p = pieces[state["next"]]
            state["next"] += 1
            return p

    def worker():
        with open(str(dest), "r+b") as out:
            while True:
                p = take()
                if p is None:
                    return
                start, end = p
                last = None
                for attempt in range(6):
                    url = stream.urls[attempt % len(stream.urls)]
                    pos = start
                    try:
                        with _open(url, pos, end, stream.referer) as r:
                            if r.status != 206:
                                raise AccelError("伺服器不支援分段下載（HTTP %d）"
                                                 % r.status)
                            out.seek(pos)
                            while pos <= end:
                                b = r.read(min(1 << 18, end - pos + 1))
                                if not b:
                                    break
                                out.write(b)
                                pos += len(b)
                                with lock:
                                    state["done"] += len(b)
                        if pos > end:
                            break
                        last = AccelError("連線中斷（%d / %d）" % (pos - start,
                                                                  end - start + 1))
                    except (urllib.error.URLError, OSError, AccelError) as e:
                        last = e
                    with lock:
                        state["done"] -= pos - start   # 這段重來
                    time.sleep(1.5 * (attempt + 1))
                else:
                    with lock:
                        state["error"] = AccelError(
                            "下載 %s 的 %d-%d 失敗：%s"
                            % (stream.name, start, end, last))
                    return

    ts = [threading.Thread(target=worker, daemon=True)
          for _ in range(min(threads, len(pieces)))]
    for t in ts:
        t.start()
    while any(t.is_alive() for t in ts):
        if progress:
            progress(state["done"], size)
        time.sleep(0.3)
    if state["error"] is not None:
        raise state["error"]


def download(stream, dest, progress=None, log=None):
    """下載一條串流到 dest，核對大小和 md5。回傳下載花的秒數。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if part.exists():
        part.unlink()
    exe = ENV.find("aria2c")
    t0 = time.time()
    if stream.referer:
        # 網頁版的網址：有的鏡像不帶 Range 就拒絕、有的一次超過 32 MB 就拒絕，
        # aria2 第一個請求不帶 Range，所以用內建的（每段 8 MB，都帶 Range）
        _py_download(stream, part, progress, threads=16)
    elif exe is not None:
        _aria2_download(exe, stream, part, progress)
    else:
        if log:
            log("    沒有 aria2，用內建的下載器（8 條連線）。")
        _py_download(stream, part, progress)
    took = time.time() - t0
    got = part.stat().st_size if part.exists() else 0
    if progress:
        progress(min(got, stream.size), stream.size)
    if got != stream.size:
        if part.exists():
            part.unlink()
        raise AccelError("%s 下載不完整：應該 %d bytes，拿到 %d。"
                         % (stream.name, stream.size, got))
    md5 = file_md5(part)
    if md5 != stream.md5:
        part.unlink()
        raise AccelError("%s 的 md5 跟 App 記的不一樣（%s ≠ %s），不推過去。"
                         % (stream.name, md5, stream.md5))
    if dest.exists():
        dest.unlink()
    part.replace(dest)
    return took


# --------------------------------------------------------------------------- #
# 整支影片
# --------------------------------------------------------------------------- #

def _check_path(item):
    """只動 B站 緩存目錄底下這支影片的畫質目錄，路徑不對就不做。"""
    q = item.quality_path
    root = (item.root.path if item.root else "").rstrip("/")
    if not root or not q.startswith(root + "/") or " " in q or ".." in q:
        raise AccelError("這支的路徑看起來不對，不動它：%s" % q)
    return q


def device_leftovers(device, qdir):
    """畫質目錄裡 App 下載到一半留下的暫存檔（video.m4s.temp 之類）。"""
    out = device.shell("ls %s" % qdir, timeout=30)
    names = []
    for name in out.split():
        for base in STREAM_NAMES.values():
            if name.startswith(base + ".") and "/" not in name:
                names.append(name)
    return names


class Fetched(object):
    """電腦上已經下載好、核對過 md5，還沒推回手機的一支。"""

    def __init__(self, item, streams, local_dir, download_s):
        self.item = item
        self.streams = streams
        self.local_dir = local_dir
        self.download_s = download_s
        self.total = sum(s.size for s in streams)


def discard(job_or_dir, streams=None):
    """刪掉電腦上暫放的檔案（推完、失敗或取消都要刪）。"""
    if isinstance(job_or_dir, Fetched):
        local_dir, streams = job_or_dir.local_dir, job_or_dir.streams
    else:
        local_dir = job_or_dir
    for s in streams or ():
        for p in (local_dir / s.name, local_dir / (s.name + ".part")):
            try:
                p.unlink()
            except OSError:
                pass
    try:
        local_dir.rmdir()
    except OSError:
        pass


def fetch(device, item, work_dir, progress=None, log=None):
    """
    代下載的前半段：在電腦上把這支的檔案下載好、核對 md5，回傳 Fetched。
    會先關掉 App，手機才不會跟電腦搶著下載。失敗就把電腦上的檔案刪掉再丟錯。
    progress(done, total, label)；log(text)。
    """
    log = log or (lambda s: None)
    _check_path(item)

    streams = read_streams(device, item)
    left = url_life(streams)
    if left is not None and left < MIN_URL_LIFE:
        log("  手機記的下載網址已經過期，改向 B站 拿同一份檔案的新網址。")
        refresh_urls(item, streams)
        left = url_life(streams)
    total = sum(s.size for s in streams)
    log("  要下載：%s" % "、".join(
        "%s %s" % ("視訊" if s.kind == "video" else "音訊", _fmt(s.size))
        for s in streams))
    if left is not None:
        log("  下載網址還有 %d 分鐘過期。" % (left // 60))

    # 先關 App：手機就不會跟電腦搶著下載，也不會再寫暫存檔
    device.force_stop(item.root.package)
    log("  已經關掉 B站 App（等於暫停手機上的下載）。")

    local_dir = Path(work_dir) / ("accel_%s" % item.cid)
    done_before = 0
    dl_s = 0.0
    try:
        for s in streams:
            def sub(done, _t, start=done_before, s=s):
                if progress:
                    progress(start + done, total, "電腦下載 %s" % s.name)

            took = download(s, local_dir / s.name, progress=sub, log=log)
            dl_s += took
            done_before += s.size
            log("  %s 下載完（%.0f 秒，%s/s），md5 核對相符。"
                % (s.name, took, _fmt(s.size / max(took, 0.1))))
    except BaseException:
        discard(local_dir, streams)
        raise
    return Fetched(item, streams, local_dir, dl_s)


# 推完核對 md5 不符時重推幾次（使用者中途打開了 App，App 把檔案動過）
PUSH_TRIES = 3


def app_running(device, package):
    """
    手機上的 B站 有沒有在跑。App 一打開就會自己接著下載沒下載完的緩存
    （下載在 <package>:download 這個行程），代下載期間它開著就會跟電腦搶。
    """
    out = device.shell("ps -A -o NAME", timeout=30)
    return any(line.strip() == package or line.strip().startswith(package + ":")
               for line in out.splitlines())


def _clear_leftovers(device, qdir, log):
    junk = device_leftovers(device, qdir)
    if junk:
        device.shell("rm -f %s" % " ".join(
            "%s/%s" % (qdir, n) for n in junk), timeout=60)
        log("  刪掉手機上下載到一半的暫存檔：%s" % "、".join(junk))


def install(device, job, progress=None, log=None):
    """
    代下載的後半段：把 fetch 下載好的檔案推回手機、在手機上核對 md5。
    md5 不符（多半是推的時候 App 被打開、動了檔案）就關 App、清暫存、重推。
    不管成功失敗，電腦上的檔案最後都會刪掉。
    回傳 {"bytes": 總位元組, "download_s": 秒, "push_s": 秒}。
    """
    log = log or (lambda s: None)
    item, streams, total = job.item, job.streams, job.total
    package = item.root.package
    try:
        qdir = _check_path(item)
        todo = list(streams)
        t0 = time.time()
        for attempt in range(1, PUSH_TRIES + 1):
            # 下載期間使用者可能又打開了 App：推之前再關一次
            device.force_stop(package)
            _clear_leftovers(device, qdir, log)

            size = sum(s.size for s in todo)
            pushed = 0
            for s in todo:
                def sub(done, _t, _label, start=pushed, s=s):
                    if progress:
                        progress(start + done, size, "推到手機 %s" % s.name)

                device.push_file(job.local_dir / s.name,
                                 "%s/%s" % (qdir, s.name),
                                 progress=sub, label=s.name)
                pushed += s.size
            remote = ["%s/%s" % (qdir, s.name) for s in todo]
            device.shell("chmod 666 %s" % " ".join(remote), timeout=30)

            if progress:
                progress(size, size, "在手機上核對 md5")
            got = device.md5s(remote)
            bad = [s for s, r in zip(todo, remote) if got.get(r) != s.md5]
            if not bad:
                break
            names = "、".join(s.name for s in bad)
            if attempt == PUSH_TRIES:
                raise AccelError("推了 %d 次，手機上的 %s md5 還是不符。代下載期間 "
                                 "B站 一直被打開的話會這樣：先別開它，再代下載一次。"
                                 % (PUSH_TRIES, names))
            opened = app_running(device, package)
            log("  手機上的 %s md5 不符%s，重新推一次。"
                % (names, "（B站 被打開了，動到了檔案）" if opened else ""))
            todo = bad
        push_s = time.time() - t0
        log("  推到手機（%.0f 秒），手機上重算 md5 也相符。" % push_s)
    finally:
        discard(job)
    return {"bytes": total, "download_s": job.download_s, "push_s": push_s}


def accelerate(device, item, work_dir, progress=None, log=None):
    """幫一支沒下載完的緩存把檔案下載好、推回手機（fetch 接 install）。"""
    job = fetch(device, item, work_dir, progress=progress, log=log)
    return install(device, job, progress=progress, log=log)


# 離線緩存頁。網址路由（bilibili://offline/cache/...）只在 App 內部用，從外面
# 開會 unable to resolve；直接開這個 Activity 可以（2026-12 國際版實測，
# 會落在「離線緩存」頁，上面是正在緩存、下面是已緩存）。
OFFLINE_ACTIVITY = "tv.danmaku.bili.ui.videodownload.VideoDownloadListActivity"


def open_app(device, package):
    """
    把 App 打開到離線緩存頁，讓使用者看到代下載好的影片。
    開不了（App 改版換了名字之類）就開主畫面。回傳 True 表示開的是離線緩存頁。

    一定要先完全關掉：App 的下載行程（<package>:download）可能還留著推檔案
    之前的狀態，直接開的話它不會重讀，代下載好的那幾支不會變成「已緩存」
    （2026-12 實測：關掉再開才會判定完成）。
    """
    device.force_stop(package)
    try:
        out = device.shell("am start -n %s/%s" % (package, OFFLINE_ACTIVITY),
                           timeout=30)
        if "Error" not in out and "Exception" not in out:
            return True
    except DEV.AdbError:
        pass
    device.shell("monkey -p %s -c android.intent.category.LAUNCHER 1"
                 % package, timeout=30)
    return False


def _fmt(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1024.0
