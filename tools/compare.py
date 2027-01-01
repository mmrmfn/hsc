#!/usr/bin/env python3
"""
Compare the seven-model engine, diff-only, plain xz and column-regrouped xz.

    python3 tools/compare.py              built-in synthetic sensor data
    python3 tools/compare.py FILE...      your own files

Sizes are percent of the original (lower is better) and leave out HSC's
archive overhead. Every HSC and diff-only result is decompressed and checked.
"""
import io
import lzma
import math
import os
import random
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "..", "tests")]

import hsc
import hsc_diff
import test_hsc


def lidar(n=40000):
    r, out, t = random.Random(5), bytearray(), 10**12
    for i in range(n):
        t += 97656 + r.randrange(-50, 50)
        col = i % 1024
        rng = int(8000 + 3000 * math.sin(col / 90) + r.gauss(0, 12))
        out += struct.pack("<QHHIHHH", t, col, i % 64, rng,
                           int(600 + r.gauss(0, 25)), int(300 + r.gauss(0, 15)), 0)
    return bytes(out)


def imu(n=25000):
    r, out = random.Random(7), bytearray()
    for i in range(n):
        out += struct.pack("<I6f", i * 5,
                           *[math.sin(i / 200 + a) + r.gauss(0, .01) for a in range(6)])
    return bytes(out)


def csv(n=25000):
    r = random.Random(8)
    return "".join(f"{1700000000 + i},{20 + math.sin(i / 500) + r.gauss(0, .05):.3f},"
                   f"{r.randrange(40, 45)},OK\n" for i in range(n)).encode()


def seven_models(data):
    out = io.BytesIO()
    hsc.encode_stream(io.BytesIO(data), out)
    blob = out.getvalue()
    back = io.BytesIO()
    hsc.decode_stream(io.BytesIO(blob), back, len(data))
    assert back.getvalue() == data, "seven-model round trip failed"
    return len(blob)


def diff_only(data):
    blob = hsc_diff.compress(data)
    assert hsc_diff.decompress(blob) == data, "diff-only round trip failed"
    return len(blob)


def column_xz(data):
    k = hsc.detect_stride(data[:1 << 17])
    return len(lzma.compress(b"".join(data[i::k] for i in range(k)), preset=9))


def main(paths):
    if paths:
        sets = []
        for p in paths:
            with open(p, "rb") as f:
                sets.append((os.path.basename(p), f.read()))
    else:
        sets = [("test-suite records", test_hsc.sensor_records(20000)),
                ("synthetic lidar", lidar()),
                ("binary IMU floats", imu()),
                ("CSV sensor log", csv())]
    print(f"{'data':<24}{'bytes':>11}{'7 models':>10}{'diff-only':>11}{'xz':>8}{'column+xz':>11}")
    for name, d in sets:
        if not d:
            print(f"{name:<24}{0:>11}  (empty, skipped)")
            continue
        sizes = (seven_models(d), diff_only(d), len(lzma.compress(d, preset=9)), column_xz(d))
        a, b, c, e = (f"{s / len(d) * 100:.1f}%" for s in sizes)
        print(f"{name:<24}{len(d):>11,}{a:>10}{b:>11}{c:>8}{e:>11}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
