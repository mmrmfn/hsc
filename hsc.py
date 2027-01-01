#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Jay
#
# HSC is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version. It is distributed WITHOUT ANY WARRANTY; see the LICENSE file.
"""
HSC 2.1 - "everybody guesses, the winner gets written" archiver.

Run `hsc --help` for usage. (Without the installer: `python3 hsc.py --help`.)

How it works
------------
For every byte, seven little models each guess what the byte will be:

    0  RLE           same as the previous byte
    1  RECORD        same as this byte one record ago   (sensor records repeat)
    2  RECORD-TREND  continues the trend across records (delta)
    3  BYTE-TREND    continues the trend byte-to-byte
    4  MATCH         "this 4-byte pattern happened before; what came next then?"
    5  ORDER-2       what last followed these 2 bytes
    6  ORDER-1       what last followed this 1 byte

If any model is right, we write only WHICH model won (usually ~1-2 bits,
because the coder learns who tends to win in each spot). If nobody is right
we write ESCAPE plus the error versus the RECORD guess - for noisy sensor
data that error is small, so it's cheap too.

The decoder runs the exact same models, so "model 2 won" is enough for it to
rebuild the byte. Everything is coded with an adaptive binary range coder
(the same kind LZMA/7-Zip uses), so bits can cost a fraction of a bit.

Record size ("stride") is auto-detected, so lidar/IMU/CAN-style fixed-size
records get their own per-byte-position statistics.

Streaming: memory use is constant (~10 MB) no matter how big the file is.

Archives (2.1): many files and folders per .hsc, each compressed on its own
with its SHA-256 stored, optional AES-256-GCM password encryption, and a file
list at the end so viewers can show the contents without decoding anything.
See "The .hsc 2.1 archive" below for the exact layout. Old single-file
2.0 and 1.0 .hsc files still open.
"""
import getpass
import hashlib
import heapq
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

VERSION = "2.1"
MAGIC = b"HSC"
EXT = ".hsc"
V1, V2, V21 = 0x10, 0x20, 0x21


# =====================================================================
#  HSC 1.0 decoder (Huffman) - kept so old .hsc files still open
# =====================================================================

def _v1_tree(freqs):
    # Number symbols only after dropping zero counts, exactly like the 1.0
    # encoder did - otherwise ties break differently and the tree won't match.
    used = sorted((s, f) for s, f in freqs.items() if f)
    heap = [(f, i, s) for i, (s, f) in enumerate(used)]
    heapq.heapify(heap)
    if len(heap) == 1:
        return (heap[0][2], heap[0][2])
    i = len(heap)
    while len(heap) > 1:
        f1, _, a = heapq.heappop(heap)
        f2, _, b = heapq.heappop(heap)
        heapq.heappush(heap, (f1 + f2, i, (a, b)))
        i += 1
    return heap[0][2]


def decompress_v1(blob: bytes) -> bytes:
    hdr = 8 + 1024
    (n,) = struct.unpack(">I", blob[4:8])
    freqs = {b: struct.unpack(">I", blob[8 + 4*b: 12 + 4*b])[0] for b in range(256)}
    if n == 0:
        return b""
    root = node = _v1_tree(freqs)
    out = bytearray()
    for byte in blob[hdr:]:
        for k in range(7, -1, -1):
            node = node[(byte >> k) & 1]
            if isinstance(node, int):
                out.append(node)
                if len(out) == n:
                    return bytes(out)
                node = root
    return bytes(out)


# =====================================================================
#  Range coder: codes single bits using adaptive probabilities
# =====================================================================

PROB_BITS = 11
PROB_ONE = 1 << PROB_BITS
PROB_INIT = PROB_ONE // 2
ADAPT = 4                      # lower = learns faster, higher = steadier
TOP = 1 << 24
MASK32 = 0xFFFFFFFF


class Encoder:
    def __init__(self, f):
        self.f = f
        self.low = 0
        self.range = MASK32
        self.cache = 0
        self.cache_size = 1
        self.out = bytearray()

    def bit(self, probs, i, b):
        p = probs[i]
        bound = (self.range >> PROB_BITS) * p
        if b:
            self.low += bound
            self.range -= bound
            probs[i] = p - (p >> ADAPT)
        else:
            self.range = bound
            probs[i] = p + ((PROB_ONE - p) >> ADAPT)
        while self.range < TOP:
            self.range <<= 8
            self._shift_low()

    def _shift_low(self):
        low = self.low
        if low < 0xFF000000 or low > MASK32:      # top byte is settled
            carry = low >> 32
            temp = self.cache
            while True:
                self.out.append((temp + carry) & 0xFF)
                temp = 0xFF
                self.cache_size -= 1
                if not self.cache_size:
                    break
            self.cache = (low >> 24) & 0xFF
            if len(self.out) >= 1 << 16:
                self.f.write(self.out)
                self.out.clear()
        self.cache_size += 1
        self.low = (low & 0x00FFFFFF) << 8

    def finish(self):
        for _ in range(5):
            self._shift_low()
        self.f.write(self.out)
        self.out.clear()


class Decoder:
    def __init__(self, f):
        self.f = f
        self.buf = b""
        self.pos = 0
        self.range = MASK32
        self.code = 0
        for _ in range(5):
            self.code = ((self.code << 8) | self._byte()) & MASK32

    def _byte(self):
        if self.pos >= len(self.buf):
            self.buf = self.f.read(1 << 16)
            self.pos = 0
            if not self.buf:
                return 0
        b = self.buf[self.pos]
        self.pos += 1
        return b

    def bit(self, probs, i):
        p = probs[i]
        bound = (self.range >> PROB_BITS) * p
        if self.code < bound:
            self.range = bound
            probs[i] = p + ((PROB_ONE - p) >> ADAPT)
            b = 0
        else:
            self.code -= bound
            self.range -= bound
            probs[i] = p - (p >> ADAPT)
            b = 1
        while self.range < TOP:
            self.range <<= 8
            self.code = ((self.code << 8) | self._byte()) & MASK32
        return b


def put_tree(enc, probs, base, nbits, value):
    """Code an nbits number one bit at a time; each bit gets its own learned probability."""
    m = 1
    for k in range(nbits - 1, -1, -1):
        b = (value >> k) & 1
        enc.bit(probs, base + m, b)
        m = (m << 1) | b


def get_tree(dec, probs, base, nbits):
    m = 1
    for _ in range(nbits):
        m = (m << 1) | dec.bit(probs, base + m)
    return m - (1 << nbits)


# =====================================================================
#  The guessing models
# =====================================================================

NAMES = ["RLE", "RECORD", "RECORD-TREND", "BYTE-TREND", "MATCH", "ORDER-2", "ORDER-1"]
ESC = 7                        # 7 models + escape = 8 symbols = 3 bits max
WIN_BITS = 22                  # 4 MB history window
WMASK = (1 << WIN_BITS) - 1
HASH_BITS = 18
MAX_STRIDE = 2048


class Models:
    def __init__(self, stride):
        self.k = stride
        self.win = bytearray(1 << WIN_BITS)
        self.i = 0
        self.o1 = bytearray(256)
        self.o2 = bytearray(65536)
        self.match = [-1] * (1 << HASH_BITS)
        self.last_win = [1] * stride                       # per byte-position
        self.p_pick = [PROB_INIT] * (stride * 8 * 8)       # (lane, last winner) -> who wins
        self.p_err = [PROB_INIT] * (stride * 256)          # (lane) -> escape error
        self.wins = [0] * 8                                # stats

    def guess(self):
        w, i, k = self.win, self.i, self.k
        b1 = w[(i - 1) & WMASK]
        b2 = w[(i - 2) & WMASK]
        b3 = w[(i - 3) & WMASK]
        b4 = w[(i - 4) & WMASK]
        bk = w[(i - k) & WMASK]
        b2k = w[(i - 2 * k) & WMASK]
        h = (((b4 << 24) | (b3 << 16) | (b2 << 8) | b1) * 2654435761 & MASK32) >> (32 - HASH_BITS)
        mp = self.match[h]
        g = (
            b1,                                            # RLE
            bk,                                            # RECORD
            (2 * bk - b2k) & 255,                          # RECORD-TREND
            (2 * b1 - b2) & 255,                           # BYTE-TREND
            w[mp & WMASK] if mp >= 0 and i - mp <= WMASK else -1,   # MATCH
            self.o2[(b2 << 8) | b1],                       # ORDER-2
            self.o1[b1],                                   # ORDER-1
        )
        return g, h, b1, b2, bk

    def commit(self, c, h, b1, b2, lane, win):
        i = self.i
        self.win[i & WMASK] = c
        self.o1[b1] = c
        self.o2[(b2 << 8) | b1] = c
        self.match[h] = i
        self.last_win[lane] = win
        self.wins[win] += 1
        self.i = i + 1


def encode_byte(m, enc, c):
    g, h, b1, b2, bk = m.guess()
    lane = m.i % m.k
    lw = m.last_win[lane]
    # Pick a winner. If last time's winner (for this byte position) is right
    # again, keep it - it's the cheapest thing to write.
    if lw < ESC and g[lw] == c:
        win = lw
    else:
        win = ESC
        for j in range(ESC):
            if g[j] == c:
                win = j
                break
    put_tree(enc, m.p_pick, (lane * 8 + lw) * 8, 3, win)
    if win == ESC:
        put_tree(enc, m.p_err, lane * 256, 8, (c - bk) & 255)
    m.commit(c, h, b1, b2, lane, win)
    return win, g, bk


def decode_byte(m, dec):
    g, h, b1, b2, bk = m.guess()
    lane = m.i % m.k
    lw = m.last_win[lane]
    win = get_tree(dec, m.p_pick, (lane * 8 + lw) * 8, 3)
    if win == ESC:
        c = (bk + get_tree(dec, m.p_err, lane * 256, 8)) & 255
    else:
        c = g[win]
        if c < 0:                     # MATCH had no guess: only a damaged stream picks it
            raise ArchiveError("the compressed data is damaged")
    m.commit(c, h, b1, b2, lane, win)
    return c, win, g, bk


def detect_stride(sample: bytes) -> int:
    """Find the record size: the shift where bytes most often equal the byte k back."""
    n = len(sample)
    best_k, scores = 1, {}
    for k in range(1, min(MAX_STRIDE, n // 4) + 1):
        x = int.from_bytes(sample[k:], "big") ^ int.from_bytes(sample[:-k], "big")
        scores[k] = x.to_bytes(n - k, "big").count(0) / (n - k)
    if not scores:
        return 1
    top = max(scores.values())
    for k in sorted(scores):                    # smallest k that's ~as good as the best
        if scores[k] >= 0.95 * top:
            best_k = k
            break
    return best_k


# =====================================================================
#  Streams: one file's bytes <-> stride + range-coded data
# =====================================================================

CHUNK = 1 << 20
SHORT = ["RLE", "REC", "RTR", "BTR", "MAT", "O2", "O1"]


def trace_line(pos, c, win, g, bk):
    """One line of the play-by-play: which model won this byte, and what everyone guessed."""
    ch = chr(c) if 32 <= c < 127 else "."
    if win == ESC:
        err = (c - bk) & 255
        err = err - 256 if err > 127 else err
        who = f"ESCAPE (off by {err:+d} from RECORD)"
    else:
        who = NAMES[win]
    guesses = " ".join(
        f"{SHORT[j]}={'--' if x < 0 else f'{x:02X}'}{'*' if x == c else ' '}"
        for j, x in enumerate(g))
    return f"{pos:>10}  {c:02X} '{ch}'  {who:<32} {guesses}\n"


def write_trace_header(trace, stride):
    trace.write(f"HSC {VERSION} trace - record stride {stride} bytes\n")
    trace.write("guesses marked * were right; the winner is the one that got written\n\n")
    trace.write(f"{'offset':>10}  byte   {'winner':<32} guesses\n")


def encode_stream(fin, fout, trace=None, trace_limit=None, progress=None):
    """Compress everything in fin to fout as [stride:2][range-coded bytes].
    Returns (models, sha256 hex of the input, number of input bytes)."""
    sha = hashlib.sha256()
    first = fin.read(CHUNK)
    stride = detect_stride(first[: 1 << 17]) if first else 1
    fout.write(struct.pack(">H", stride))
    m = Models(stride)
    enc = Encoder(fout)
    if trace:
        write_trace_header(trace, stride)
    pos = 0
    chunk = first
    while chunk:
        sha.update(chunk)
        for c in chunk:
            win, g, bk = encode_byte(m, enc, c)
            if trace and (trace_limit is None or pos < trace_limit):
                trace.write(trace_line(pos, c, win, g, bk))
            pos += 1
        if progress:
            progress(len(chunk))
        chunk = fin.read(CHUNK)
    enc.finish()
    return m, sha.hexdigest(), pos


def decode_stream(fin, fout, n, trace=None, trace_limit=None, progress=None, limit=None):
    """Read [stride:2][range-coded bytes] from fin and write the first n bytes
    (or only `limit` of them) to fout. Returns (models, sha256 hex of what was written)."""
    (stride,) = struct.unpack(">H", fin.read(2))
    m = Models(stride)
    dec = Decoder(fin)
    if trace:
        write_trace_header(trace, stride)
    sha = hashlib.sha256()
    stop = n if limit is None else min(n, limit)
    out = bytearray()
    for pos in range(stop):
        c, win, g, bk = decode_byte(m, dec)
        out.append(c)
        if trace and (trace_limit is None or pos < trace_limit):
            trace.write(trace_line(pos, c, win, g, bk))
        if len(out) >= CHUNK:
            sha.update(out)
            fout.write(out)
            if progress:
                progress(len(out))
            out.clear()
    sha.update(out)
    fout.write(out)
    if progress and out:
        progress(len(out))
    return m, sha.hexdigest()


def copy_stream(fin, fout, n=None, progress=None, limit=None):
    """Copy raw bytes (n of them, or everything), hashing as we go."""
    sha = hashlib.sha256()
    left = None if n is None else (n if limit is None else min(n, limit))
    while left is None or left > 0:
        chunk = fin.read(CHUNK if left is None else min(CHUNK, left))
        if not chunk:
            break
        sha.update(chunk)
        fout.write(chunk)
        if progress:
            progress(len(chunk))
        if left is not None:
            left -= len(chunk)
    return sha.hexdigest()


# =====================================================================
#  Password encryption: scrypt key + AES-256-GCM in 64 KB chunks
# =====================================================================
#
# Each stored blob (every file, and the file list) is encrypted on its own:
#   [8-byte random nonce prefix][chunk 0][chunk 1]...[final chunk]
# Chunk i is AES-256-GCM with nonce = prefix + i (32-bit), and its
# authenticated data says whether it is the final chunk, so blobs can't be
# truncated, reordered or mixed up without the tag check failing.

ENC_CHUNK = 1 << 16
TAG = 16
KDF_LOG_N, KDF_R, KDF_P = 15, 8, 1           # scrypt: N = 32768 (~32 MB, ~0.1 s)


class PasswordError(Exception):
    pass


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except ImportError:
        raise PasswordError(
            "password support needs the 'cryptography' package.\n"
            "  Install it with:  python -m pip install cryptography\n"
            "  (Debian/Ubuntu:   sudo apt install python3-cryptography)")


class Crypto:
    def __init__(self, password, salt, log_n=KDF_LOG_N, r=KDF_R, p=KDF_P):
        AESGCM = _aesgcm()
        if log_n > 20 or r > 32 or p > 16:
            raise PasswordError("archive asks for unreasonable key settings - refusing")
        key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=1 << log_n, r=r, p=p,
                             maxmem=256 * 1024 * 1024, dklen=32)
        self.aead = AESGCM(key)
        self.salt, self.params = salt, (log_n, r, p)

    @classmethod
    def new(cls, password):
        return cls(password, os.urandom(16))

    def header(self):
        return self.salt + bytes(self.params)

    @staticmethod
    def header_size():
        return 16 + 3

    @classmethod
    def from_header(cls, password, raw):
        return cls(password, raw[:16], raw[16], raw[17], raw[18])

    @staticmethod
    def _aad(i, final):
        return b"HSC21" + struct.pack(">IB", i, final)

    def seal(self, prefix, i, data, final):
        return self.aead.encrypt(prefix + struct.pack(">I", i), data, self._aad(i, final))

    def open(self, prefix, i, data, final):
        from cryptography.exceptions import InvalidTag
        try:
            return self.aead.decrypt(prefix + struct.pack(">I", i), data, self._aad(i, final))
        except InvalidTag:
            raise PasswordError("wrong password, or the archive is damaged")


class PlainWriter:
    """Writes a blob straight through, counting bytes."""
    def __init__(self, f):
        self.f, self.n = f, 0

    def write(self, data):
        self.f.write(data)
        self.n += len(data)

    def close(self):
        return self.n


class EncWriter:
    """Encrypts a blob chunk by chunk as it is written."""
    def __init__(self, f, crypto):
        self.f, self.c, self.i = f, crypto, 0
        self.prefix = os.urandom(8)
        self.buf = bytearray()
        f.write(self.prefix)
        self.n = len(self.prefix)

    def write(self, data):
        self.buf += data
        # Seal a chunk only once there is MORE than a chunk buffered, so the
        # last chunk (which gets the "final" flag) is always sealed in close().
        while len(self.buf) > ENC_CHUNK:
            self._seal(bytes(self.buf[:ENC_CHUNK]), 0)
            del self.buf[:ENC_CHUNK]

    def _seal(self, data, final):
        ct = self.c.seal(self.prefix, self.i, data, final)
        self.f.write(ct)
        self.n += len(ct)
        self.i += 1

    def close(self):
        self._seal(bytes(self.buf), 1)
        self.buf.clear()
        return self.n


class RegionReader:
    """Reads only [offset, offset+length) of a file. The lock lets several
    threads (e.g. the viewer's preview and an extraction) share one file."""
    def __init__(self, f, offset, length, lock=None):
        self.f, self.pos, self.end = f, offset, offset + length
        self.lock = lock or threading.Lock()

    def read(self, n=-1):
        left = self.end - self.pos
        if n < 0 or n > left:
            n = left
        if n <= 0:
            return b""
        with self.lock:
            self.f.seek(self.pos)
            data = self.f.read(n)
        self.pos += len(data)
        return data


class DecReader:
    """Decrypts a blob chunk by chunk as it is read."""
    def __init__(self, region, length, crypto):
        self.r, self.c, self.i = region, crypto, 0
        self.prefix = region.read(8)
        if len(self.prefix) != 8:
            raise PasswordError("archive is damaged (encrypted data cut short)")
        self.left = length - 8
        self.buf = b""
        self.done = False

    def _next(self):
        full = ENC_CHUNK + TAG
        final = 1 if self.left <= full else 0
        size = self.left if final else full
        ct = self.r.read(size)
        if len(ct) != size or size < TAG:
            raise PasswordError("archive is damaged (encrypted data cut short)")
        self.left -= size
        self.buf = self.c.open(self.prefix, self.i, ct, final)
        self.i += 1
        self.done = bool(final)

    def read(self, n=-1):
        out = bytearray()
        while n < 0 or len(out) < n:
            if not self.buf:
                if self.done:
                    break
                self._next()
                continue
            take = len(self.buf) if n < 0 else min(len(self.buf), n - len(out))
            out += self.buf[:take]
            self.buf = self.buf[take:]
        return bytes(out)


# =====================================================================
#  The .hsc 2.1 archive
# =====================================================================
#
#   [3] "HSC"  [1] version 0x21  [1] flags (bit 0 = encrypted)
#   [19] scrypt salt + params               (only if encrypted)
#   [..] one blob per file                  (encrypted if flagged)
#   [..] file list: zlib(JSON)              (encrypted if flagged)
#   [20] footer: file-list offset (8), length (8), "HSCT"
#
# A file blob is method 1: [stride:2][range-coded data], or method 0: raw
# bytes (used when compressing didn't help). Every file has its SHA-256.

FLAG_ENCRYPTED = 0x01
FOOTER = struct.Struct(">QQ4s")
FOOTER_MAGIC = b"HSCT"


class ArchiveError(Exception):
    pass


def safe_relpath(path):
    """Archive paths must be plain relative paths - no '..', no absolute paths,
    no drive letters - so extracting can never write outside the target folder."""
    p = path.replace("\\", "/")
    parts = p.split("/")
    if (not p or p.startswith("/") or any(x in ("", ".", "..") for x in parts)
            or ":" in parts[0]):
        raise ArchiveError(f"unsafe path in archive, refusing: {path!r}")
    return p


class ArchiveWriter:
    def __init__(self, path, password=None):
        self.path = path
        self.f = open(path, "wb")
        self.crypto = Crypto.new(password) if password else None
        self.entries = []
        self.names = set()
        flags = FLAG_ENCRYPTED if self.crypto else 0
        self.f.write(MAGIC + bytes([V21, flags]))
        if self.crypto:
            self.f.write(self.crypto.header())

    def _blob(self):
        return EncWriter(self.f, self.crypto) if self.crypto else PlainWriter(self.f)

    def _claim(self, name):
        name = safe_relpath(name)
        if name in self.names:
            raise ArchiveError(f"two inputs would both be stored as '{name}'")
        self.names.add(name)
        return name

    def add_dir(self, src, name):
        st = os.stat(src)
        self.entries.append({"path": self._claim(name), "type": "dir",
                             "mtime": int(st.st_mtime)})

    def add_file(self, src, name, trace=None, trace_limit=None, progress=None):
        name = self._claim(name)
        st = os.stat(src)
        with open(src, "rb") as fin, tempfile.SpooledTemporaryFile(max_size=64 << 20) as tmp:
            m, sha, n = encode_stream(fin, tmp, trace, trace_limit, progress)
            method = 1 if n and tmp.tell() < n else 0   # store raw if compressing didn't help
            offset = self.f.tell()
            w = self._blob()
            if method:
                tmp.seek(0)
                copy_stream(tmp, w)
            else:
                fin.seek(0)
                copy_stream(fin, w, n)
            length = w.close()
        e = {"path": name, "type": "file", "size": n, "mtime": int(st.st_mtime),
             "mode": st.st_mode & 0o777, "method": method, "stride": m.k if method else 0,
             "offset": offset, "length": length, "sha256": sha}
        self.entries.append(e)
        return e, (m if method else None)

    def close(self):
        toc = {"hsc": VERSION, "entries": self.entries}
        raw = zlib.compress(json.dumps(toc, separators=(",", ":")).encode("utf-8"), 9)
        offset = self.f.tell()
        w = self._blob()
        w.write(raw)
        length = w.close()
        self.f.write(FOOTER.pack(offset, length, FOOTER_MAGIC))
        self.f.close()

    def abort(self):
        self.f.close()
        try:
            os.remove(self.path)
        except OSError:
            pass


class Archive:
    """Opens any .hsc: a 2.1 archive, or an old single-file 2.0 / 1.0 file."""

    def __init__(self, path, password=None, ask_password=None):
        self.path = path
        self.f = open(path, "rb")
        self.lock = threading.Lock()
        try:
            self._open(password, ask_password)
        except Exception:
            self.f.close()
            raise

    def _open(self, password, ask_password):
        head = self.f.read(5)
        if len(head) < 4 or head[:3] != MAGIC:
            raise ArchiveError("not an .hsc file (bad magic bytes)")
        self.version = head[3]
        self.encrypted = False
        self.crypto = None
        name = os.path.basename(self.path)
        name = name[: -len(EXT)] if name.lower().endswith(EXT) and len(name) > len(EXT) else name + ".out"
        mtime = int(os.path.getmtime(self.path))
        if self.version >> 4 == 1:                       # HSC 1.0: Huffman, whole file
            self.f.seek(4)
            (n,) = struct.unpack(">I", self.f.read(4))
            self.entries = [{"path": name, "type": "file", "size": n, "mtime": mtime,
                             "method": "v1", "length": os.path.getsize(self.path)}]
        elif self.version == V2:                         # HSC 2.0: one file
            self.f.seek(4)
            stride, n = struct.unpack(">HQ", self.f.read(10))
            self.entries = [{"path": name, "type": "file", "size": n, "mtime": mtime,
                             "method": "v2", "stride": stride,
                             "length": os.path.getsize(self.path) - 14}]
        elif self.version == V21:
            if len(head) < 5:
                raise ArchiveError("archive is damaged (header cut short)")
            flags = head[4]
            self.encrypted = bool(flags & FLAG_ENCRYPTED)
            if self.encrypted:
                raw = self.f.read(Crypto.header_size())
                if password is None and ask_password:
                    password = ask_password()
                if not password:
                    raise PasswordError("this archive is password-protected")
                self.crypto = Crypto.from_header(password, raw)
            self.f.seek(0, os.SEEK_END)
            end = self.f.tell()
            if end < FOOTER.size:
                raise ArchiveError("archive is damaged (too short)")
            self.f.seek(end - FOOTER.size)
            toc_off, toc_len, magic = FOOTER.unpack(self.f.read(FOOTER.size))
            if magic != FOOTER_MAGIC or toc_off + toc_len > end:
                raise ArchiveError("archive is damaged or incomplete (no file list)")
            raw = self._reader(toc_off, toc_len).read()
            try:
                toc = json.loads(zlib.decompress(raw))
            except (zlib.error, ValueError):
                raise ArchiveError("archive is damaged (file list unreadable)")
            self.entries = toc["entries"]
            for e in self.entries:
                safe_relpath(e["path"])
        else:
            v = self.version
            raise ArchiveError(f"unsupported .hsc version {v >> 4}.{v & 0xF} "
                               f"(this is HSC {VERSION} - a newer HSC may open it)")
        self.files = [e for e in self.entries if e["type"] == "file"]
        self.dirs = [e for e in self.entries if e["type"] == "dir"]

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def _reader(self, offset, length):
        region = RegionReader(self.f, offset, length, self.lock)
        return DecReader(region, length, self.crypto) if self.crypto else region

    @property
    def total_size(self):
        return sum(e["size"] for e in self.files)

    @property
    def packed_size(self):
        return os.path.getsize(self.path)

    def legacy(self):
        return self.version != V21

    def extract_to(self, e, fout, progress=None, limit=None, trace=None, trace_limit=None):
        """Write entry e's bytes (or the first `limit`) to fout. Returns (sha256, models).
        Raises ArchiveError if the data is damaged or doesn't match its stored SHA-256."""
        try:
            return self._extract_to(e, fout, progress, limit, trace, trace_limit)
        except (ValueError, IndexError, KeyError, struct.error, zlib.error) as ex:
            raise ArchiveError(f"'{e['path']}' is damaged ({ex.__class__.__name__})") from ex

    def _extract_to(self, e, fout, progress, limit, trace, trace_limit):
        method = e["method"]
        m = None
        if method == "v1":
            with self.lock:
                self.f.seek(0)
                raw = self.f.read()
            data = decompress_v1(raw)
            if trace:
                trace.write("HSC 1.0 file (Huffman only) - no models to trace\n")
            data = data if limit is None else data[:limit]
            fout.write(data)
            if progress:
                progress(len(data))
            return hashlib.sha256(data).hexdigest(), None
        if method == "v2":
            r = RegionReader(self.f, 4, e["length"] + 10, self.lock)
            r.read(10)
            if e["stride"] == 0:
                if trace:
                    trace.write("file was stored raw (it didn't compress) - no models ran\n")
                return copy_stream(r, fout, e["size"], progress, limit), None
            stride = struct.pack(">H", e["stride"])
            r = _Prepend(stride, r)
            m, sha = decode_stream(r, fout, e["size"], trace, trace_limit, progress, limit)
            return sha, m
        r = self._reader(e["offset"], e["length"])
        if method == 1:
            m, sha = decode_stream(r, fout, e["size"], trace, trace_limit, progress, limit)
        else:
            if trace:
                trace.write("file was stored raw (it didn't compress) - no models ran\n")
            sha = copy_stream(r, fout, e["size"], progress, limit)
        if limit is None and e.get("sha256") and sha != e["sha256"]:
            raise ArchiveError(f"SHA-256 mismatch for '{e['path']}' - the archive is damaged")
        return sha, m

    def read_bytes(self, e, limit=None):
        buf = io.BytesIO()
        self.extract_to(e, buf, limit=limit)
        return buf.getvalue()

    def select(self, paths):
        """Entries matching the given paths (a folder selects everything inside it)."""
        if not paths:
            return list(self.entries)
        want = [p.replace("\\", "/").strip("/") for p in paths]
        chosen = [e for e in self.entries
                  if any(e["path"] == w or e["path"].startswith(w + "/") for w in want)]
        missing = [w for w in want if not any(
            e["path"] == w or e["path"].startswith(w + "/") for e in self.entries)]
        if missing:
            raise ArchiveError(f"not in the archive: {', '.join(missing)}")
        return chosen


class _Prepend:
    def __init__(self, head, r):
        self.head, self.r = head, r

    def read(self, n=-1):
        if self.head:
            h = self.head if n < 0 else self.head[:n]
            self.head = self.head[len(h):]
            if n < 0:
                return h + self.r.read()
            return h + (self.r.read(n - len(h)) if n > len(h) else b"")
        return self.r.read(n)


def extract_entries(arc, entries, dest, force=False, progress=None, log=None, rename=None):
    """Extract entries under folder dest (or to a single path via rename).
    Each file is written to a temporary name and only moved into place once its
    SHA-256 checks out."""
    dest = os.path.abspath(dest)
    files = [e for e in entries if e["type"] == "file"]
    targets = []
    for e in entries:
        out = rename if rename else os.path.join(dest, *safe_relpath(e["path"]).split("/"))
        targets.append((e, out))
    if not force:
        clash = [out for e, out in targets if e["type"] == "file" and os.path.exists(out)]
        if clash:
            raise FileExistsError(clash)
    for e, out in targets:
        if e["type"] == "dir":
            os.makedirs(out, exist_ok=True)
    for e, out in targets:
        if e["type"] != "file":
            continue
        parent = os.path.dirname(out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        part = out + ".hsc-part"
        try:
            with open(part, "wb") as fout:
                arc.extract_to(e, fout, progress)
            os.replace(part, out)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise
        try:
            os.utime(out, (e["mtime"], e["mtime"]))
            if "mode" in e and os.name != "nt":
                os.chmod(out, e["mode"])
        except OSError:
            pass
        if log:
            log(e, out)
    for e, out in targets:                  # folder times last (writing files changes them)
        if e["type"] == "dir":
            try:
                os.utime(out, (e["mtime"], e["mtime"]))
            except OSError:
                pass
    return targets


def gather_inputs(inputs):
    """Turn files/folders given on the command line into (source, archive name, is_dir)."""
    items = []
    for src in inputs:
        src = os.path.normpath(src)
        if not os.path.exists(src):
            raise ArchiveError(f"can't find '{src}' (check the name, and that you're in the right folder)")
        base = os.path.basename(os.path.abspath(src))
        if os.path.isfile(src):
            items.append((src, base, False))
            continue
        items.append((src, base, True))
        for root, dirs, files in os.walk(src):
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
            rel = os.path.relpath(root, src)
            prefix = base if rel == "." else base + "/" + rel.replace(os.sep, "/")
            for d in dirs:
                items.append((os.path.join(root, d), prefix + "/" + d, True))
            for fn in sorted(files):
                p = os.path.join(root, fn)
                if os.path.islink(p) or not os.path.isfile(p):
                    continue                      # skip symlinks and special files
                items.append((p, prefix + "/" + fn, False))
    return items


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def ratio(packed, size):
    return f"{packed / size * 100:.0f}%" if size else "-"


# =====================================================================
#  Command line
# =====================================================================

HELP = f"""\
HSC {VERSION} - an archiver where seven models guess every byte and only
the winner gets written. Built for sensor data.

Usage:
  hsc c <files/folders...> [-o out.hsc]  compress into one archive
  hsc d <archive.hsc> [output]           extract everything (next to the archive)
  hsc x <archive.hsc> [paths...] [-o dir] extract some files (to the current folder)
  hsc l <archive.hsc>                    list what's inside, as a tree
  hsc t <archive.hsc>                    test: check every file's SHA-256
  hsc view [archive.hsc]                 open the viewer window

Options:
  -o, --output PATH   archive to create (c) or folder to extract into (x)
  -p, --password      use a password (asks for it; or set HSC_PASSWORD)
  --password=SECRET   give the password directly (visible in shell history!)
  -f, --force         overwrite existing files when extracting
  --sha256            with l: print SHA-256 checksums (sha256sum format)
  --trace [N]         with c/d on one file: log which model won each byte
  -h, --help          show this help
  -v, --version       show the version

Examples:
  hsc c scan.bin                       -> scan.bin.hsc
  hsc c logs/ notes.txt -o trip.hsc    folders and files in one archive
  hsc c photos/ -p                     encrypted with a password (AES-256)
  hsc l trip.hsc                       see the folder tree, sizes and ratios
  hsc x trip.hsc logs/day1.bin         pull out just one file
  hsc t trip.hsc                       verify nothing is damaged
  hsc d old.hsc                        also opens HSC 1.0 and 2.0 files

Every file's SHA-256 is stored and checked automatically when extracting.
Passwords encrypt the files AND the file list, using AES-256-GCM with an
scrypt-derived key. There is no way to recover a forgotten password."""


def usage_error(msg):
    print(f"hsc: {msg}", file=sys.stderr)
    print("Try 'hsc --help' for usage.", file=sys.stderr)
    return 2


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    return 1


COMMANDS = ("c", "d", "x", "l", "t", "view")


def parse_args(argv):
    opts = {"output": None, "password": None, "ask_password": False, "force": False,
            "sha256": False, "trace": False, "trace_limit": None, "selftest": False}
    pos, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            pos += argv[i + 1:]
            break
        if a in ("-o", "--output"):
            if i + 1 >= len(argv):
                raise ValueError(f"{a} needs a path after it")
            opts["output"] = argv[i + 1]
            i += 2
            continue
        if a.startswith("--output="):
            opts["output"] = a.split("=", 1)[1]
        elif a in ("-p", "--password"):
            opts["ask_password"] = True
        elif a.startswith("--password="):
            opts["password"] = a.split("=", 1)[1]
        elif a in ("-f", "--force"):
            opts["force"] = True
        elif a == "--sha256":
            opts["sha256"] = True
        elif a == "--selftest":
            opts["selftest"] = True
        elif a == "--trace":
            opts["trace"] = True
            if i + 1 < len(argv) and argv[i + 1].isdigit():
                opts["trace_limit"] = int(argv[i + 1])
                i += 1
        elif a.startswith("-") and len(a) > 1:
            raise ValueError(f"unknown option '{a}'")
        else:
            pos.append(a)
        i += 1
    return pos, opts


def password_for_reading(opts):
    """Password to open an archive: --password=, then HSC_PASSWORD, then ask (if we can)."""
    if opts["password"] is not None:
        return lambda: opts["password"]
    if os.environ.get("HSC_PASSWORD"):
        return lambda: os.environ["HSC_PASSWORD"]
    def ask():
        if not sys.stdin.isatty():
            return None
        return getpass.getpass("Password: ")
    return ask


def password_for_writing(opts):
    if opts["password"] is not None:
        return opts["password"]
    if not opts["ask_password"]:
        return None
    if os.environ.get("HSC_PASSWORD"):
        return os.environ["HSC_PASSWORD"]
    if not sys.stdin.isatty():
        raise PasswordError("-p needs a terminal to ask for the password (or set HSC_PASSWORD)")
    while True:
        p1 = getpass.getpass("New password: ")
        if not p1:
            print("The password can't be empty.")
            continue
        if getpass.getpass("Repeat password: ") == p1:
            return p1
        print("Passwords didn't match - try again.")


def open_archive(path, opts):
    if not os.path.isfile(path):
        raise ArchiveError(f"can't find '{path}' (check the name, and that you're in the right folder)")
    try:
        return Archive(path, ask_password=password_for_reading(opts))
    except PasswordError as e:
        if "protected" in str(e):
            raise PasswordError("this archive is password-protected - use -p (asks), "
                                "--password=..., or set HSC_PASSWORD")
        raise


def cmd_compress(pos, opts):
    inputs = list(pos)
    out = opts["output"]
    # Old 2.0 form: hsc c input out.hsc
    if out is None and len(inputs) >= 2 and inputs[-1].lower().endswith(EXT) \
            and not os.path.isdir(inputs[-1]):
        out = inputs.pop()
    if not inputs:
        return usage_error("no file given - e.g. hsc c myfile")
    if out is None:
        if len(inputs) > 1:
            return usage_error("several inputs need an archive name - add -o name.hsc")
        out = os.path.normpath(inputs[0]).rstrip("/\\") + EXT
    items = gather_inputs(inputs)
    if any(os.path.abspath(s) == os.path.abspath(out) for s, _, _ in items):
        return fail("the archive can't contain itself - pick another output name")
    files = [it for it in items if not it[2]]
    single = len(items) == 1 and files
    if opts["trace"] and not single:
        return usage_error("--trace works when compressing a single file")
    password = password_for_writing(opts)

    trace_path = inputs[0] + ".trace.txt"
    trace = open(trace_path, "w", encoding="utf-8") if opts["trace"] else None
    w = ArchiveWriter(out, password)
    models = None
    try:
        for src, name, is_dir in items:
            if is_dir:
                w.add_dir(src, name)
                continue
            e, models = w.add_file(src, name, trace, opts["trace_limit"])
            if not single:
                print(f"  {e['path']}  ({human(e['size'])}"
                      f"{', stored raw' if not e['method'] and e['size'] else ''})")
        w.close()
    except BaseException:
        w.abort()
        raise
    finally:
        if trace:
            trace.close()
            print(f"  trace written to {trace_path}")

    size_in = sum(os.path.getsize(s) for s, _, d in items if not d)
    size_out = os.path.getsize(out)
    lock = ", encrypted" if password else ""
    if single:
        e = w.entries[0]
        msg = f"HSC {VERSION}: {inputs[0]} -> {out}  ({size_in:,} -> {size_out:,} bytes"
        if size_in:
            msg += f", {size_out / size_in * 100:.1f}% of original"
        print(msg + lock + ")")
        if models and models.i:
            print(f"  record stride: {models.k} bytes")
            print("  winners: " + ", ".join(
                f"{name} {models.wins[j] / models.i * 100:.0f}%"
                for j, name in enumerate(NAMES + ["none (escape)"]) if models.wins[j]))
        elif e["size"]:
            print("  (data doesn't compress - stored raw)")
        print(f"  sha256: {e['sha256']}")
    else:
        ndirs = sum(1 for it in items if it[2])
        print(f"HSC {VERSION}: {plural(len(files), 'file')}, {plural(ndirs, 'folder')} -> {out}  "
              f"({size_in:,} -> {size_out:,} bytes, {ratio(size_out, size_in)} of original{lock})")
    return 0


def report_clash(clash):
    shown = "\n  ".join(clash[:5]) + ("\n  ..." if len(clash) > 5 else "")
    return fail(f"these already exist (use -f to overwrite):\n  {shown}")


def cmd_decompress(pos, opts):
    if len(pos) > 2:
        return usage_error("too many arguments (put quotes around names with spaces)")
    src = pos[0]
    with open_archive(src, opts) as arc:
        single = len(arc.files) == 1 and not arc.dirs
        trace = None
        if opts["trace"]:
            if not single:
                return usage_error("--trace works on archives holding a single file")
            trace = open(src + ".trace.txt", "w", encoding="utf-8")
        try:
            if single:
                # One file: second argument is the output file name (2.0 behaviour)
                e = arc.files[0]
                dst = pos[1] if len(pos) == 2 else os.path.join(os.path.dirname(src) or ".", e["path"])
                if os.path.abspath(dst) == os.path.abspath(src):
                    return fail("input and output are the same file")
                if os.path.exists(dst) and not opts["force"]:
                    return report_clash([dst])
                part = dst + ".hsc-part"
                try:
                    with open(part, "wb") as fout:
                        arc.extract_to(e, fout, trace=trace, trace_limit=opts["trace_limit"])
                    os.replace(part, dst)
                finally:
                    if os.path.exists(part):
                        os.remove(part)
                print(f"HSC {VERSION}: {src} -> {dst}  ({os.path.getsize(src):,} -> "
                      f"{os.path.getsize(dst):,} bytes)" + (" - SHA-256 OK" if e.get("sha256") else ""))
                return 0
            dest = pos[1] if len(pos) == 2 else (os.path.dirname(src) or ".")
            return _extract_report(arc, arc.entries, dest, opts, src)
        finally:
            if trace:
                trace.close()
                print(f"  trace written to {src}.trace.txt")


def _extract_report(arc, entries, dest, opts, src):
    try:
        extract_entries(arc, entries, dest, opts["force"],
                        log=lambda e, out: print(f"  {e['path']}"))
    except FileExistsError as ex:
        return report_clash(ex.args[0])
    n = sum(1 for e in entries if e["type"] == "file")
    print(f"HSC {VERSION}: extracted {plural(n, 'file')} from {src} into {os.path.abspath(dest)} - all SHA-256 OK")
    return 0


def cmd_extract(pos, opts):
    src, paths = pos[0], pos[1:]
    with open_archive(src, opts) as arc:
        entries = arc.select(paths)
        return _extract_report(arc, entries, opts["output"] or ".", opts, src)


def tree_rows(entries):
    """Sort entries into a folder tree: yields (depth, name, entry or None, is_dir, prefix)."""
    root = {}
    for e in entries:
        node = root
        parts = e["path"].split("/")
        for p in parts[:-1]:
            node = node.setdefault(p + "/", {})
        key = parts[-1] + ("/" if e["type"] == "dir" else "")
        node = node.setdefault(key, {})
        node[None] = e
    rows = []

    def walk(node, prefix):
        kids = sorted((k for k in node if k is not None),
                      key=lambda k: (not k.endswith("/"), k.lower()))
        for i, k in enumerate(kids):
            last = i == len(kids) - 1
            rows.append((prefix + ("└── " if last else "├── "), k, node[k].get(None)))
            walk(node[k], prefix + ("    " if last else "│   "))
    walk(root, "")
    return rows


def cmd_list(pos, opts):
    src = pos[0]
    with open_archive(src, opts) as arc:
        if opts["sha256"]:
            for e in arc.files:
                print(f"{e.get('sha256') or '-' * 64}  {e['path']}")
            return 0
        kind = {0x10: "HSC 1.0 file", V2: "HSC 2.0 file"}.get(arc.version, "HSC 2.1 archive")
        print(f"{src}  ({kind}{', encrypted' if arc.encrypted else ''})")
        print(f"  {'Size':>12}  {'Packed':>12}  {'Ratio':>5}  {'Modified':<16}  Name")
        for branch, name, e in tree_rows(arc.entries):
            if e and e["type"] == "file":
                mod = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["mtime"]))
                print(f"  {e['size']:>12,}  {e['length']:>12,}  {ratio(e['length'], e['size']):>5}  "
                      f"{mod:<16}  {branch}{name}")
            else:
                print(f"  {'':>12}  {'':>12}  {'':>5}  {'':<16}  {branch}{name}")
        total = arc.total_size
        print(f"  {plural(len(arc.files), 'file')}, {plural(len(arc.dirs), 'folder')}: {human(total)} -> "
              f"{human(arc.packed_size)} ({ratio(arc.packed_size, total)})")
    return 0


class _Null:
    def write(self, data):
        pass


def cmd_test(pos, opts):
    src = pos[0]
    bad = 0
    with open_archive(src, opts) as arc:
        for e in arc.files:
            try:
                arc.extract_to(e, _Null())
                print(f"  OK      {e['path']}" + ("" if e.get("sha256") else "  (old format: no checksum stored)"))
            except ArchiveError as ex:
                bad += 1
                print(f"  FAILED  {e['path']} - {ex}")
    if bad:
        return fail(f"{bad} of {len(arc.files)} files are damaged")
    print(f"HSC {VERSION}: {src} - all {plural(len(arc.files), 'file')} OK")
    return 0


def main(argv):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    if not argv or any(a in ("-h", "--help", "/?") for a in argv):
        print(HELP)
        return 0
    if argv[0] in ("-v", "--version"):
        print(f"HSC {VERSION}")
        return 0
    try:
        pos, opts = parse_args(argv)
    except ValueError as e:
        return usage_error(str(e))
    if not pos:
        return usage_error("missing command - e.g. hsc c myfile")
    cmd = pos.pop(0)
    if cmd not in COMMANDS:
        # Common slip: `hsc file.sav` with no command. Suggest the right one.
        guess = "d" if cmd.lower().endswith(EXT) else "c"
        word = "extract" if guess == "d" else "compress"
        return usage_error(f"missing c or d - to {word} it, run: hsc {guess} {' '.join([cmd] + pos)}")
    if cmd == "view":
        return run_viewer(pos[0] if pos else None, opts)
    if not pos:
        return usage_error(f"no file given - e.g. hsc {cmd} myfile")
    try:
        return {"c": cmd_compress, "d": cmd_decompress, "x": cmd_extract,
                "l": cmd_list, "t": cmd_test}[cmd](pos, opts)
    except (ArchiveError, PasswordError) as e:
        return fail(str(e))
    except KeyboardInterrupt:
        return fail("interrupted")


# =====================================================================
#  Viewer window (hsc view) - Ark-style browsing, preview and extraction
# =====================================================================

PREVIEW_TEXT = 64 * 1024          # bytes of a file to show as text/hex
PREVIEW_IMAGE = 8 * 1024 * 1024   # largest image to decode for preview
IMAGE_EXT = (".png", ".gif", ".ppm", ".pgm")


def looks_like_text(data):
    if not data:
        return True
    if b"\x00" in data[:4096]:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        if e.start > len(data) - 4:          # only cut off mid-character at the end
            return True
    printable = sum(1 for b in data[:4096] if 32 <= b < 127 or b in (9, 10, 13))
    return printable / min(len(data), 4096) > 0.9


def hexdump(data, limit=16 * 1024):
    lines = []
    for off in range(0, min(len(data), limit), 16):
        row = data[off:off + 16]
        hx = " ".join(f"{b:02x}" for b in row)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{off:08x}  {hx:<47}  {asc}")
    return "\n".join(lines)


def open_with_default_app(path):
    if sys.platform.startswith("win"):
        os.startfile(path)                                   # noqa: (Windows only)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def run_viewer(path=None, opts=None):
    opts = opts or {}
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox, simpledialog
    except ImportError:
        return fail("the viewer needs tkinter, which this Python doesn't have.\n"
                    "  Windows/macOS: reinstall Python from python.org (tkinter is included)\n"
                    "  Debian/Ubuntu: sudo apt install python3-tk\n"
                    "  Fedora:        sudo dnf install python3-tkinter\n"
                    "  Homebrew:      brew install python-tk")
    import queue
    import threading

    root = tk.Tk()
    root.title(f"HSC {VERSION}")
    root.geometry("1040x640")
    root.minsize(700, 420)
    style = ttk.Style(root)
    if sys.platform.startswith("linux") and "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("Treeview", rowheight=22)

    def icon(kind):
        img = tk.PhotoImage(width=16, height=16)
        if kind == "dir":
            img.put("#d9a441", to=(1, 3, 7, 5))
            img.put("#e8b64c", to=(1, 5, 15, 14))
            img.put("#c48f2c", to=(1, 13, 15, 14))
        else:
            img.put("#b9c2cc", to=(3, 1, 13, 15))
            img.put("#ffffff", to=(4, 2, 12, 14))
            for y in (5, 8, 11):
                img.put("#8a96a3", to=(5, y, 11, y + 1))
        return img
    icons = {"dir": icon("dir"), "file": icon("file")}

    state = {"arc": None, "nodes": {}, "preview_job": 0, "image": None, "tmpdir": None,
             "busy": False}
    jobs = queue.Queue()

    # ---------------- layout
    bar = ttk.Frame(root, padding=(6, 6, 6, 2))
    bar.pack(fill="x")
    buttons = {}
    for key, text in (("open", "Open…"), ("all", "Extract All…"), ("sel", "Extract Selected…"),
                      ("test", "Test"), ("sha", "Copy SHA-256")):
        buttons[key] = ttk.Button(bar, text=text)
        buttons[key].pack(side="left", padx=(0, 6))
    lock = ttk.Label(bar, text="", foreground="#a05a00")
    lock.pack(side="right")

    panes = ttk.PanedWindow(root, orient="horizontal")
    panes.pack(fill="both", expand=True, padx=6, pady=4)

    left = ttk.Frame(panes)
    cols = ("size", "packed", "ratio", "modified")
    tree = ttk.Treeview(left, columns=cols, selectmode="extended")
    tree.heading("#0", text="Name", anchor="w")
    for c, text, w, anchor in (("size", "Size", 78, "e"), ("packed", "Packed", 78, "e"),
                               ("ratio", "Ratio", 48, "e"), ("modified", "Modified", 112, "w")):
        tree.heading(c, text=text, anchor=anchor)
        tree.column(c, width=w, anchor=anchor, stretch=False)
    tree.column("#0", width=230, stretch=True)
    ysb = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=ysb.set)
    tree.pack(side="left", fill="both", expand=True)
    ysb.pack(side="right", fill="y")
    panes.add(left, weight=3)

    right = ttk.Frame(panes, padding=(8, 0, 0, 0))
    title = ttk.Label(right, text="Select a file to preview it", font=("TkDefaultFont", 11, "bold"))
    title.pack(anchor="w")
    info = ttk.Label(right, text="", justify="left", wraplength=460)
    info.pack(anchor="w", pady=(2, 2))
    sha_var = tk.StringVar()
    sha_entry = ttk.Entry(right, textvariable=sha_var, state="readonly", font=("TkFixedFont", 9))
    sha_entry.pack(fill="x", pady=(0, 6))
    body = ttk.Frame(right)
    body.pack(fill="both", expand=True)
    text = tk.Text(body, wrap="word", font=("TkFixedFont", 10), relief="flat",
                   background="#fbfbfb", borderwidth=1, highlightthickness=0)
    tsb = ttk.Scrollbar(body, orient="vertical", command=text.yview)
    hsb = ttk.Scrollbar(body, orient="horizontal", command=text.xview)
    text.configure(yscrollcommand=tsb.set, xscrollcommand=hsb.set, state="disabled")
    image_label = ttk.Label(body, anchor="center")
    panes.add(right, weight=4)

    status = ttk.Frame(root, padding=(6, 2, 6, 6))
    status.pack(fill="x")
    status_text = ttk.Label(status, text="Open an .hsc archive to see what's inside.")
    status_text.pack(side="left")
    progress = ttk.Progressbar(status, length=180, mode="determinate")

    # ---------------- helpers
    def set_text(content, wrap="word"):
        image_label.pack_forget()
        for w in (text, tsb, hsb):
            w.pack_forget()
        if wrap == "none":                      # hex view: keep columns, scroll sideways
            hsb.pack(side="bottom", fill="x")
        tsb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        text.configure(state="normal", wrap=wrap)
        text.delete("1.0", "end")
        text.insert("1.0", content)
        text.configure(state="disabled")

    def set_image(img):
        for w in (text, tsb, hsb):
            w.pack_forget()
        state["image"] = img
        image_label.configure(image=img)
        image_label.pack(fill="both", expand=True)

    def run_bg(work, done, total=None, long=True):
        """Run work(report) in a thread; done(result_or_exception) back on the UI thread.
        Long jobs (extract, test, open) block other long jobs; previews don't."""
        if total:
            progress.configure(maximum=max(total, 1), value=0)
            progress.pack(side="right")
        if long:
            state["busy"] = True

        def report(n):
            jobs.put(("progress", n))

        def go():
            try:
                res = work(report)
            except BaseException as ex:          # hand every error back to the UI
                res = ex
            jobs.put(("done", (done, res, long)))
        threading.Thread(target=go, daemon=True).start()

    def poll():
        try:
            while True:
                kind, val = jobs.get_nowait()
                if kind == "progress":
                    progress.step(val)
                else:
                    done, res, was_long = val
                    if was_long:
                        progress.pack_forget()
                        state["busy"] = False
                    done(res)
        except queue.Empty:
            pass
        root.after(50, poll)

    def ask_password():
        box = {}

        def prompt():
            box["p"] = simpledialog.askstring(
                "Password", f"{os.path.basename(state.get('opening', ''))} is password-protected.\n\nPassword:",
                show="•", parent=root)
        prompt()
        return box.get("p")

    def selected_entries():
        arc = state["arc"]
        paths = set()
        for iid in tree.selection():
            paths.add(iid)
        return arc.select(sorted(paths)) if paths else []

    # ---------------- loading an archive
    def load(p):
        if state["arc"]:
            state["arc"].close()
            state["arc"] = None
        tree.delete(*tree.get_children())
        state["opening"] = p
        password = opts.get("password") or os.environ.get("HSC_PASSWORD")
        while True:
            try:
                arc = Archive(p, password=password, ask_password=ask_password)
                break
            except PasswordError as ex:
                if "protected" in str(ex):
                    status_text.configure(text="No password given.")
                    return
                if "wrong password" in str(ex) and messagebox.askretrycancel(
                        "Wrong password", "That password didn't work. Try again?", parent=root):
                    password = None
                    continue
                messagebox.showerror("Can't open archive", str(ex), parent=root)
                return
            except (ArchiveError, OSError) as ex:
                messagebox.showerror("Can't open archive", str(ex), parent=root)
                return
        state["arc"] = arc
        root.title(f"{os.path.basename(p)} - HSC {VERSION}")
        lock.configure(text="Encrypted · AES-256" if arc.encrypted else "")
        nodes = {}

        def ensure_dir(path, e=None):
            if path in nodes:
                if e:
                    nodes[path] = e
                return
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            if parent:
                ensure_dir(parent)
            nodes[path] = e
            tree.insert(parent, "end", iid=path, text=" " + path.rsplit("/", 1)[-1],
                        image=icons["dir"], values=("", "", "", ""), open=not parent)

        ordered = sorted(arc.entries, key=lambda e: (e["path"].count("/"), e["type"] != "dir",
                                                     e["path"].lower()))
        for e in ordered:
            if e["type"] == "dir":
                ensure_dir(e["path"], e)
        for e in sorted(arc.files, key=lambda e: e["path"].lower()):
            parent = e["path"].rsplit("/", 1)[0] if "/" in e["path"] else ""
            if parent:
                ensure_dir(parent)
            mod = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["mtime"]))
            tree.insert(parent, "end", iid=e["path"], text=" " + e["path"].rsplit("/", 1)[-1],
                        image=icons["file"],
                        values=(human(e["size"]), human(e["length"]),
                                ratio(e["length"], e["size"]), mod))
            nodes[e["path"]] = e
        state["nodes"] = nodes
        kind = {0x10: "HSC 1.0 file", V2: "HSC 2.0 file"}.get(arc.version, "HSC 2.1 archive")
        status_text.configure(
            text=f"{kind} · {len(arc.files)} files, {len(arc.dirs)} folders · "
                 f"{human(arc.total_size)} packed into {human(arc.packed_size)} "
                 f"({ratio(arc.packed_size, arc.total_size)})")
        title.configure(text="Select a file to preview it")
        info.configure(text="")
        sha_var.set("")
        set_text("")
        first = next(iter(sorted(arc.files, key=lambda e: e["path"].lower())), None)
        pick = os.environ.get("HSC_SELFTEST_SELECT") if opts.get("selftest") else None
        target = pick if pick in nodes else (first["path"] if first else None)
        if target:
            tree.see(target)
            tree.selection_set(target)

    # ---------------- preview
    def on_select(_evt=None):
        arc = state["arc"]
        sel = tree.selection()
        if not arc or len(sel) != 1:
            return
        e = state["nodes"].get(sel[0])
        if e is None or e["type"] == "dir":
            kids = [x for x in arc.files if x["path"].startswith(sel[0] + "/")]
            title.configure(text=sel[0].rsplit("/", 1)[-1] + "/")
            info.configure(text=f"Folder · {len(kids)} files · {human(sum(x['size'] for x in kids))}")
            sha_var.set("")
            set_text("")
            return
        title.configure(text=e["path"].rsplit("/", 1)[-1])
        how = {1: "compressed", 0: "stored raw", "v1": "HSC 1.0 Huffman", "v2": "HSC 2.0"}.get(e["method"], "")
        extra = f" · record stride {e['stride']}" if e.get("stride") else ""
        info.configure(text=f"{e['path']}\n{human(e['size'])} → {human(e['length'])} "
                            f"({ratio(e['length'], e['size'])}) · {how}{extra}")
        sha_var.set(f"SHA-256  {e['sha256']}" if e.get("sha256") else "SHA-256  (not stored in old .hsc formats)")
        state["preview_job"] += 1
        job = state["preview_job"]
        is_image = e["path"].lower().endswith(IMAGE_EXT) and e["size"] <= PREVIEW_IMAGE
        limit = None if is_image else PREVIEW_TEXT
        set_text("Decoding preview…")

        def work(report):
            return arc.read_bytes(e, limit=limit)

        def done(res):
            if job != state["preview_job"]:
                return                                 # user already clicked something else
            state["previewed"] = not isinstance(res, BaseException)
            if isinstance(res, BaseException):
                set_text(f"Couldn't preview this file:\n{res}")
                return
            if is_image:
                try:
                    import base64
                    set_image(tk.PhotoImage(data=base64.b64encode(res)))
                    return
                except tk.TclError:
                    pass
            cut = f"\n\n… (showing the first {human(len(res))} of {human(e['size'])})" \
                if len(res) < e["size"] else ""
            if looks_like_text(res):
                set_text(res.decode("utf-8", errors="replace") + cut)
            else:
                set_text(hexdump(res) + (f"\n\n… (hex view of the first {human(min(len(res), 16384))})"
                                         if e["size"] > 16384 else ""), wrap="none")
        run_bg(work, done, long=False)

    # ---------------- actions
    def do_open():
        p = filedialog.askopenfilename(parent=root, title="Open HSC archive",
                                       filetypes=[("HSC archives", "*.hsc"), ("All files", "*")])
        if p:
            load(p)

    def do_extract(entries, label):
        arc = state["arc"]
        if not arc or not entries or state["busy"]:
            return
        dest = filedialog.askdirectory(parent=root, title=f"Extract {label} to…",
                                       initialdir=os.path.dirname(arc.path))
        if not dest:
            return
        force = False
        try:
            extract_entries_check(arc, entries, dest)
        except FileExistsError as ex:
            n = len(ex.args[0])
            if not messagebox.askyesno("Files already exist",
                                       f"{n} file(s) already exist there. Overwrite them?", parent=root):
                return
            force = True
        total = sum(e["size"] for e in entries if e["type"] == "file")
        status_text.configure(text=f"Extracting {label}…")

        def work(report):
            return extract_entries(arc, entries, dest, force=force, progress=report)

        def done(res):
            if isinstance(res, BaseException):
                messagebox.showerror("Extraction failed", str(res), parent=root)
                status_text.configure(text="Extraction failed.")
                return
            n = sum(1 for e in entries if e["type"] == "file")
            status_text.configure(text=f"Extracted {n} files to {dest} · all SHA-256 checksums OK")
        run_bg(work, done, total)

    def do_test():
        arc = state["arc"]
        if not arc or state["busy"]:
            return
        status_text.configure(text="Testing…")

        def work(report):
            bad = []
            for e in arc.files:
                try:
                    arc.extract_to(e, _Null(), progress=report)
                except ArchiveError as ex:
                    bad.append(f"{e['path']}: {ex}")
            return bad

        def done(res):
            if isinstance(res, BaseException):
                messagebox.showerror("Test failed", str(res), parent=root)
            elif res:
                messagebox.showerror("Damaged files", "\n".join(res[:20]), parent=root)
                status_text.configure(text=f"{len(res)} damaged files")
            else:
                msg = f"All {len(arc.files)} files are OK"
                msg += " (SHA-256 verified)." if arc.version == V21 else " (old format: no checksums stored)."
                status_text.configure(text=msg)
                messagebox.showinfo("Test passed", msg, parent=root)
        run_bg(work, done, arc.total_size)

    def do_copy_sha():
        arc = state["arc"]
        if not arc:
            return
        lines = [f"{e['sha256']}  {e['path']}" for e in selected_entries()
                 if e["type"] == "file" and e.get("sha256")]
        if lines:
            root.clipboard_clear()
            root.clipboard_append("\n".join(lines))
            status_text.configure(text=f"Copied {len(lines)} SHA-256 checksum(s) to the clipboard")

    def on_double(_evt=None):
        arc = state["arc"]
        sel = tree.selection()
        if not arc or len(sel) != 1 or state["busy"]:
            return
        e = state["nodes"].get(sel[0])
        if not e or e["type"] != "file":
            return
        if state["tmpdir"] is None:
            state["tmpdir"] = tempfile.mkdtemp(prefix="hsc-view-")
        out = os.path.join(state["tmpdir"], *e["path"].split("/"))
        status_text.configure(text=f"Opening {e['path']}…")

        def work(report):
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as f:
                arc.extract_to(e, f, progress=report)
            return out

        def done(res):
            if isinstance(res, BaseException):
                messagebox.showerror("Can't open file", str(res), parent=root)
                return
            status_text.configure(text=f"Opened {e['path']} (temporary copy)")
            try:
                open_with_default_app(res)
            except OSError as ex:
                messagebox.showerror("Can't open file", str(ex), parent=root)
        run_bg(work, done, e["size"])

    buttons["open"].configure(command=do_open)
    buttons["all"].configure(command=lambda: do_extract(state["arc"].entries if state["arc"] else [], "everything"))
    buttons["sel"].configure(command=lambda: do_extract(selected_entries() if state["arc"] else [], "selection"))
    buttons["test"].configure(command=do_test)
    buttons["sha"].configure(command=do_copy_sha)
    tree.bind("<<TreeviewSelect>>", on_select)
    tree.bind("<Double-1>", on_double)
    tree.bind("<Return>", on_double)

    def on_close():
        if state["arc"]:
            state["arc"].close()
        if state["tmpdir"]:
            import shutil
            shutil.rmtree(state["tmpdir"], ignore_errors=True)
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)

    def first_layout():
        root.update_idletasks()
        try:
            panes.sashpos(0, int(panes.winfo_width() * 0.52))
        except tk.TclError:
            pass
    right.bind("<Configure>", lambda ev: info.configure(wraplength=max(ev.width - 20, 200)))
    root.after(60, first_layout)

    poll()
    if path:
        root.after(10, lambda: load(path))
    if opts.get("selftest"):
        # CI/screenshot mode: load, let the preview render, report and close.
        def finish():
            arc = state["arc"]
            ok = bool(arc) and state.get("previewed", False)
            print(f"viewer selftest: {'OK' if ok else 'FAILED'} - "
                  f"{len(arc.files) if arc else 0} files, preview "
                  f"{'shown' if ok else 'missing'}")
            state["selftest_ok"] = ok
            on_close()
        root.after(int(os.environ.get("HSC_SELFTEST_MS", "2500")), finish)
    root.mainloop()
    return 0 if state.get("selftest_ok", True) else 1


def extract_entries_check(arc, entries, dest):
    """Raise FileExistsError listing files that extracting would overwrite."""
    dest = os.path.abspath(dest)
    clash = [os.path.join(dest, *e["path"].split("/")) for e in entries if e["type"] == "file"]
    clash = [p for p in clash if os.path.exists(p)]
    if clash:
        raise FileExistsError(clash)


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:              # e.g. `hsc l big.hsc | head` - stop quietly
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
