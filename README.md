# HSC

[![test](https://github.com/mmrmfn/hsc/actions/workflows/test.yml/badge.svg)](https://github.com/mmrmfn/hsc/actions/workflows/test.yml)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

**An archiver where seven models guess every byte, and only the winner gets written.**

HSC packs files and folders into `.hsc` archives. Every file's SHA-256 is
stored and checked, password protection is optional (AES-256), and an
Ark-style viewer lets you browse, preview and extract without unpacking
everything.

![The HSC viewer: folder tree on the left, file preview with its SHA-256 on the right](docs/viewer.png)

HSC's compression is built for sensor data: lidar scans, IMU logs, anything made of
fixed-size records. Each model tries to predict the next byte. If one is
right, HSC writes down *which model won*, which usually costs 1–2 bits instead
of 8. If none is right, it writes how far off the best guess was. For noisy
sensor readings that number is small, so it's cheap too.

```
$ hsc c scan.bin
HSC 2.1: scan.bin -> scan.bin.hsc  (174,000 -> 34,333 bytes, 19.7% of original)
  record stride: 58 bytes
  winners: RLE 0%, RECORD 68%, RECORD-TREND 4%, BYTE-TREND 0%, MATCH 2%, ORDER-2 1%, ORDER-1 0%, none (escape) 23%
  sha256: efc8d986879defdf87ecf60b9564cc8b91dd27c2af253cdc7f9e1b9691fb197e
```

## Results

| File | Original | gzip -9 | bzip2 -9 | xz -9 | **HSC 2.0** |
|---|---|---|---|---|---|
| Lidar-style records* | 2,144,000 | 1,095,783 | 821,694 | 714,340 | **608,394** |
| Garry's Mod save (`.sav`) | 233,785 | | | | **68,603** |
| English-like text | 915,807 | 136,870 | **88,600** | 114,960 | 220,491 |
| Random data | 300,000 | 300,079 | 301,781 | 300,072 | **300,014** (stored raw) |

\*Synthetic Ouster-style lidar records with realistic sensor noise. I'm still
collecting real-world benchmarks.

HSC 2.1 uses the same compression engine; each archive adds about 200 bytes
for its file list. HSC beats gzip, bzip2 and xz on record-structured data. It loses on plain
text, because general-purpose compressors are better at long repeated
phrases.

## How it works

For every byte, seven models each make a guess:

| # | Model | Guesses... |
|---|---|---|
| 0 | RLE | the same as the previous byte |
| 1 | RECORD | the same as this byte one record ago |
| 2 | RECORD-TREND | that the trend across records continues (delta) |
| 3 | BYTE-TREND | that the byte-to-byte trend continues |
| 4 | MATCH | "this 4-byte pattern happened before; what came next then?" |
| 5 | ORDER-2 | whatever last followed these 2 bytes |
| 6 | ORDER-1 | whatever last followed this byte |

- **Only the winner is written.** An adaptive binary range coder (the same
  kind LZMA uses) learns which model tends to win at each byte position, so
  a predictable winner costs a fraction of a bit.
- **The decoder replays the encoder.** It runs the same models, so
  "model 1 won" is enough for it to rebuild the byte.
- **The record size is auto-detected,** and each byte position within a
  record gets its own statistics.
- **Files are streamed,** so memory stays around 10 MB no matter how big
  the file is.
- **Data that won't compress** (video, zip, encrypted) is stored raw, with no
  compression overhead.

Want to watch it think? `--trace` logs the winner and every guess for each byte:

```
    offset  byte   winner                           guesses
      2704  3E '>'  ESCAPE (off by +4 from RECORD)   RLE=00  REC=3A  RTR=36  BTR=00  MAT=--  O2=36  O1=00
      2705  00 '.'  RECORD                           RLE=3E  REC=00* RTR=00* BTR=7C  MAT=00* O2=00* O1=00*
      2706  26 '&'  MATCH                            RLE=00  REC=37  RTR=41  BTR=C2  MAT=26* O2=26* O1=3E
```

## Install

Download the latest release for your OS:

| OS | Download | Install |
|---|---|---|
| **Windows** | [hsc-windows.zip](https://github.com/mmrmfn/hsc/releases/latest/download/hsc-windows.zip) | Unzip, double-click **install.cmd** |
| **macOS** | [hsc-macos.zip](https://github.com/mmrmfn/hsc/releases/latest/download/hsc-macos.zip) | Unzip, run `sh install.sh` |
| **Linux** | [hsc-linux.tar.gz](https://github.com/mmrmfn/hsc/releases/latest/download/hsc-linux.tar.gz) | Extract, run `sh install.sh` |
| Any | [hsc.py](https://github.com/mmrmfn/hsc/releases/latest/download/hsc.py) | No install: `python3 hsc.py c file` |

All of them need **Python 3.8+**. Older versions and release notes are on the
[Releases page](https://github.com/mmrmfn/hsc/releases).

- **Windows:** installs for your user only, no admin needed. Double-clicking
  a `.hsc` file opens the viewer. Right-clicking gives **Compress with HSC**
  (files and folders) and **Extract here (HSC)**. It also installs the
  `cryptography` package for passwords. `uninstall.cmd` removes it all.
- **macOS / Linux:** `PREFIX=$HOME/.local sh install.sh` installs just for
  you, without sudo. `sh install.sh --uninstall` removes it. On Linux it also
  registers `.hsc` with your desktop (KDE, GNOME…), so double-clicking opens
  the viewer, and it teaches `file` to recognize `.hsc` files.
- **Optional extras:** passwords need the `cryptography` package
  (`python -m pip install cryptography`, or `sudo apt install python3-cryptography`).
  The viewer needs tkinter, which is included with Python from python.org
  (Linux: `sudo apt install python3-tk`).

## Usage

```
hsc c <files/folders...> [-o out.hsc]    compress into one archive
hsc d <archive.hsc> [output]             extract everything (next to the archive)
hsc x <archive.hsc> [paths...] [-o dir]  extract some files or folders
hsc l <archive.hsc> [--sha256]           list the contents as a tree
hsc t <archive.hsc>                      test: check every file's SHA-256
hsc view [archive.hsc]                   open the viewer window
```

```
$ hsc c bluebird-drive/ -p -o bluebird-secret.hsc     # -p asks for a password
$ hsc l bluebird-secret.hsc
Password:
bluebird-secret.hsc  (HSC 2.1 archive, encrypted)
          Size        Packed  Ratio  Modified          Name
                                                       └── bluebird-drive/
                                                           ├── camera/
         1,100           988    90%  2026-12-31 20:18      │   └── front-0001.png
                                                           ├── lidar/
       174,000        34,157    20%  2026-12-31 20:18      │   ├── scan-0001.bin
       174,000        34,157    20%  2026-12-31 20:18      │   └── scan-0002.bin
                                                           └── notes/
           344           316    92%  2026-12-31 20:18          └── route.txt
  4 files, 4 folders: 341.3 KB -> 68.4 KB (20%)
$ hsc x bluebird-secret.hsc bluebird-drive/notes/route.txt
```

- **SHA-256:** every file's checksum is stored. Extracting verifies it and
  never leaves a bad file behind. `hsc t` tests a whole archive, and
  `hsc l --sha256` prints checksums in `sha256sum` format.
- **Passwords:** `-p` asks for one; `HSC_PASSWORD` works for scripts. Files
  *and* the file list are encrypted with AES-256-GCM, using a key derived from
  your password with scrypt. Without the password nobody can see the file
  names, and any tampering is detected. **A forgotten password can't be
  recovered.**
- **Safe extraction:** paths that try to escape the target folder (`../`) are
  refused, and existing files aren't overwritten unless you add `-f`.
- **Old files:** HSC 2.1 still opens single-file HSC 2.0 and 1.0 `.hsc` files.
- `--trace [N]` (when compressing or extracting a single file) logs which
  model won each byte.

## File format (v2.1)

| Bytes | Field |
|---|---|
| 3 | magic `HSC` |
| 1 | version `0x21` (high nibble = major, low = minor) |
| 1 | flags: bit 0 = password-protected |
| 19 | scrypt salt (16) + N/r/p settings (only if password-protected) |
| … | one blob per file: `[stride:2][range-coded data]`, or raw bytes if compressing didn't help |
| … | file list: zlib-compressed JSON with each path, size, time, SHA-256 and offset |
| 20 | footer: file-list offset (8), length (8), `HSCT` |

Each file is compressed on its own, so the viewer can preview or extract one
file without decoding the rest. With a password, every blob (including the
file list) is AES-256-GCM in 64 KB chunks, each authenticated, with the final
chunk marked so a cut-off blob can't pass as complete.

HSC 2.1 also reads HSC 2.0 (`0x20`, one file) and HSC 1.0 (`0x10`, Huffman)
files.

## Roadmap

- [x] Archives with folders, SHA-256 checksums, passwords and a viewer (2.1)
- [ ] Multi-byte match model (big win on text and game saves)
- [ ] Create and add to archives from the viewer
- [ ] Benchmarks on real lidar, IMU and camera data
- [ ] C or Rust port (Python runs at about 200 KB/s)
- [ ] Standalone builds that don't need Python

## Testing

```
python -m unittest discover -v tests
```
CI runs the tests, opens the viewer window, and runs all the installers on
Windows, macOS and Linux.

## Making a release

1. Bump `VERSION` in `hsc.py`, add `release-notes/vX.Y.md`, and push.
2. Either run `git tag vX.Y && git push origin vX.Y`, or go to
   **Actions → release → Run workflow** and enter `vX.Y`.

The [release workflow](.github/workflows/release.yml) builds the Windows,
macOS and Linux downloads, installs each one on its real OS, and publishes
the release only if all three pass. `tools/package.sh` builds the same
downloads locally.

## License

[GPL-3.0-or-later](LICENSE). You're free to use, change and share HSC. If you
distribute a modified version, you have to share its source under the same
license.
