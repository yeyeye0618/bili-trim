# -*- coding: utf-8 -*-
"""
device_assemble.py — 測試：剪輯結果能不能直接在手機上用原檔拼出來，要多久。

電腦只送兩個小檔（新的檔頭與改過的片段、每段時間戳的修改），其餘位元組由手機
從原檔複製。拼好的檔案跟現在 bili_trim.py 剪出來的結果比 MD5。

原緩存只讀不寫：新檔都放在手機的 /sdcard/bili-trim-test，測完只刪自己建的檔案。
前後各算一次原檔的 MD5 和大小、修改時間，證明沒被動到。

用法（在專案根目錄）
----
  python experiments/device_assemble.py --local             # 不用手機，在電腦上模擬
  python experiments/device_assemble.py --list              # 列出可以測的影片
  python experiments/device_assemble.py                     # 測最小的一支
  python experiments/device_assemble.py --cid <cid>   # 指定影片
  python experiments/device_assemble.py --compare-push      # 另外量整支推送當對照
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bili_device as DEV  # noqa: E402
import bili_trim as TRIM  # noqa: E402

STAGE = ROOT / "bili_gui_stage"
TEST_DIR = "/sdcard/bili-trim-test"
# 第一刀靠近片頭：後面每一段的時間戳都要改，是最花時間的情況
CUTS = ((0.02, 0.03), (0.50, 0.52))


# --------------------------------------------------------------------------- #
# 配方：新檔 = 一串「從原檔複製」和「電腦送來的位元組」，最後補時間戳和長度
# --------------------------------------------------------------------------- #

class Recipe(object):
    """copies / literals 是 (來源位置, 新檔位置, 長度)；patches 是 (新檔位置, 位元組)。"""

    def __init__(self, plan, new):
        t = plan.t
        self.size = len(new)
        self.md5 = hashlib.md5(new).hexdigest()
        self.copies, self.literals, self.patches = [], [], []
        blob = bytearray()

        def literal(at, data):
            self.literals.append((len(blob), at, len(data)))
            blob.extend(data)

        pos = t.prefix_len + t.sidx_end + t.first_offset
        first = True
        for i, op in enumerate(plan.ops):
            if op[0] == "drop":
                continue
            if op[0] == "trim":
                size = len(t.rebuild_fragment(i, op[1])[0])
                if first:
                    literal(0, new[:pos])
                literal(pos, new[pos:pos + size])
            else:
                src, size = t.prefix_len + t.frags[i][0], t.frags[i][1]
                if first:
                    literal(0, new[:pos])
                if self.copies and sum(self.copies[-1][::2]) == src \
                        and self.copies[-1][1] + self.copies[-1][2] == pos:
                    self.copies[-1][2] += size
                else:
                    self.copies.append([src, pos, size])
                frag = t.frag_bytes(i)
                o, w, _ = t._tfdt_of(frag)
                a = pos + o + 12
                if frag[o + 12:o + 12 + w] != new[a:a + w]:
                    self.patches.append((a, new[a:a + w]))
            first = False
            pos += size
        # 尾端：free box 的開頭 8 個位元組照抄，後面全是 0，交給 truncate 拉長
        if pos < self.size:
            literal(pos, new[pos:pos + 8])
            if new[pos + 8:].count(0) != self.size - pos - 8:
                raise RuntimeError("檔尾補的不是 0")
        self.blob = bytes(blob)
        # xxd -r 的格式：位置（十六進位）: 位元組，後面一定要有兩個空格加文字欄。
        # 少了的話 Android 的 toybox 會讀錯下一行的位置，而且不報錯（實測）
        self.patch_text = "".join("%08x: %s  .\n" % (a, b.hex(" ", 2))
                                  for a, b in self.patches)


def dd(src, dst, skip, seek, count):
    return ("dd if=%s of=%s bs=1048576 iflag=skip_bytes,count_bytes "
            "oflag=seek_bytes conv=notrunc skip=%d seek=%d count=%d 2>/dev/null"
            % (src, dst, skip, seek, count))


# --------------------------------------------------------------------------- #
# 手機，或在電腦上模擬的手機（同一組指令交給 bash 跑）
# --------------------------------------------------------------------------- #

class Phone(object):
    def __init__(self, dev):
        self.dev, self.dir = dev, TEST_DIR

    def shell(self, cmd, timeout=900):
        return self.dev.shell(cmd, timeout=timeout)

    def push(self, local, remote):
        self.dev.push_file(local, remote)


class Fake(object):
    def __init__(self, folder):
        self.dir = Path(folder).as_posix()
        self.bash = next((p for p in (r"C:\Program Files\Git\bin\bash.exe",
                                      shutil.which("bash")) if p and os.path.exists(p)), None)
        if not self.bash:
            raise SystemExit("模擬模式需要 bash（Git for Windows 附的就可以）。")

    def shell(self, cmd, timeout=900):
        r = subprocess.run([self.bash, "-c", cmd], capture_output=True, timeout=timeout)
        if r.returncode:
            raise RuntimeError("指令失敗：%s\n%s" % (cmd[:200], r.stderr.decode("utf-8", "replace")))
        return r.stdout.decode("utf-8", "replace")

    def push(self, local, remote):
        shutil.copyfile(local, remote)


def fingerprint(ph, path):
    """(MD5, 大小, 修改時間)"""
    return (ph.shell("md5sum " + path).split()[0].lstrip("\\").lower(),
            ph.shell("stat -c '%s %Y' " + path).strip())


class Clock(object):
    def __init__(self):
        self.rows = []

    def __call__(self, name, fn):
        t = time.perf_counter()
        r = fn()
        self.rows.append((name, time.perf_counter() - t))
        print("    %-26s %7.2f 秒" % self.rows[-1], flush=True)
        return r


# --------------------------------------------------------------------------- #

def build(folder):
    """照現在的程式剪一次（不寫任何檔案），回傳 [(檔名, 配方)]。"""
    q = next(p.parent for p in folder.glob("*/video.m4s"))
    vt, at = TRIM.Track(q / "video.m4s"), TRIM.Track(q / "audio.m4s")
    bounds, total = vt.boundaries(), vt.duration_s()
    if isinstance(bounds, tuple):
        bounds = bounds[0]
    near = lambda x: min(bounds, key=lambda b: abs(b - x))      # noqa: E731
    cuts = [(near(a * total), near(b * total)) for a, b in CUTS]
    cuts = [(a, b) for a, b in cuts if b > a]
    if not cuts:
        raise SystemExit("影片太短，切不出測試區間。")
    out = []
    for name, t in (("video.m4s", vt), ("audio.m4s", at)):
        plan = TRIM.Plan(t, name)
        units = [(int(round(a * t.timescale)), int(round(b * t.timescale))) for a, b in cuts]
        (plan.cut_aligned if t is vt else plan.cut_exact)(units)
        new, _ = plan.render(t.total + t.prefix_len)
        out.append((name, Recipe(plan, new)))
        del new
    return q, cuts, out


def assemble(ph, src, name, rec, tmp, made):
    clock = Clock()
    out, blob, patch = ("%s/%s%s" % (ph.dir, name, x) for x in ("", ".blob", ".patch"))
    lb, lp = Path(tmp) / (name + ".b"), Path(tmp) / (name + ".p")
    lb.write_bytes(rec.blob)
    lp.write_bytes(rec.patch_text.encode("ascii"))
    made += [out, blob, patch]

    clock("送修改內容", lambda: (ph.push(lb, blob), ph.push(lp, patch)))
    clock("複製保留的片段", lambda: ph.shell(
        " && ".join([": > " + out] + [dd(src, out, *c) for c in rec.copies])))
    clock("放入檔頭和改過的片段", lambda: ph.shell(
        " && ".join(dd(blob, out, *c) for c in rec.literals)))
    if rec.patches:
        clock("改時間戳（%d 處）" % len(rec.patches), lambda: ph.shell(
            "xxd -r %s 1<>%s" % (patch, out)))
    clock("補回原本大小", lambda: ph.shell("truncate -s %d %s" % (rec.size, out)))
    clock("寫進儲存空間（sync）", lambda: ph.shell("sync"))
    work = sum(s for _, s in clock.rows)
    got = clock("在手機上算 MD5", lambda: fingerprint(ph, out))
    ok = got[0] == rec.md5 and got[1].split()[0] == str(rec.size)
    print("    組檔合計 %.2f 秒，送出 %.1f KB；MD5 %s" % (
        work, (len(rec.blob) + len(rec.patch_text)) / 1024.0,
        "相符" if ok else "不符！要 %s 得到 %s" % (rec.md5, got[0])))
    return ok, work


def run(ph, folder, src_dir, compare):
    q, cuts, recs = build(folder)
    print("剪掉：%s" % "、".join("%.1f–%.1f 秒" % c for c in cuts))
    need = sum(r.size for _, r in recs) + (max(r.size for _, r in recs) if compare else 0)
    srcs = {n: "%s/%s" % (src_dir, n) for n, _ in recs}
    ph.shell("[ ! -e %s ] || [ -z \"$(ls -A %s)\" ]" % (ph.dir, ph.dir))   # 不碰別人的東西
    ph.shell("mkdir -p %s" % ph.dir)
    free = int(ph.shell("df -k %s | tail -n 1" % ph.dir).split()[-3]) * 1024
    if free < need + (512 << 20):
        raise SystemExit("手機空間不夠：要 %s，剩 %s。" % (TRIM.human(need), TRIM.human(free)))

    print("記錄原緩存的 MD5…", flush=True)
    before = {n: fingerprint(ph, p) for n, p in srcs.items()}
    for n, p in srcs.items():
        if before[n][0] != TRIM.md5_file(q / n):
            raise SystemExit("%s：電腦上的暫存跟手機上不同，先用程式重新載入這支。" % n)

    made, good, total = [ph.dir + "/.nomedia"], True, 0.0
    try:
        ph.shell(": > %s/.nomedia" % ph.dir)
        with tempfile.TemporaryDirectory() as tmp:
            for n, rec in recs:
                print("  %s（%s，複製 %d 段）" % (n, TRIM.human(rec.size), len(rec.copies)))
                ok, sec = assemble(ph, srcs[n], n, rec, tmp, made)
                good, total = good and ok, total + sec
        print("影片加音軌，組檔共 %.2f 秒" % total)
        if compare:
            made.append(ph.dir + "/push.bin")
            print("  對照：整支推送")
            clock = Clock()
            for n, _ in recs:
                clock("推送 " + n, lambda n=n: ph.push(q / n, made[-1]))
                clock("sync", lambda: ph.shell("sync"))
            print("整支推送共 %.2f 秒" % sum(s for _, s in clock.rows))
    finally:
        ph.shell("rm -f %s; rmdir %s" % (" ".join(made), ph.dir))
        same = all(fingerprint(ph, p) == before[n] for n, p in srcs.items())
        print("測試檔已刪除；原緩存%s" % ("沒有變動" if same else "跟測試前不同！"))
    return good and same


def main():
    ap = argparse.ArgumentParser(description="測試在手機上組出剪好的檔案")
    ap.add_argument("--local", action="store_true", help="不用手機，在電腦上模擬")
    ap.add_argument("--list", action="store_true", help="只列出可以測的影片")
    ap.add_argument("--cid", help="影片的 cid；不給就測最小的一支")
    ap.add_argument("--compare-push", action="store_true", help="另外量整支推送的時間")
    a = ap.parse_args()

    stage = {p.name: p for p in STAGE.glob("c_*") if list(p.glob("*/video.m4s"))}
    size = lambda p: sum(f.stat().st_size for f in p.glob("*/*.m4s"))   # noqa: E731
    dev, remote = None, {}
    if not a.local:
        devs = DEV.drop_duplicate_wifi(DEV.list_devices())
        if len(devs) != 1:
            raise SystemExit("要剛好接一支手機，現在是 %d 支。" % len(devs))
        dev = devs[0]
        for it in dev.list_caches(dev.find_roots()):
            n = it.device_path.rsplit("/", 1)[-1]
            if n in stage and it.unsupported_reason() is None:
                remote[n] = it.quality_path
        stage = {n: p for n, p in stage.items() if n in remote}
    names = sorted(stage, key=lambda n: size(stage[n]))
    if a.list:
        for n in names:
            print("%s  %s" % (n[2:], TRIM.human(size(stage[n]))))
        return 0
    if a.cid:
        names = [n for n in names if n == "c_" + a.cid]
    if not names:
        raise SystemExit("找不到可以測的影片：電腦的暫存和手機上都要有同一支。")
    folder = stage[names[0]]
    print("測試影片 %s（%s）" % (names[0][2:], TRIM.human(size(folder))))

    if a.local:
        with tempfile.TemporaryDirectory() as d:
            src = next(folder.glob("*/video.m4s")).parent.as_posix()
            ok = run(Fake(Path(d) / "phone"), folder, src, a.compare_push)
    else:
        ok = run(Phone(dev), folder, remote[names[0]], a.compare_push)
    print("結果：%s" % ("通過" if ok else "失敗"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
