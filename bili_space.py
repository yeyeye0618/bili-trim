# -*- coding: utf-8 -*-
"""
bili_space.py — 剪過的影片在手機上省空間。

B站 App 不接受變小的檔案，所以剪完會在檔尾補一塊全是 0 的 free box，把大小
補回原值（見 bili_trim.py）。但「檔案大小」和「實際占用」是兩回事：把那段 0
截掉、再把長度拉回原值，檔案系統只會記一個空洞（稀疏檔），不占空間，讀出來
仍然是 0。大小和 md5 都不變，App 分不出來。

2026-12 實測（Android 15、f2fs、國際版 6.9.0）：1.42 GiB 的影片
變成占用 0.42 GiB，可用空間增加的量一致，播放、拖進度、重開 App 都正常。

空洞不會跟著複製走：重新推一次檔案就會被填滿，所以每次寫回手機之後都要再做。
檔案系統不支援空洞時（例如 exFAT 的記憶卡）只是省不到，檔案內容不會變。
"""

import struct

import bili_trim as TRIM

# 檔案系統自己的索引也算在占用裡（f2fs 大約千分之一），差距要超過這個才算「可以省」
_MIN_GAIN = 64 * 1024


class SpaceError(RuntimeError):
    """檔案停在變短的狀態，而且補不回來。App 會卡在「正在緩衝」，一定要讓人知道。"""


def media_paths(item):
    return ["%s/%s/%s" % (item.device_path, item.quality_dir, n)
            for n in ("video.m4s", "audio.m4s")]


def usage(dev, paths, chunk=40):
    """{路徑: (檔案大小, 實際占用)}，讀不到的不會出現在結果裡。"""
    got = {}
    for i in range(0, len(paths), chunk):
        # 有檔案不存在時 stat 會回傳錯誤碼，其他檔案的結果還是要拿
        out = dev.shell("stat -c '%s %b %n' " + " ".join(paths[i:i + chunk])
                        + " 2>/dev/null; true", timeout=60)
        for line in out.splitlines():
            p = line.split(None, 2)
            if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
                got[p[2].strip()] = (int(p[0]), int(p[1]) * 512)
    return got


def fill_usage(dev, items):
    """把每支影片在手機上的實際占用記到 item.used_bytes（讀不到就是 None）。"""
    got = usage(dev, [p for it in items for p in media_paths(it)])
    for it in items:
        rows = [got[p] for p in media_paths(it) if p in got]
        it.used_bytes = sum(r[1] for r in rows) if len(rows) == 2 else None


def _check(dev, path, size, used):
    """
    回傳 (cut, full, gain)：從 cut 開始全是補的 0、檔案應該有 full 這麼長、
    大約能省 gain。不是剪過的檔案就回傳 None。
    """
    head = dev.head_bytes(path)
    try:
        info = TRIM.inspect_head(head, size)
    except (RuntimeError, struct.error, IndexError):
        return None                          # 看不懂的檔案不碰
    if not info["trimmed"] or info["tail"] < 8:
        return None
    at = size - info["tail"]
    raw = dev.shell("tail -c +%d %s | head -c 8 | od -An -v -tx1"
                    % (at + 1, path), timeout=60)
    try:
        box = bytes.fromhex("".join(raw.split()))
    except ValueError:
        return None
    if len(box) != 8 or box[4:] != b"free":
        return None
    full = at + int.from_bytes(box[:4], "big")
    cut = at + 8
    # full > size：上次截到一半斷線，檔案停在變短的狀態，要補回去
    if full < cut or full < size or (full > size and size != cut):
        return None
    gain = min(max(used - cut, 0), size - cut)
    if gain < _MIN_GAIN + cut // 500:
        gain = 0
    return cut, full, gain


def plan(dev, item):
    """[(路徑, cut, full, gain)]：這支有哪些檔案可以省、或需要補回長度。"""
    paths = media_paths(item)
    got = usage(dev, paths)
    out = []
    for p in paths:
        if p not in got:
            continue
        r = _check(dev, p, *got[p])
        if r and (r[2] or r[1] != got[p][0]):
            out.append((p,) + r)
    return out


def _set_length(dev, path, cut, full):
    """截到 cut 再拉回 full。無論中間出什麼事，都要確認最後的長度是 full。"""
    last = None
    try:
        dev.shell("trap '' HUP; truncate -c -s %d %s; truncate -c -s %d %s"
                  % (cut, path, full, path), timeout=300)
    except RuntimeError as e:
        last = e
    for _ in range(3):
        try:
            now = dev.sizes([path]).get(path)
            if now == full:
                return
            if now is not None:
                dev.shell("truncate -c -s %d %s" % (full, path), timeout=300)
        except RuntimeError as e:
            last = e
    raise SpaceError(
        "省空間做到一半中斷了，手機上的 %s 可能變短，App 會卡在「正在緩衝」。"
        "重新連上手機之後，對這支再按一次「省空間」就會補回來；"
        "還是不行就用「還原備份」。%s"
        % (path.rsplit("/", 1)[-1], "（%s）" % last if last else ""))


def free(dev, item, known=()):
    """
    釋放這支影片尾端補的 0，回傳實際省下的位元組數。B站 App 要先關掉。
    known 是剛推上去、md5 核對過的檔名：尾端一定是 0，不用再讀一遍。
    """
    rows = plan(dev, item)
    if not rows:
        return 0
    paths = [r[0] for r in rows]
    before = usage(dev, paths)
    for path, cut, full, _ in rows:
        size = before[path][0]
        if size > cut and path.rsplit("/", 1)[-1] not in known:
            left = dev.shell("tail -c +%d %s | tr -d '\\000' | wc -c"
                             % (cut + 1, path), timeout=900).strip()
            if left != "0":              # 補的不是 0，截掉就會改到內容
                continue
        _set_length(dev, path, cut, full)
    after = usage(dev, paths)
    return max(sum(before[p][1] - after[p][1] for p in paths if p in after), 0)
