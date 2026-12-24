# -*- coding: utf-8 -*-
"""
device_swap.py — 測試：用手機上組好的檔案換掉原緩存，B站 App 還能不能播。

會真的改手機上的緩存。順序：
  1. 確認電腦的暫存跟手機上完全相同，備份成 .bilibak 並核對
  2. 在 /sdcard/bili-trim-test 組出新檔，MD5 要跟現在的剪輯結果相同
  3. 關掉 App，把新檔的內容寫進原本的檔案（擁有者和權限不變），再核對一次 MD5
  4. 推 index.json、entry.json、彈幕這些小檔（跟主程式一樣）
新檔要等第 3 步核對通過才刪；中途失敗就留著，並印出怎麼還原。

用法：python experiments/device_swap.py --cid <cid>
"""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

import device_assemble as A

import bili_backup as BK
import bili_config as CFG
import bili_device as DEV
import bili_trim as TRIM


def main():
    ap = argparse.ArgumentParser(description="用手機上組好的檔案換掉原緩存")
    ap.add_argument("--cid", required=True)
    a = ap.parse_args()
    name = "c_" + a.cid
    folder = A.STAGE / name

    devs = DEV.drop_duplicate_wifi(DEV.list_devices())
    if len(devs) != 1:
        raise SystemExit("要剛好接一支手機，現在是 %d 支。" % len(devs))
    dev = devs[0]
    items = [i for i in dev.list_caches(dev.find_roots())
             if i.device_path.rsplit("/", 1)[-1] == name]
    if len(items) != 1 or items[0].unsupported_reason():
        raise SystemExit("手機上找不到這支，或它不能剪。")
    item, ph = items[0], A.Phone(dev)
    q_name = item.quality_dir

    # 1) 備份
    rels = [p.relative_to(folder).as_posix() for p in folder.rglob("*")
            if p.is_file() and p.name != DEV.STAGE_SIDECAR]
    remote = {r: "%s/%s" % (item.device_path, r) for r in rels}
    now = dev.md5s(list(remote.values()))
    diff = [r for r in rels if now.get(remote[r]) != TRIM.md5_file(folder / r)]
    if diff:
        raise SystemExit("電腦上的暫存跟手機上不同：%s" % "、".join(diff))
    q, cuts, recs = A.build(folder)
    dest = BK.unique_path(Path(CFG.load_config()["backup_dir"]), item.backup_stem)
    BK.create(folder, dest, item=item, extra={"cuts": [list(c) for c in cuts]})
    _, report = BK.verify(dest)
    if len(report) != len(rels) or not all(r[1] for r in report):
        raise SystemExit("備份核對不過，沒有動手機上的檔案。")
    print("備份好了，%d 個檔案都核對通過，備份大小 %s" % (len(report), TRIM.human(dest.stat().st_size)))
    print("剪掉：%s" % "、".join("%.1f–%.1f 秒" % c for c in cuts), flush=True)

    ph.shell("[ ! -e %s ] || [ -z \"$(ls -A %s)\" ]" % (ph.dir, ph.dir))
    ph.shell("mkdir -p %s && : > %s/.nomedia" % (ph.dir, ph.dir))
    made, swapping = [ph.dir + "/.nomedia"], False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # 小檔照主程式的寫法產生
            out = Path(tmp) / name
            shutil.copytree(folder, out, ignore=shutil.ignore_patterns("*.m4s", DEV.STAGE_SIDECAR))
            got = []
            for n in ("video.m4s", "audio.m4s"):
                t = TRIM.Track(q / n)
                plan = TRIM.Plan(t, n)
                units = [(int(round(x * t.timescale)), int(round(y * t.timescale)))
                         for x, y in cuts]
                (plan.cut_aligned if n[0] == "v" else plan.cut_exact)(units)
                got.append(plan.render(t.total + t.prefix_len))
            changed = TRIM.write_back(out, out / q_name, got[0][0], got[1][0],
                                      got[0][1], got[1][1], cuts)

            # 2) 組檔
            for n, rec in recs:
                print("  組 " + n)
                if TRIM.md5_file(out / q_name / n) != rec.md5:
                    raise SystemExit("配方跟剪輯結果對不上。")
                if not A.assemble(ph, remote["%s/%s" % (q_name, n)], n, rec, tmp, made)[0]:
                    raise SystemExit("組出來的檔案不對，沒有動原緩存。")

            # 3) 換檔
            meta = "stat -c '%i %a %U:%G %s' "
            clock = A.Clock()
            dev.force_stop(item.root.package)
            for n, rec in recs:
                p = remote["%s/%s" % (q_name, n)]
                was = ph.shell(meta + p).strip()
                swapping = True
                clock("換掉 " + n, lambda: ph.shell(
                    "trap '' HUP; cat %s/%s > %s && sync" % (ph.dir, n, p)))
                if A.fingerprint(ph, p)[0] != rec.md5:
                    raise RuntimeError("%s 換完之後 MD5 不符" % n)
                same = ph.shell(meta + p).strip() == was
                print("    MD5 相符；擁有者、權限、大小%s" % ("都沒變" if same else "有變：" + was))

            # 4) 小檔
            small = [r for r in changed if not r.endswith(".m4s")]
            for rel, _, _, ok in dev.push_cache(out, item, rels=small):
                print("    推 %-16s %s" % (rel, "相符" if ok else "不符！"))
                if not ok:
                    raise RuntimeError("%s 推送後不符" % rel)
        print(ph.shell("ls -l %s %s/%s" % (item.device_path, item.device_path, q_name)))
    except BaseException:
        if swapping:
            print("換檔沒有完成，手機上的緩存可能不完整。請在程式裡用「備份 → 還原備份」放回原檔；"
                  "組好的新檔還留在 %s" % ph.dir)
            made = []
        raise
    finally:
        if made:
            ph.shell("rm -f %s; rmdir %s" % (" ".join(made), ph.dir))
    print("換檔完成，測試資料夾已刪除。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
