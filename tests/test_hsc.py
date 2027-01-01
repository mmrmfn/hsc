"""Tests for HSC. Run with:  python -m unittest discover tests"""
import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HSC = os.path.join(HERE, "..", "hsc.py")


def run(*args):
    return subprocess.run([sys.executable, HSC, *args], capture_output=True, text=True)


def sensor_records(n=1500):
    """Fixed-size records like a lidar/IMU log: timestamp, counter, noisy readings."""
    rnd = random.Random(1)
    out, t = bytearray(), 1_000_000
    for i in range(n):
        t += 1000 + rnd.randint(-2, 2)
        out += struct.pack("<QH", t, i & 0xFFFF)
        for ch in range(8):
            out += struct.pack("<IH", 5000 + ch * 300 + rnd.randint(-20, 20), 40 + rnd.randint(-3, 3))
    return bytes(out)


SAMPLES = {
    "empty": b"",
    "one_byte": b"x",
    "repeated": b"A" * 5000,
    "text": b" ".join(random.Random(2).choice([b"map", b"lidar", b"truck", b"street"])
                      for _ in range(4000)),
    "random": random.Random(3).randbytes(20000),
    "sensor": sensor_records(),
}


class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, name):
        return os.path.join(self.dir, name)

    def roundtrip(self, name, data):
        src = self.path(name)
        with open(src, "wb") as f:
            f.write(data)
        r = run("c", src)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run("d", src + ".hsc", src + ".back")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(src + ".back", "rb") as f:
            self.assertEqual(f.read(), data, f"{name} did not round-trip")
        return os.path.getsize(src + ".hsc")

    def test_all_samples(self):
        for name, data in SAMPLES.items():
            with self.subTest(name):
                self.roundtrip(name, data)

    def test_sensor_data_compresses_well(self):
        size = self.roundtrip("sensor", SAMPLES["sensor"])
        self.assertLess(size, len(SAMPLES["sensor"]) * 0.5)

    def test_random_data_never_grows_much(self):
        # stored raw; the only overhead is the header and the file list
        size = self.roundtrip("random", SAMPLES["random"])
        self.assertLessEqual(size, len(SAMPLES["random"]) + 400)

    def test_header(self):
        self.roundtrip("sensor", SAMPLES["sensor"])
        with open(self.path("sensor.hsc"), "rb") as f:
            self.assertEqual(f.read(5), b"HSC\x21\x00")   # 2.1 archive, not encrypted

    def test_trace_matches_between_compress_and_decompress(self):
        src = self.path("s.bin")
        with open(src, "wb") as f:
            f.write(SAMPLES["sensor"][:4000])
        run("c", src, "--trace", "2000")
        with open(src + ".trace.txt") as f:
            c_trace = f.read()
        run("d", src + ".hsc", self.path("s.back"), "--trace", "2000")
        with open(src + ".hsc.trace.txt") as f:
            d_trace = f.read()
        self.assertEqual(c_trace, d_trace)
        self.assertIn("RECORD", c_trace)

    def test_bad_input(self):
        junk = self.path("junk.hsc")
        with open(junk, "wb") as f:
            f.write(b"not an hsc file")
        self.assertNotEqual(run("d", junk, self.path("out")).returncode, 0)
        self.assertFalse(os.path.exists(self.path("out")))
        self.assertNotEqual(run("d", self.path("missing.hsc")).returncode, 0)

    def test_opens_hsc_2_0_files(self):
        fixtures = os.path.join(HERE, "fixtures")
        out = self.path("hello2.out")
        r = run("d", os.path.join(fixtures, "hello-v2.hsc"), out)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(out, "rb") as a, open(os.path.join(fixtures, "hello.txt"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_opens_hsc_1_0_files(self):
        # A real HSC 1.0 file with lots of frequency ties - the case that broke
        # 1.0 decoding before the tie-break fix.
        fixtures = os.path.join(HERE, "fixtures")
        out = self.path("hello.out")
        r = run("d", os.path.join(fixtures, "hello-v1.hsc"), out)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(out, "rb") as a, open(os.path.join(fixtures, "hello.txt"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_help_and_version(self):
        self.assertIn("Usage", run("--help").stdout)
        self.assertIn("Usage", run("-h").stdout)
        self.assertIn("HSC", run("--version").stdout)


def make_tree(root):
    """A small project folder: nested dirs, an empty dir, an empty file, sensor data, noise."""
    os.makedirs(os.path.join(root, "proj", "logs", "deep"))
    os.makedirs(os.path.join(root, "proj", "empty"))
    files = {
        "proj/notes.txt": SAMPLES["text"][:3000],
        "proj/zero.dat": b"",
        "proj/logs/imu.bin": SAMPLES["sensor"][:20000],
        "proj/logs/deep/noise.bin": SAMPLES["random"][:3000],
    }
    for rel, data in files.items():
        with open(os.path.join(root, *rel.split("/")), "wb") as f:
            f.write(data)
    return files


def tree_contents(root):
    out = {}
    for dirpath, dirs, files in os.walk(root):
        for d in dirs:
            out[os.path.relpath(os.path.join(dirpath, d), root).replace(os.sep, "/") + "/"] = None
        for fn in files:
            p = os.path.join(dirpath, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root).replace(os.sep, "/")] = f.read()
    return out


class ArchiveTest(unittest.TestCase):
    """Shared setup: a temp folder holding the project tree from make_tree()."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.files = make_tree(self.dir)
        self.arc = os.path.join(self.dir, "proj.hsc")

    def tearDown(self):
        self.tmp.cleanup()

    def hsc(self, *args, ok=True, env=None):
        e = dict(os.environ, **(env or {}))
        r = subprocess.run([sys.executable, HSC, *args], capture_output=True, text=True,
                           cwd=self.dir, env=e)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r


class Archives(ArchiveTest):
    def test_folder_round_trip(self):
        self.hsc("c", "proj")
        self.hsc("d", "proj.hsc", "out")
        original = tree_contents(self.dir)
        restored = tree_contents(os.path.join(self.dir, "out"))
        expected = {k: v for k, v in original.items() if k.startswith("proj/")}
        self.assertEqual(restored, expected)        # every file, folder and empty folder

    def test_list_shows_tree_and_sha256_matches(self):
        self.hsc("c", "proj")
        listing = self.hsc("l", "proj.hsc").stdout
        for name in ("proj/", "logs/", "deep/", "empty/", "imu.bin", "noise.bin", "zero.dat"):
            self.assertIn(name, listing)
        sums = dict(reversed(line.split("  ", 1)) for line in
                    self.hsc("l", "proj.hsc", "--sha256").stdout.splitlines())
        for rel, data in self.files.items():
            self.assertEqual(sums[rel], hashlib.sha256(data).hexdigest(), rel)

    def test_extract_one_file(self):
        self.hsc("c", "proj")
        self.hsc("x", "proj.hsc", "proj/logs/imu.bin", "-o", "sel")
        got = tree_contents(os.path.join(self.dir, "sel"))
        self.assertEqual(got["proj/logs/imu.bin"], self.files["proj/logs/imu.bin"])
        self.assertNotIn("proj/notes.txt", got)

    def test_extract_a_folder(self):
        self.hsc("c", "proj")
        self.hsc("x", "proj.hsc", "proj/logs", "-o", "sel")
        got = tree_contents(os.path.join(self.dir, "sel"))
        self.assertIn("proj/logs/deep/noise.bin", got)
        self.assertNotIn("proj/notes.txt", got)

    def test_several_inputs_need_a_name(self):
        r = self.hsc("c", "proj/notes.txt", "proj/zero.dat", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.hsc("c", "proj/notes.txt", "proj/zero.dat", "-o", "two.hsc")
        self.assertIn("zero.dat", self.hsc("l", "two.hsc").stdout)

    def test_test_command_and_damage_detection(self):
        self.hsc("c", "proj")
        self.assertIn("all 4 files OK", self.hsc("t", "proj.hsc").stdout)
        with open(self.arc, "rb") as f:
            data = bytearray(f.read())
        data[60] ^= 0x01                              # inside the first file's data
        with open(self.arc, "wb") as f:
            f.write(data)
        r = self.hsc("t", "proj.hsc", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("FAILED", r.stdout)

    def test_refuses_to_overwrite_without_force(self):
        self.hsc("c", "proj")
        self.hsc("d", "proj.hsc", "out")
        self.assertNotEqual(self.hsc("d", "proj.hsc", "out", ok=False).returncode, 0)
        self.hsc("d", "proj.hsc", "out", "-f")

    def test_refuses_unsafe_paths(self):
        toc = {"hsc": "2.1", "entries": [{"path": "../evil.txt", "type": "file", "size": 0,
               "mtime": 0, "method": 0, "offset": 5, "length": 0, "sha256": ""}]}
        raw = __import__("zlib").compress(json.dumps(toc).encode())
        with open(os.path.join(self.dir, "evil.hsc"), "wb") as f:
            f.write(b"HSC\x21\x00" + raw + struct.pack(">QQ4s", 5, len(raw), b"HSCT"))
        r = self.hsc("x", "evil.hsc", "-o", "out", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "evil.txt")))


try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False


@unittest.skipUnless(HAVE_CRYPTO, "needs the 'cryptography' package")
class Passwords(ArchiveTest):
    def test_encrypted_round_trip_and_hidden_names(self):
        self.hsc("c", "proj", "-p", "-o", "secret.hsc", env={"HSC_PASSWORD": "hunter2"})
        with open(os.path.join(self.dir, "secret.hsc"), "rb") as f:
            raw = f.read()
        self.assertEqual(raw[:5], b"HSC\x21\x01")
        self.assertNotIn(b"imu.bin", raw)
        self.assertNotIn(self.files["proj/notes.txt"][:40], raw)
        self.hsc("d", "secret.hsc", "out", env={"HSC_PASSWORD": "hunter2"})
        got = tree_contents(os.path.join(self.dir, "out"))
        for rel, data in self.files.items():
            self.assertEqual(got[rel], data, rel)

    def test_wrong_or_missing_password(self):
        self.hsc("c", "proj", "--password=right", "-o", "secret.hsc")
        env = {"HSC_PASSWORD": ""}
        r = self.hsc("l", "secret.hsc", ok=False, env=env)
        self.assertIn("password-protected", r.stderr)
        r = self.hsc("l", "secret.hsc", "--password=wrong", ok=False)
        self.assertIn("wrong password", r.stderr)
        self.assertIn("imu.bin", self.hsc("l", "secret.hsc", "--password=right").stdout)

    def test_tampered_encrypted_data_is_rejected(self):
        self.hsc("c", "proj", "--password=right", "-o", "secret.hsc")
        p = os.path.join(self.dir, "secret.hsc")
        with open(p, "rb") as f:
            data = bytearray(f.read())
        data[80] ^= 0x01
        with open(p, "wb") as f:
            f.write(data)
        r = self.hsc("t", "secret.hsc", "--password=right", ok=False)
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
