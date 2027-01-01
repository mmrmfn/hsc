#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
HSC diff-only: an experiment to compare against the seven-model engine.

No guessing models. Every byte is written as its difference from the byte one
record ago, using HSC's own range coder and record-size detection, with
separate statistics for each byte position in a record.

    python3 hsc_diff.py c input output.hsd
    python3 hsc_diff.py d output.hsd restored

The .hsd format is separate from .hsc and holds a single file. hsc.py is
unchanged.
"""
import io
import struct
import sys

import hsc

MAGIC = b"HSD1"
HEADER = struct.Struct(">4sHQ")          # magic, record size, original length


def compress(data: bytes) -> bytes:
    k = hsc.detect_stride(data[:1 << 17]) if data else 1
    out = io.BytesIO()
    out.write(HEADER.pack(MAGIC, k, len(data)))
    enc = hsc.Encoder(out)
    probs = [hsc.PROB_INIT] * (k * 256)
    for i, c in enumerate(data):
        prev = data[i - k] if i >= k else 0
        hsc.put_tree(enc, probs, (i % k) * 256, 8, (c - prev) & 255)
    enc.finish()
    return out.getvalue()


def decompress(blob: bytes) -> bytes:
    f = io.BytesIO(blob)
    magic, k, n = HEADER.unpack(f.read(HEADER.size))
    if magic != MAGIC or k < 1:
        raise ValueError("not an .hsd file")
    dec = hsc.Decoder(f)
    probs = [hsc.PROB_INIT] * (k * 256)
    out = bytearray()
    for i in range(n):
        prev = out[i - k] if i >= k else 0
        out.append((prev + hsc.get_tree(dec, probs, (i % k) * 256, 8)) & 255)
    return bytes(out)


def main(argv):
    if len(argv) != 3 or argv[0] not in ("c", "d"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    mode, src, dst = argv
    with open(src, "rb") as f:
        data = f.read()
    result = compress(data) if mode == "c" else decompress(data)
    with open(dst, "xb") as f:           # never overwrite
        f.write(result)
    print(f"{src} -> {dst}  ({len(data):,} -> {len(result):,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
