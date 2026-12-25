# -*- coding: utf-8 -*-
"""
bili_assemble.py — 剪好的檔案直接在手機上用原檔拼出來，不用整支推回去。

剪輯只丟掉一些 fragment，留下的每段只改 4 或 8 個位元組的時間戳（tfdt），再換掉
檔頭。所以電腦只送檔頭、改過的片段和時間戳，其餘由手機從原檔複製。2026-12 實測
（Android 15、Wi-Fi）：1.28 GB 的影片送 366 KB、約 5 秒組好；整支推要將近 3 分鐘。

新檔組在原檔旁邊，在手機上算過 md5、跟電腦剪出來的完全相同，才改名蓋過原檔。
改名是一次完成的，中途斷線原檔還是好的。組不成（手機的指令不支援、空間不夠、
md5 不符）就丟 AssembleError，由呼叫端改成整支推送。

調過音量的音軌每一格都改過，不適用，一樣要整條推。
"""

import hashlib
import os
import tempfile
from pathlib import Path

import bili_device as DEV
import bili_space as SPACE

PREFIX = ".bili-trim-"          # 手機上暫存檔的開頭；上次斷線留下的靠它認出來清掉
_STEP = 256 << 20               # 一次叫手機複製多少，進度才會動
_SPARE = 64 << 20               # 組檔時至少要多留的空間


class AssembleError(RuntimeError):
    """這個檔案沒辦法在手機上組。原檔沒有動到。"""


class Recipe(object):
    """
    新檔 = 從原檔複製的幾段 + 電腦送過去的位元組 + 時間戳的修改，檔尾補 0。
    copies / literals 是 [來源位置, 新檔位置, 長度]；patches 是 (新檔位置, 位元組)。
    plan 是 TRIM.Plan，new 和 info 是它 render() 出來的。
    """

    def __init__(self, plan, new, info):
        t = plan.t
        self.size = len(new)
        self.md5 = hashlib.md5(new).hexdigest()
        self.copies, self.literals, self.patches = [], [], []
        blob = bytearray()

        def literal(at, end):
            self.literals.append([len(blob), at, end - at])
            blob.extend(new[at:end])

        pos = info["first_frag_at"]
        literal(0, pos)
        for i, op in enumerate(plan.ops):
            if op[0] == "drop":
                continue
            if op[0] == "trim":
                size = len(t.rebuild_fragment(i, op[1])[0])
                literal(pos, pos + size)
            else:
                src, size = t.prefix_len + t.frags[i][0], t.frags[i][1]
                last = self.copies[-1] if self.copies else None
                if last and last[0] + last[2] == src and last[1] + last[2] == pos:
                    last[2] += size
                else:
                    self.copies.append([src, pos, size])
                frag = t.frag_bytes(i)
                o, w, _ = t._tfdt_of(frag)
                at = pos + o + 12
                if frag[o + 12:o + 12 + w] != new[at:at + w]:
                    self.patches.append((at, new[at:at + w]))
            pos += size
        self.body = pos
        if pos < self.size:
            literal(pos, min(pos + 8, self.size))       # free box 的開頭，後面全是 0
        self.blob = bytes(blob)
        # 給手機的 xxd -r。位元組後面一定要有兩個空格加文字欄：少了的話 Android 的
        # toybox 會讀錯下一行的位置，而且不報錯（實測）
        self.patch_text = "".join("%08x: %s  .\n" % (a, b.hex())
                                  for a, b in self.patches).encode("ascii")
        self.copied = sum(c[2] for c in self.copies)
        self.sent = len(self.blob) + len(self.patch_text)


def _dd(src, dst, skip, seek, count):
    return ("dd if=%s of=%s bs=1048576 iflag=skip_bytes,count_bytes oflag=seek_bytes "
            "conv=notrunc skip=%d seek=%d count=%d 2>/dev/null"
            % (src, dst, skip, seek, count))


def _free_bytes(dev, folder):
    out = dev.shell("df -k %s | tail -n 1" % folder, timeout=30).split()
    try:
        return int(out[-3]) * 1024
    except (IndexError, ValueError):
        raise AssembleError("讀不到手機的剩餘空間")


def build(dev, path, rec, progress=None):
    """
    把 path（手機上的原檔）換成 rec 描述的新檔。
    回傳補 0 的那段少占了多少（檔案系統不支援空洞就是 0）。
    做不成丟 AssembleError，原檔不變、暫存檔會清掉。
    """
    folder, name = path.rsplit("/", 1)
    out, blob, patch = ("%s/%s%s%s" % (folder, PREFIX, name, x)
                        for x in ("", ".blob", ".patch"))
    label = "手機組檔 %s" % name

    def tell(done):
        if progress:
            progress(done, rec.copied, label)

    try:
        dev.shell("rm -f %s/%s*" % (folder, PREFIX), timeout=60)
        if _free_bytes(dev, folder) < rec.copied + _SPARE:
            raise AssembleError("手機的空間不夠多放一份")
        with tempfile.TemporaryDirectory(prefix="bili-trim-") as tmp:
            for data, remote in ((rec.blob, blob), (rec.patch_text, patch)):
                local = Path(tmp) / os.path.basename(remote)
                local.write_bytes(data)
                dev.push_file(local, remote)
        tell(0)
        dev.shell(": > %s" % out, timeout=60)
        done = 0
        for src, at, size in rec.copies:
            for k in range(0, size, _STEP):
                n = min(_STEP, size - k)
                dev.shell(_dd(path, out, src + k, at + k, n), timeout=600)
                done += n
                tell(min(done, rec.copied - 1))
        # 一行指令不能太長，分批下
        for k in range(0, len(rec.literals), 50):
            dev.shell(" && ".join(_dd(blob, out, *c) for c in rec.literals[k:k + 50]),
                      timeout=120)
        if rec.patches:
            dev.shell("xxd -r %s 1<>%s" % (patch, out), timeout=120)
        dev.shell("truncate -s %d %s" % (rec.size, out), timeout=60)
        if dev.md5s([out]).get(out) != rec.md5:
            raise AssembleError("組出來的 md5 跟電腦剪的不同")
        # 權限跟 adb push 推上去的一樣，App 才讀得到
        dev.shell("chmod 666 %s && mv -f %s %s" % (out, out, path), timeout=60)
        tell(rec.copied)
    except DEV.AdbError as e:
        raise AssembleError(str(e))
    finally:
        try:
            dev.shell("rm -f %s %s %s" % (out, blob, patch), timeout=30)
        except DEV.AdbError:
            pass                    # 斷線了就留著，下次寫入會先清
    try:
        used = SPACE.usage(dev, [path])[path][1]
    except (DEV.AdbError, KeyError):
        return 0
    return min(max(rec.size - used, 0), rec.size - rec.body)


def install(dev, item, recipes, progress=None, log=None):
    """
    recipes 是 {相對路徑: Recipe}。回傳 (跟 push_cache 一樣的報告, 少占的位元組數)，
    報告裡只有組成功的；其他的由呼叫端照舊整支推。
    """
    log = log or (lambda s: None)
    report, saved = [], 0
    for rel, rec in recipes.items():
        name = rel.rsplit("/", 1)[-1]
        try:
            saved += build(dev, "%s/%s" % (item.device_path, rel), rec, progress)
        except AssembleError as e:
            log("%s 沒辦法在手機上組檔，改成整支推送：%s。" % (name, str(e).rstrip("。")))
            continue
        log("%s 在手機上用原檔組好，只傳了 %.0f KB。"
            % (name, max(rec.sent / 1024.0, 1)))
        report.append((rel, rec.md5, rec.md5, True))
    return report, saved
