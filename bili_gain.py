# -*- coding: utf-8 -*-
"""
bili_gain.py — 調整緩存音軌（audio.m4s）的音量，不重新壓縮。

AAC 每一格、每個聲道都有一個 8 bit 的 global_gain，加 1 就是大聲 1.5 dB。
只改這個值，檔案大小、每格大小、容器結構全部不變，剛好符合 B站 App 的限制
（不能重新封裝、不能變小，見 bili_trim.py）。

麻煩在於第二個聲道的 global_gain 排在第一個聲道的資料後面，而那段是
霍夫曼編碼、沒有記長度，得整段走過一遍才知道位置。逐格用 Python 迴圈走太慢，
所以這裡一次拿幾萬格「同步前進」：每一步用 numpy 讓所有格各解一個碼字。

每一格解完都要剛好停在結尾（END 元素、補零到位元組邊界），對不上就整支不改。

介面不能讓人等，所以量測分兩步（見 Meter）：先抽幾段估一個響度，約一秒；
整支再切段、分給幾個行程平行跑，跑完存檔，同一份音軌不會再跑第二次。

用法
----
  python bili_gain.py <audio.m4s>                      # 只量，不寫
  python bili_gain.py <audio.m4s> --target -18 --out 新檔.m4s
"""
import argparse
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

import bili_env as ENV
import bili_trim as TRIM
from bili_aactab import TABLES

STEP_DB = 20 * np.log10(2) / 4      # global_gain 加 1 = 1.505 dB
CEILING_DB = -1.0                   # 調完的峰值不超過這裡
MAX_BOOST_DB = 30.0                 # 幾乎無聲的影片不要無限放大底噪
# 壓低大聲處時，音量一次只走一級。相鄰兩格音量不同，重疊的地方會有一點
# 失真，所以走慢一點：變小聲每 2 格一級，恢復每 16 格一級。
ATTACK_FRAMES = 2
RELEASE_FRAMES = 16
MIN_YIELD = 0.5                     # 每加一級，整體至少要真的大聲半級
BATCH = 24000
CHUNK = 16000                       # 平行量測時一段幾格（48 kHz 約 5.7 分鐘）
SAMPLES = 24                        # 先估響度時抽幾個 fragment（各約 5 秒）
SPAN = 30                           # 找最大聲／最小聲時一次看幾個響度值（約 3 秒）
PAUSE_DB = 30.0                     # 比平均小聲這麼多就當成停頓，不算「最小聲」
# 小聲段落：以 20 秒為單位看，比目標低這麼多、又持續夠久的才算一段
QUIET_DB, QUIET_SPAN, QUIET_MIN, QUIET_GAP = 6.0, 200, 20.0, 15.0
RAMP_FRAMES = 24                    # 個別加大的段落兩頭漸變：約 0.5 秒走一級
BOOST_YIELD = 0.25                  # 個別加大是使用者自己要的，門檻比 MIN_YIELD 低
FILL_MAX = 8                        # 「補到目標」最多一次加 12 dB，免得底噪太明顯
KEEP_CACHE = 60                     # 量測結果最多留幾支


HE_AAC = "還不能調 HE-AAC 音軌（低位元率音質）的音量。"


class GainError(RuntimeError):
    """這支音軌不能調音量（訊息直接給使用者看）。"""


# --------------------------------------------------------------------------- #
# 表
# --------------------------------------------------------------------------- #

_SWB_SHORT = np.array([0, 4, 8, 12, 16, 20, 28, 36, 44, 56, 68, 80, 96, 112, 128])
_SWB_LONG_48 = np.array(
    [0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 48, 56, 64, 72, 80, 88, 96, 108,
     120, 132, 144, 160, 176, 196, 216, 240, 264, 292] +
    list(range(320, 929, 32)) + [1024])
_SWB_LONG_32 = np.array(list(_SWB_LONG_48[:-1]) + [960, 992, 1024])
_SWB_LONG = {3: _SWB_LONG_48, 4: _SWB_LONG_48, 5: _SWB_LONG_32}
_RATES = {3: 48000, 4: 44100, 5: 32000}


def _build_luts():
    """
    spec_len[cb<<16 | 後 16 bit] = 碼字加正負號的總長，spec_esc = 有幾個跳脫值；
    sf_len / sf_val[後 19 bit] = scalefactor 差值的碼長與值。
    """
    spec_len = np.zeros(12 << 16, np.uint8)
    spec_esc = np.zeros(12 << 16, np.uint8)
    for cb in range(1, 12):
        for i, (n, code) in enumerate(zip(*TABLES[cb])):
            signs = esc = 0
            if cb in (3, 4):
                signs = sum(i // d % 3 != 0 for d in (27, 9, 3, 1))
            elif cb >= 7:
                side = {7: 8, 8: 8, 9: 13, 10: 13, 11: 17}[cb]
                pair = divmod(i, side)
                signs = sum(v != 0 for v in pair)
                if cb == 11:
                    esc = sum(v == 16 for v in pair)
            a = (cb << 16) + (code << (16 - n))
            spec_len[a:a + (1 << (16 - n))] = n + signs
            spec_esc[a:a + (1 << (16 - n))] = esc
    sf_len = np.zeros(1 << 19, np.uint8)
    sf_val = np.zeros(1 << 19, np.int16)
    for i, (n, code) in enumerate(zip(*TABLES[0])):
        a = code << (19 - n)
        sf_len[a:a + (1 << (19 - n))] = n
        sf_val[a:a + (1 << (19 - n))] = i - 60
    return spec_len, spec_esc, sf_len, sf_val


_LUTS = None


def _luts():
    global _LUTS
    if _LUTS is None:
        _LUTS = _build_luts()
    return _LUTS


# --------------------------------------------------------------------------- #
# 同步解析
# --------------------------------------------------------------------------- #

class _Bits(object):
    """一批資料；每一格各有自己的讀取位置（絕對 bit 位移）。"""

    def __init__(self, data):
        b = np.concatenate([np.frombuffer(data, np.uint8),
                            np.zeros(8, np.uint8)]).astype(np.uint32)
        # word[i] = 從第 i 個位元組開始的 32 bit，一次最多可以讀 25 bit
        self.word = (b[:-3] << 24) | (b[1:-2] << 16) | (b[2:-1] << 8) | b[3:]
        self.last = len(self.word) - 1

    def peek(self, pos, n):
        i = np.minimum(pos >> 3, self.last)
        w = self.word[i] << (pos & 7).astype(np.uint32)
        return (w >> np.uint32(32 - n)).astype(np.int64)


def _expect(cond, why):
    if not np.all(cond):
        raise GainError("音軌的格式跟預期不同（%s），不動它。" % why)


class _Parser(object):
    def __init__(self, data, start, size, sr_index):
        self.bits = _Bits(data)
        self.pos = np.asarray(start, np.int64) * 8
        self.end = self.pos + np.asarray(size, np.int64) * 8
        self.n = len(self.pos)
        self.long = _SWB_LONG[sr_index]

    def take(self, n, rows=None):
        """每一格（或 rows 指定的那些）各讀 n bit。"""
        if rows is None:
            v = self.bits.peek(self.pos, n)
            self.pos += n
        else:
            v = self.bits.peek(self.pos[rows], n)
            self.pos[rows] += n
        return v

    # ---- 元素之間 ----

    def _elements(self, rows, want):
        """跳過 DSE / FIL，直到遇到 want 裡的元素；回傳每一格遇到的元素。"""
        got = np.full(self.n, -1)
        rows = np.asarray(rows)
        while len(rows):
            _expect(self.pos[rows] + 3 <= self.end[rows], "一格的資料不完整")
            eid = self.take(3, rows)
            stop = np.isin(eid, want)
            got[rows[stop]] = eid[stop]
            _expect(stop | (eid == 4) | (eid == 6), "多聲道或沒看過的元素")
            d = rows[eid == 4]                      # DSE：附帶資料
            if len(d):
                self.take(4, d)
                align = self.take(1, d)
                cnt = self.take(8, d)
                more = cnt == 255
                cnt[more] += self.take(8, d[more])
                base = self.end[d] - self.end[d] // 8 * 8
                p = self.pos[d]
                self.pos[d] = np.where(align == 1, (p - base + 7) // 8 * 8 + base,
                                       p) + cnt * 8
            f = rows[eid == 6]                      # FIL：填充
            if len(f):
                cnt = self.take(4, f)
                more = cnt == 15
                cnt[more] += self.take(8, f[more]) - 1
                ext = self.bits.peek(self.pos[f], 4)
                if np.any((cnt > 0) & ((ext == 13) | (ext == 14))):
                    raise GainError(HE_AAC)
                self.pos[f] += cnt * 8
            rows = rows[~stop]
        return got

    # ---- 一個聲道 ----

    def _ics_info(self, rows, out):
        self.take(1, rows)
        seq = self.take(2, rows)
        self.take(1, rows)
        short = seq == 2
        out["short"][rows] = short
        s, l = rows[short], rows[~short]
        out["maxsfb"][s] = self.take(4, s)
        grouping = self.take(7, s)
        out["maxsfb"][l] = self.take(6, l)
        _expect(self.take(1, l) == 0, "用了預測")
        _expect(out["maxsfb"][s] <= 14, "頻帶數不對")
        _expect(out["maxsfb"][l] < len(self.long), "頻帶數不對")
        glen = np.zeros((self.n, 8), np.int64)
        glen[l, 0] = 1
        g = np.zeros(len(s), np.int64)
        glen[s, 0] = 1
        for w in range(7):
            same = (grouping >> (6 - w)) & 1
            g += 1 - same
            glen[s, g] += 1
        out["glen"][rows] = glen[rows]

    def _new_ics(self):
        return {"short": np.zeros(self.n, bool),
                "maxsfb": np.zeros(self.n, np.int64),
                "glen": np.zeros((self.n, 8), np.int64)}

    def _sections(self, rows, ics):
        """回傳 cb[格, group*64 + sfb]。"""
        cb = np.zeros((self.n, 512), np.int8)
        ngrp = (ics["glen"] > 0).sum(1)
        for g in range(8):
            act = rows[(ngrp[rows] > g) & (ics["maxsfb"][rows] > 0)]
            k = np.zeros(self.n, np.int64)
            while len(act):
                book = self.take(4, act)
                _expect(book != 12, "碼簿編號不對")
                width = np.where(ics["short"][act], 3, 5)
                length = np.zeros(len(act), np.int64)
                go = np.arange(len(act))
                while len(go):
                    r, w = act[go], width[go]
                    v = self.bits.peek(self.pos[r], 5) >> (5 - w)
                    self.pos[r] += w
                    length[go] += v
                    go = go[v == (1 << w) - 1]
                a = k[act]
                _expect((a + length <= ics["maxsfb"][act]) & (length > 0),
                        "頻帶分段不對")
                rep = np.repeat(np.arange(len(act)), length)
                off = np.arange(len(rep)) - np.repeat(np.cumsum(length) - length,
                                                      length)
                cb[act[rep], g * 64 + a[rep] + off] = book[rep]
                k[act] = a + length
                act = act[k[act] < ics["maxsfb"][act]]
        return cb

    @staticmethod
    def _runs(mask, n):
        """每一格要依序處理的欄位，攤平成一條；first[i]:last[i] 是第 i 格的。"""
        r, c = np.nonzero(mask)
        cnt = np.bincount(r, minlength=n)
        last = np.cumsum(cnt)
        return r, c, last - cnt, last

    def _scalefactors(self, rows, cb, gain):
        """走過 scalefactor，回傳一般頻帶的最小／最大值（沒有就是 gain）。"""
        _, _, sf_len, sf_val = _luts()
        r, c, ptr, last = self._runs(cb != 0, self.n)
        books = cb[r, c]
        cur = gain.copy()
        lo, hi = gain.copy(), gain.copy()
        noisy = np.zeros(self.n, bool)
        act = rows[ptr[rows] < last[rows]]
        while len(act):
            b = books[ptr[act]]
            raw = (b == 13) & ~noisy[act]           # 第一個雜訊頻帶是 9 bit 原值
            v = self.bits.peek(self.pos[act], 19)
            _expect(raw | (sf_len[v] > 0), "scalefactor 解不出來")
            self.pos[act] += np.where(raw, 9, sf_len[v])
            noisy[act[raw]] = True
            plain = b < 12
            p = act[plain]
            cur[p] += sf_val[v[plain]]
            lo[p] = np.minimum(lo[p], cur[p])
            hi[p] = np.maximum(hi[p], cur[p])
            ptr[act] += 1
            act = act[ptr[act] < last[act]]
        return lo, hi

    def _pulse_tns(self, rows, ics):
        p = rows[self.take(1, rows) == 1]
        if len(p):
            _expect(~ics["short"][p], "短窗不該有 pulse")
            n = self.take(2, p) + 1
            self.pos[p] += 6 + 9 * n
        t = rows[self.take(1, rows) == 1]
        for w in range(8):
            a = t if w == 0 else t[ics["short"][t]]
            if not len(a):
                break
            sh = ics["short"][a]
            nf = self.bits.peek(self.pos[a], 2) >> np.where(sh, 1, 0)
            self.pos[a] += np.where(sh, 1, 2)
            a, sh, nf = a[nf > 0], sh[nf > 0], nf[nf > 0]
            res = self.take(1, a)
            for f in range(3):
                k = nf > f
                q, s = a[k], sh[k]
                if not len(q):
                    break
                self.pos[q] += np.where(s, 4, 6)
                order = self.bits.peek(self.pos[q], 5) >> np.where(s, 2, 0)
                self.pos[q] += np.where(s, 3, 5)
                h = order > 0
                q, order, rs = q[h], order[h], res[k][h]
                v = self.take(2, q)                 # direction, coef_compress
                self.pos[q] += order * (3 + rs - (v & 1))
        _expect(self.take(1, rows) == 0, "用了 gain control")

    def _spectrum(self, rows, ics, cb):
        spec_len, spec_esc, _, _ = _luts()
        r, c, ptr, last = self._runs((cb > 0) & (cb < 12), self.n)
        books = cb[r, c].astype(np.int64)
        grp, sfb = c >> 6, c & 63
        wl = np.append(np.diff(self.long), 0)
        ws = np.append(np.diff(_SWB_SHORT), 0)
        width = np.where(ics["short"][r], ws[np.minimum(sfb, 14)],
                         wl[np.minimum(sfb, len(wl) - 1)])
        count = width * ics["glen"][r, grp] // np.where(books < 5, 4, 2)
        # 只在這裡把「還沒走完的格」壓緊，省掉大量索引
        act = rows[ptr[rows] < last[rows]]
        pos, p, e = self.pos[act], ptr[act], last[act]
        left, bk = count[p], books[p] << 16
        while len(act):
            key = bk + self.bits.peek(pos, 16)
            pos += spec_len[key]
            esc = spec_esc[key]
            if esc.any():
                for k in (1, 2):
                    j = np.nonzero(esc >= k)[0]
                    if len(j):
                        v = self.bits.peek(pos[j], 16)
                        # 開頭連續幾個 1（最多 8 個），後面接 N+4 bit 的值
                        ones = 15 - np.frexp((v ^ 0xFFFF).astype(float))[1] + 1
                        _expect(ones <= 8, "頻譜解不出來")
                        pos[j] += 2 * ones + 5
            left -= 1
            z = np.nonzero(left == 0)[0]
            if len(z):
                p[z] += 1
                fin = p[z] >= e[z]
                go = z[~fin]
                left[go] = count[p[go]]
                bk[go] = books[p[go]] << 16
                if fin.any():
                    d = z[fin]
                    self.pos[act[d]] = pos[d]
                    keep = np.ones(len(act), bool)
                    keep[d] = False
                    act, pos, p, e, left, bk = (
                        x[keep] for x in (act, pos, p, e, left, bk))

    def _channel(self, rows, ics, common):
        at = self.pos.copy()
        gain = np.zeros(self.n, np.int64)
        gain[rows] = self.take(8, rows)
        own = rows[~common[rows]]
        if len(own):
            self._ics_info(own, ics)
        cb = self._sections(rows, ics)
        lo, hi = self._scalefactors(rows, cb, gain)
        self._pulse_tns(rows, ics)
        self._spectrum(rows, ics, cb)
        _expect(self.pos[rows] <= self.end[rows], "一格的資料不完整")
        return at, lo, hi

    # ---- 一格 ----

    def run(self):
        """回傳 [(格編號, gain 的 bit 位置, 最小值, 最大值), ...]，每聲道一組。"""
        every = np.arange(self.n)
        eid = self._elements(every, (0, 1))
        self.take(4)
        cpe = eid == 1
        two = every[cpe]
        common = np.zeros(self.n, bool)
        common[two] = self.take(1, two) == 1
        shared = self._new_ics()
        c = every[common]
        if len(c):
            self._ics_info(c, shared)
            ms = self.take(2, c)
            _expect(ms != 3, "M/S 標記不對")
            m = c[ms == 1]
            self.pos[m] += (shared["maxsfb"][m]
                            * (shared["glen"][m] > 0).sum(1))
        out = []
        for rows in (every, two):
            if not len(rows):
                continue
            ics = {k: v.copy() for k, v in shared.items()}
            at, lo, hi = self._channel(rows, ics, common)
            out.append((rows, at[rows], lo[rows], hi[rows]))
        self._elements(every, (7,))
        _expect((self.pos <= self.end) & (self.end - self.pos < 8),
                "一格的結尾對不上")
        return out


def _scan(data, starts, sizes, sr, first, base):
    """走過一批格；first、base 是這批在整支裡的格編號與位元組位移。"""
    return [(r + first, at + base * 8, lo, hi)
            for r, at, lo, hi in _Parser(data, starts, sizes, sr).run()]


# --------------------------------------------------------------------------- #
# 音軌
# --------------------------------------------------------------------------- #

def _audio_config(moov):
    """從 esds 讀 (物件類型, 取樣率編號)。"""
    i = moov.find(b"esds")
    if i < 0:
        raise GainError("這支音軌不是 AAC，不能調音量。")
    p = i + 8

    def descriptor(p):
        tag = moov[p]
        p += 1
        while moov[p] & 0x80:
            p += 1
        return tag, p + 1

    tag, p = descriptor(p)
    if tag == 3:
        flags = moov[p + 2]
        p += 3 + (2 if flags & 0x80 else 0) + (2 if flags & 0x20 else 0)
        if flags & 0x40:
            p += 1 + moov[p]
        tag, p = descriptor(p)
    if tag == 4:
        tag, p = descriptor(p + 13)
    if tag != 5:
        raise GainError("讀不到音軌的 AAC 設定，不動它。")
    v = moov[p] << 8 | moov[p + 1]
    return v >> 11, (v >> 7) & 15


class AacTrack(object):
    """
    一支 audio.m4s 裡每一格、每個聲道的 global_gain 在哪裡。
    建好的時候只讀完檔案結構；frame / bit / lo / hi 要 scan() 或由 Meter 填。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.track = t = TRIM.Track(path)
        aot, sr = _audio_config(t.moov)
        if aot in (5, 29):
            raise GainError(HE_AAC)
        if aot != 2 or sr not in _SWB_LONG:
            raise GainError("還不支援這種音軌（AAC 類型 %d）。" % aot)
        self.sr = sr
        self.rate = _RATES[sr]
        self.frame = None

        starts, sizes, self.frag_frames = [], [], []
        for i in range(len(t.frags)):
            frag = t.frag_bytes(i)
            mdat = [x for x in TRIM.parse_boxes(frag, 0, len(frag))
                    if x[3] == b"mdat"]
            if len(mdat) != 1:
                raise GainError("音軌的 fragment 結構跟預期不同，不動它。")
            sz = [s["size"] for s in t._trun_info(frag)["samples"]]
            if sum(sz) != mdat[0][1] - mdat[0][2]:
                raise GainError("音軌的大小對不上，不動它。")
            at = t.frags[i][0] + mdat[0][0] + mdat[0][2]
            self.frag_frames.append(len(sz))
            for s in sz:
                starts.append(at)
                sizes.append(s)
                at += s
        self.starts = np.array(starts, np.int64)
        self.sizes = np.array(sizes, np.int64)
        self.nframes = len(starts)
        if not self.nframes:
            raise GainError("這支音軌是空的。")

    def set_gains(self, parts):
        self.frame, self.bit, self.lo, self.hi = (
            np.concatenate(x) for x in zip(*parts))

    def scan(self, progress=None):
        """在這個行程裡把整支走完。"""
        parts, n = [], self.nframes
        for a in range(0, n, BATCH):
            b = min(a + BATCH, n)
            base = int(self.starts[a])
            stop = int(self.starts[b - 1] + self.sizes[b - 1])
            parts += _scan(self.track.data[base:stop], self.starts[a:b] - base,
                           self.sizes[a:b], self.sr, a, base)
            if progress:
                progress(b / float(n))
        self.set_gains(parts)
        return self

    def clip(self, a, b):
        """第 a 到 b 個 fragment（不含 b）單獨成一支，給 ffmpeg 讀。"""
        t = self.track
        return b"".join([t.ftyp, t.moov] + [t.frag_bytes(i) for i in range(a, b)])

    def sample(self):
        """平均抽幾段，很快估一個響度。回傳 (Loudness, 抽到的格數)。"""
        n = len(self.frag_frames)
        pick = sorted({int((k + 0.5) * n / SAMPLES) for k in range(SAMPLES)})
        first = np.cumsum([0] + self.frag_frames)
        # 順便走過其中一段：格式不對的話現在就說，不要等到寫入
        a, b = first[pick[0]], first[pick[0] + 1]
        _scan(self.track.data, self.starts[a:b], self.sizes[a:b], self.sr, 0, 0)
        loud = measure(None, self.rate, feed=b"".join(
            [self.track.ftyp, self.track.moov]
            + [self.track.frag_bytes(i) for i in pick]))
        return loud, sum(self.frag_frames[i] for i in pick)

    def chunks(self):
        """切成可以各自量的段：[(從第幾個 fragment, 到第幾個, 前面多帶幾個), ...]"""
        out, a, n = [], 0, 0
        for i, k in enumerate(self.frag_frames):
            n += k
            if n >= CHUNK or i == len(self.frag_frames) - 1:
                # 多帶前一個 fragment（約 5 秒）：讓解碼器和響度的濾波器先跑穩
                out.append((a, i + 1, 1 if a else 0))
                a, n = i + 1, 0
        return out

    def render(self, steps):
        """
        steps：每一格要加幾級（整數陣列，長度 = nframes）。
        回傳 (新的檔案內容, 因為碰到數值上下限而沒調滿的聲道數)。
        """
        want = np.asarray(steps, np.int64)[self.frame]
        give = np.clip(want, np.minimum(-self.lo, 0), np.maximum(255 - self.hi, 0))
        buf = np.frombuffer(self.track.data, np.uint8).copy()
        i, sh = self.bit >> 3, self.bit & 7
        pair = buf[i].astype(np.int64) << 8 | buf[i + 1]
        old = (pair >> (8 - sh)) & 255
        pair += give << (8 - sh)
        assert np.all((old + give >= 0) & (old + give <= 255))
        # 兩個聲道的欄位不會落在同一個位元組對裡（中間隔著一整個聲道的資料，
        # 至少十幾個 bit），但還是分開寫、寫完核對，不要靠假設
        buf[i] = pair >> 8
        buf[i + 1] = pair & 255
        now = ((buf[i].astype(np.int64) << 8 | buf[i + 1]) >> (8 - sh)) & 255
        if not np.array_equal(now, old + give):
            raise GainError("寫入音量值之後核對不符，不動它。")
        return self.track.prefix + buf.tobytes(), int(np.sum(give != want))


# --------------------------------------------------------------------------- #
# 量響度
# --------------------------------------------------------------------------- #

class Loudness(object):
    """
    momentary：每 100 ms 一個 400 ms 響度，at 是它中間那一刻（秒）；
    peak：每 1024 取樣的峰值（線性）。
    """

    def __init__(self, momentary, peak, rate, at=None):
        self.momentary = momentary
        # 第 k 個值蓋住 [0.1k-0.3, 0.1k+0.1] 秒
        self.at = np.arange(len(momentary)) * 0.1 - 0.1 if at is None else at
        self.peak = peak
        self.rate = rate

    def integrated(self, frame_db=None):
        """
        BS.1770 的整體響度。frame_db 給每一格的增減，就估算調整後的響度。
        整支都是靜音時回傳 None。
        """
        m = self.momentary
        if frame_db is not None and len(m):
            m = m + self._frame_db_at(frame_db)
        m = m[m > -70]
        if not len(m):
            return None

        def mean(x):
            return 10 * np.log10(np.mean(10 ** (x / 10)))
        return float(mean(m[m > mean(m) - 10]))

    def _frame_db_at(self, frame_db):
        k = np.clip((self.at * self.rate / 1024).astype(int), 0, len(frame_db) - 1)
        return frame_db[k]

    def extremes(self, skip=(), frame_db=None):
        """
        最大聲和最小聲的那 3 秒從哪裡開始：[值的編號或 None, 值的編號或 None]。
        skip 是要剪掉的 [(起, 迄), ...]，碰到的不算；frame_db 給每一格的增減，
        就找調整之後的（大聲處被壓低過，最大聲可能換地方）。最小聲不算靜音和停頓：
        那 3 秒裡每一刻都要有聲音，不然每支標到的都是沒聲音的地方。
        """
        m = self.momentary
        now = self.integrated()
        if len(m) < SPAN or now is None:
            return [None, None]
        # 有沒有聲音看原本的，才不會調小聲之後就找不到
        floor = np.lib.stride_tricks.sliding_window_view(m, SPAN).min(1)
        if frame_db is not None:
            m = m + self._frame_db_at(frame_db)
        c = np.concatenate([[0.0], np.cumsum(10 ** (np.maximum(m, -120) / 10))])
        power = (c[SPAN:] - c[:-SPAN]) / SPAN
        keep = np.ones(len(power), bool)
        start, end = self.at[:len(power)] - 0.2, self.at[SPAN - 1:] + 0.2
        for a, b in skip:
            keep &= (end <= a) | (start >= b)
        talk = keep & (floor > max(now - PAUSE_DB, -70.0))
        return [int(np.argmax(np.where(keep, power, -1))) if keep.any() else None,
                int(np.argmin(np.where(talk, power, np.inf))) if talk.any() else None]

    def span_at(self, i, frame_db=None):
        """第 i 個值起那 3 秒：(從第幾秒開始, 平均響度)。frame_db 是每格的增減。"""
        m = self.momentary
        if frame_db is not None:
            m = m + self._frame_db_at(frame_db)
        x = np.maximum(m[i:i + SPAN], -120)
        return max(float(self.at[i]) - 0.2, 0.0), \
            float(10 * np.log10(np.mean(10 ** (x / 10))))

    def _talk(self):
        """哪些值算有聲音（不是靜音或停頓）。"""
        return self.momentary > max((self.integrated() or -70.0) - PAUSE_DB, -70.0)

    def quiet_parts(self, frame_db, ref):
        """
        調整之後還是比 ref 小聲一截的段落：[(起, 迄), ...]（秒）。
        大半是靜音的地方不算；中間只隔幾秒的併成一段。
        """
        m = self.momentary + self._frame_db_at(frame_db)
        talk = self._talk()
        half = QUIET_SPAN // 2
        n = len(m)
        lo = np.maximum(np.arange(n) - half, 0)
        hi = np.minimum(np.arange(n) + half, n)

        def total(x):
            c = np.concatenate([[0.0], np.cumsum(x)])
            return c[hi] - c[lo]
        cnt = total(talk)
        level = total(np.where(talk, 10 ** (m / 10), 0)) / np.maximum(cnt, 1)
        low = (level < 10 ** ((ref - QUIET_DB) / 10)) & (cnt >= 0.3 * (hi - lo))
        edge = np.diff(np.concatenate([[0], low.astype(int), [0]]))
        out = []
        for a, b in zip(np.nonzero(edge == 1)[0], np.nonzero(edge == -1)[0]):
            a, b = float(self.at[a]), float(self.at[b - 1]) + 0.1
            if out and a - out[-1][1] < QUIET_GAP:
                out[-1][1] = b
            else:
                out.append([a, b])
        return [(max(a, 0.0), b) for a, b in out if b - a >= QUIET_MIN]

    def part_level(self, a, b, frame_db):
        """a 到 b 秒有聲音的部分平均多大聲；整段都沒聲音回傳 None。"""
        i, j = np.searchsorted(self.at, (a, b))
        m = (self.momentary + self._frame_db_at(frame_db))[i:j][self._talk()[i:j]]
        return float(10 * np.log10(np.mean(10 ** (m / 10)))) if len(m) else None

    def peak_db(self):
        p = self.peak.max() if len(self.peak) else 0
        return float(20 * np.log10(p)) if p > 0 else None


def measure(path, rate, progress=None, feed=None):
    """
    用 ffmpeg 解一次，同時拿到響度和每格的峰值。
    progress(已解的格數)。給 feed（整支檔案的內容）就從那裡讀，不看 path。
    """
    if not ENV.have("ffmpeg"):
        raise GainError("調整音量需要 ffmpeg 來量響度。")
    cmd = [ENV.path("ffmpeg"), "-hide_banner", "-nostats",
           "-ignore_editlist", "1", "-i", "pipe:0" if feed else str(path), "-map", "0:a:0",
           "-af", "ebur128=framelog=info", "-ac", "2", "-ar", str(rate),
           "-f", "f32le", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                         creationflags=TRIM._NO_WINDOW)
    mom, tail = [], []

    def read_log():
        for line in p.stderr:
            m = re.search(rb"\bM:\s*(-?[\d.]+|-?inf|nan)", line)
            if m and b"TARGET" in line:
                v = m.group(1)
                mom.append(-120.0 if b"n" in v else float(v))
            elif b"TARGET" not in line:
                tail.append(line)
                del tail[:-20]
    th = threading.Thread(target=read_log, daemon=True)
    th.start()

    def write_feed():
        try:
            p.stdin.write(feed)
            p.stdin.close()
        except OSError:
            pass                    # ffmpeg 先結束了，底下會看它的回傳值
    if feed:
        threading.Thread(target=write_feed, daemon=True).start()
    peaks = []
    done = 0
    block = 1024 * 2 * 4
    while True:
        b = p.stdout.read(block * 2048)
        if not b:
            break
        x = np.abs(np.frombuffer(b[:len(b) // 4 * 4], "<f4"))
        full = len(x) // 2048 * 2048
        if full:
            peaks.append(x[:full].reshape(-1, 2048).max(1))
        if full < len(x):
            peaks.append(np.array([x[full:].max()], np.float32))
        done += len(x) // 2048
        if progress:
            progress(done)
    p.wait()
    th.join()
    if p.returncode or not peaks:
        raise GainError("ffmpeg 解不開這支音軌：%s"
                        % b"".join(tail).decode("utf-8", "replace").strip()[-300:])
    return Loudness(np.array(mom), np.concatenate(peaks), rate)


# --------------------------------------------------------------------------- #
# 在背景量：先估、再分段平行量、量過的存起來
# --------------------------------------------------------------------------- #

def _child_init():
    """量測是背景的事，不要跟預覽搶 CPU（底下開的 ffmpeg 會繼承這個優先權）。"""
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.SetPriorityClass(ctypes.c_void_p(k.GetCurrentProcess()), 0x4000)
    else:
        os.nice(5)


def _measure_chunk(feed, skip, span, starts, sizes, sr, first, base):
    """
    （在子行程裡跑）量一段。feed 是給 ffmpeg 的內容，前 skip 格是多帶的；
    span 是 feed 裡要走過的那段位元組。回傳 (gain 位置, 峰值, 響度, 響度的時刻)。
    """
    parts = _scan(feed[span[0]:span[1]], starts, sizes, sr, first, base)
    rate = _RATES[sr]
    loud = measure(None, rate, feed=feed)
    n = len(starts)
    peak = np.zeros(n, np.float32)
    got = loud.peak[skip:skip + n]
    peak[:len(got)] = got
    at = loud.at + (first - skip) * 1024.0 / rate
    keep = (at + 0.1 >= first * 1024.0 / rate - 1e-6) & \
           (at + 0.1 < (first + n) * 1024.0 / rate - 1e-6)
    return parts, peak, loud.momentary[keep], at[keep]


class Job(object):
    """一支音軌的量測。欄位由背景填，介面只讀；填好一項就呼叫一次 changed。"""

    def __init__(self, path, key):
        self.path = Path(path)
        self.key = key              # 音軌的 md5；None = 還不知道，開始量的時候算
        self.quick = None           # (Loudness, 格數)：抽樣估的
        self.loud = None            # 整支量好的 Loudness
        self.track = None           # 量好之後的 AacTrack（可以 render）
        self.error = ""
        self.cancelled = False
        self.finished = threading.Event()
        self.frac = 0.0
        self.todo = []
        self.parts = {}
        self.total = 0

    def wave(self):
        """
        量到哪就給到哪的響度：(秒, 響度) 兩條對齊的陣列，照時間排；還沒量到的
        地方沒有值。一點都還沒量到是 None。
        """
        if self.loud is not None:
            return self.loud.at, self.loud.momentary
        got = [g for _, g in sorted(self.parts.copy().items())]
        if not got:
            return None
        return (np.concatenate([g[3] for g in got]),
                np.concatenate([g[2] for g in got]))

    def wait(self, progress=None):
        """等整支量完（寫入的時候用）。不能調就丟 GainError。"""
        while not self.finished.wait(0.1):
            if progress:
                progress(self.frac)
        if self.error:
            raise GainError(self.error)
        if self.loud is None:
            raise GainError("量測被取消了。")


class Meter(object):
    """
    背景量測。job() 馬上回來；現在看的那支先量，其他排過的接著量完，
    換片不會中斷。changed(job) 在背景執行緒呼叫。
    """

    def __init__(self, cache_dir, changed, workers=None):
        self.cache_dir = Path(cache_dir)
        self.changed = changed
        self.workers = workers or max(1, min(6, (os.cpu_count() or 2) // 2))
        self.cond = threading.Condition()
        self.jobs = []              # 排越前面越先量
        self.pool = None
        self.closed = False
        self.threads = []

    # ---- 給介面用 ----

    def job(self, path, key=None):
        path = Path(path)
        with self.cond:
            for j in self.jobs:
                if j.path == path and not j.cancelled and not j.error \
                        and (key is None or j.key in (None, key)):
                    self.jobs.remove(j)
                    self.jobs.insert(0, j)
                    return j
            j = Job(path, key)
            self.jobs.insert(0, j)
        threading.Thread(target=self._prepare, args=(j,), name="gain-prepare",
                         daemon=True).start()
        return j

    def drop(self, folder):
        """這個資料夾裡的音軌要換掉了：還沒量完的停掉，量好的也不再用。"""
        folder = Path(folder)
        with self.cond:
            for j in [j for j in self.jobs if folder in j.path.parents]:
                self.jobs.remove(j)
                j.cancelled = True
                j.todo = []
                j.finished.set()

    def close(self):
        with self.cond:
            self.closed = True
            for j in self.jobs:
                j.cancelled = True
                j.finished.set()
            self.cond.notify_all()
            pool, self.pool = self.pool, None
        if pool is not None:
            procs = list((getattr(pool, "_processes", None) or {}).values())
            pool.shutdown(wait=False, cancel_futures=True)
            for p in procs:
                p.terminate()

    # ---- 背景 ----

    def _tell(self, j):
        if not j.cancelled and not self.closed:
            self.changed(j)

    def _fail(self, j, e):
        if isinstance(e, GainError):
            j.error = str(e)
        else:
            j.error = "量響度時出錯：%s" % e
        j.todo = []
        j.finished.set()
        self._tell(j)

    def _prepare(self, j):
        try:
            track = AacTrack(j.path)
            if j.key is None:
                j.key = TRIM.md5_file(j.path)
            if self._load(j, track):
                return
            j.quick = track.sample()
            self._tell(j)
            chunks = track.chunks()
            with self.cond:
                if j.cancelled or self.closed:
                    return
                j.total = len(chunks)
                j.pending = track
                j.todo = list(enumerate(chunks))
                while len(self.threads) < self.workers:
                    th = threading.Thread(target=self._work, name="gain-measure",
                                          daemon=True)
                    self.threads.append(th)
                    th.start()
                self.cond.notify_all()
        except Exception as e:
            self._fail(j, e)

    def _next(self):
        """拿下一段；沒事做超過 30 秒就把子行程收掉，不要一直佔記憶體。"""
        with self.cond:
            idle = time.monotonic()
            while not self.closed:
                for j in self.jobs:
                    if j.todo:
                        return j, j.todo.pop(0)
                self.cond.wait(5)
                if self.pool is not None and time.monotonic() - idle > 30 \
                        and not any(j.total and not j.finished.is_set()
                                    for j in self.jobs):
                    self.pool.shutdown(wait=False)
                    self.pool = None
            return None, None

    def _run(self, args):
        with self.cond:
            if self.pool is None and not self.closed:
                self.pool = ProcessPoolExecutor(
                    self.workers, multiprocessing.get_context("spawn"),
                    _child_init)
            pool = self.pool
        try:
            return pool.submit(_measure_chunk, *args).result()
        except GainError:
            raise
        except Exception:
            # 開不了子行程（被防毒擋掉之類）：在這裡跑，慢一點但結果一樣
            with self.cond:
                if self.closed:
                    raise
                if self.pool is pool:
                    self.pool = None
            return _measure_chunk(*args)

    def _work(self):
        while True:
            j, item = self._next()
            if j is None:
                return
            i, (a, b, pre) = item
            try:
                t = j.pending
                first = sum(t.frag_frames[:a])
                n = sum(t.frag_frames[a:b])
                skip = sum(t.frag_frames[a - pre:a])
                feed = t.clip(a - pre, b)
                # 這一段在 feed 裡從哪個位元組開始；base 是同一點在整支的位置
                base = t.track.frags[a][0]
                head = len(feed) - sum(t.track.frags[k][1] for k in range(a, b))
                got = self._run((
                    feed, skip, (head, len(feed)), t.starts[first:first + n] - base,
                    t.sizes[first:first + n], t.sr, first, base))
            except Exception as e:
                if not j.cancelled:
                    self._fail(j, e)
                continue
            if j.cancelled:
                continue
            with self.cond:
                j.parts[i] = got
                j.frac = len(j.parts) / float(j.total)
                last = len(j.parts) == j.total
            if last:
                try:
                    self._finish(j, t)
                except Exception as e:
                    self._fail(j, e)

    def _finish(self, j, t):
        got = [j.parts[i] for i in range(j.total)]
        t.set_gains([p for g in got for p in g[0]])
        loud = Loudness(np.concatenate([g[2] for g in got]),
                        np.concatenate([g[1] for g in got]), t.rate,
                        np.concatenate([g[3] for g in got]))
        self._done(j, t, loud)
        j.parts = {}                        # 有了 loud 才清，畫面不會空一下
        if not j.cancelled:
            self._save(j)

    def _done(self, j, t, loud):
        j.loud, j.track, j.frac = loud, t, 1.0
        j.finished.set()
        self._tell(j)

    # ---- 存檔（用音軌的 md5 當名字，內容變了自然對不上） ----

    def _file(self, j):
        return self.cache_dir / ("%s.npz" % j.key)

    def _load(self, j, t):
        try:
            with np.load(self._file(j)) as z:
                if int(z["version"]) != 1 or int(z["nframes"]) != t.nframes:
                    return False
                t.frame, t.bit = z["frame"].astype(np.int64), z["bit"]
                t.lo, t.hi = z["lo"].astype(np.int64), z["hi"].astype(np.int64)
                loud = Loudness(z["momentary"], z["peak"], t.rate, z["at"])
        except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile):
            return False
        try:
            os.utime(self._file(j))         # 最近用過的留著
        except OSError:
            pass
        self._done(j, t, loud)
        return True

    def _save(self, j):
        t, loud = j.track, j.loud
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / ("%s.%d.tmp" % (j.key, os.getpid()))
            with open(tmp, "wb") as f:
                np.savez(f, version=1, nframes=t.nframes,
                         frame=t.frame.astype(np.int32), bit=t.bit,
                         lo=t.lo.astype(np.int16), hi=t.hi.astype(np.int16),
                         momentary=loud.momentary, at=loud.at, peak=loud.peak)
            os.replace(tmp, self._file(j))
            old = sorted(self.cache_dir.glob("*.npz"),
                         key=lambda p: p.stat().st_mtime)[:-KEEP_CACHE]
            for p in old:
                p.unlink()
        except OSError:
            pass                            # 存不了就下次再量


# --------------------------------------------------------------------------- #
# 決定每一格加幾級
# --------------------------------------------------------------------------- #

def boost_steps(nframes, rate, parts):
    """
    個別加大的段落 [(起, 迄, 級數), ...] 變成每一格多加幾級。兩頭在段落裡面
    一級一級走，跟沒調的地方接起來不會突然變大聲。
    """
    out = np.zeros(nframes)
    for a, b, k in parts:
        i, j = (int(np.clip(round(t * rate / 1024.0), 0, nframes)) for t in (a, b))
        if j > i:
            t = np.arange(j - i)
            out[i:j] = np.maximum(out[i:j], np.minimum(
                k, np.minimum(t, t[::-1]) // RAMP_FRAMES))
    return out


def frame_steps(loud, nframes, base, boost=0):
    """整支加 base 級（boost 是每格再多加幾級），會超過峰值上限的地方慢慢壓低。回傳每格的級數。"""
    need = np.full(nframes, float(base)) + boost
    peak = np.zeros(nframes)
    n = min(nframes, len(loud.peak))
    peak[:n] = loud.peak[:n]
    # 一段輸出是前後兩格疊出來的，兩格都要壓。原本就超過上限的不會再往下壓。
    peak[:-1] = np.maximum(peak[:-1], peak[1:])
    with np.errstate(divide="ignore"):
        room = np.floor((CEILING_DB - 20 * np.log10(peak)) / STEP_DB)
    need = np.minimum(need, np.maximum(room, min(base, 0)))
    k = np.arange(nframes, dtype=float)
    a, r = k / ATTACK_FRAMES, k / RELEASE_FRAMES
    down = np.minimum.accumulate((need + a)[::-1])[::-1] - a
    up = np.minimum.accumulate(need - r) + r
    return np.floor(np.minimum(down, up) + 1e-6).astype(np.int64)


def boost_curve(loud, base, a, b, top):
    """
    a–b 這段另外加 0、1、2… 級之後各是多大聲。再加也幾乎不會變大聲（裡面有些
    瞬間已經到頂）就停，所以清單長度減一就是最多值得加幾級。
    """
    f0 = max(int((a - 3) * loud.rate / 1024), 0)
    f1 = min(int((b + 3) * loud.rate / 1024), len(loud.peak))
    i, j = np.searchsorted(loud.at, (a, b))
    talk = loud._talk()[i:j]
    if f1 <= f0 or not talk.any():
        return []
    # 只算這一段附近，不用每試一級就把整支重算一遍
    near = Loudness(loud.momentary[i:j], loud.peak[f0:f1], loud.rate,
                    loud.at[i:j] - f0 * 1024.0 / loud.rate)
    off, out = f0 * 1024.0 / loud.rate, []
    for k in range(top + 1):
        steps = frame_steps(near, f1 - f0, base, boost_steps(
            f1 - f0, loud.rate, [(a - off, b - off, k)]))
        m = (near.momentary + near._frame_db_at(steps * STEP_DB))[talk]
        level = float(10 * np.log10(np.mean(10 ** (m / 10))))
        if out and level - out[-1] < BOOST_YIELD * STEP_DB:
            break
        out.append(level)
    return out


def plan(loud, nframes, target):
    """找出讓整體響度最接近 target 的級數。回傳 (base, 每格級數, 預估響度)。"""
    now = loud.integrated()
    if now is None:
        raise GainError("這支幾乎沒有聲音，沒辦法調。")
    top = int(MAX_BOOST_DB / STEP_DB)
    first = int(np.clip(round((target - now) / STEP_DB), -top, top))
    if first <= 0:
        steps = frame_steps(loud, nframes, first)
        return first, steps, loud.integrated(steps * STEP_DB)
    # 大聲處被壓低之後整體會不夠大聲，所以一級一級往上試。每加一級要是大半都
    # 被壓回來，再加只是把大小聲的對比壓平，就停在這裡，寧可沒到目標。
    best = (0, np.zeros(nframes, np.int64), now)
    for base in range(1, top + 1):
        steps = frame_steps(loud, nframes, base)
        got = loud.integrated(steps * STEP_DB)
        if got - best[2] < MIN_YIELD * STEP_DB or \
                abs(got - target) >= abs(best[2] - target):
            break
        best = (base, steps, got)
    return best


def write_audio(q_dir, src):
    """
    只換音軌、不剪的寫法：把 src 放成 q_dir 的 audio.m4s，index.json 的 md5
    跟著改。回傳改動過的檔案（相對 cid 目錄）。
    """
    q_dir = Path(q_dir)
    dst = q_dir / "audio.m4s"
    shutil.copyfile(src, dst)
    changed = ["%s/audio.m4s" % q_dir.name]
    index_path = q_dir / "index.json"
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        reps = index.get("audio")
        if isinstance(reps, list) and reps and isinstance(reps[0], dict) \
                and "md5" in reps[0]:
            reps[0]["md5"] = TRIM.md5_file(dst)
            index_path.write_text(json.dumps(index, ensure_ascii=False,
                                             separators=(",", ":")),
                                  encoding="utf-8")
            changed.append("%s/index.json" % q_dir.name)
    return changed


def main():
    ap = argparse.ArgumentParser(description="調整緩存音軌的音量（不重新壓縮）")
    ap.add_argument("audio", help="audio.m4s")
    ap.add_argument("--target", type=float, help="目標響度（LUFS），例如 -18")
    ap.add_argument("--out", help="寫到這個新檔案；不給就只算")
    a = ap.parse_args()
    try:
        t = AacTrack(a.audio).scan()
        loud = measure(a.audio, t.rate)
        print("%d 格；響度 %s LUFS，峰值 %s dBFS" % (
            t.nframes, *("%.1f" % v if v is not None else "（無聲）"
                         for v in (loud.integrated(), loud.peak_db()))))
        if a.target is None:
            return 0
        base, steps, got = plan(loud, t.nframes, a.target)
        cut = steps < base
        print("加 %+.1f dB，預估 %.1f LUFS；%.1f%% 的時間為了不爆音少加了一點"
              "（最多少 %.1f dB）" % (base * STEP_DB, got, 100 * cut.mean(),
                                 (base - steps.min()) * STEP_DB))
        data, short = t.render(steps)
        if short:
            print("有 %d 處碰到格式的上下限，沒有調滿" % short)
        if a.out:
            if os.path.abspath(a.out) == os.path.abspath(a.audio):
                raise GainError("--out 不能是原檔。")
            Path(a.out).write_bytes(data)
            print("寫到 %s" % a.out)
    except GainError as e:
        print(e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
