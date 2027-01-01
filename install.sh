#!/bin/sh
# HSC installer for Linux and macOS
#   ./install.sh               install to /usr/local  (asks for sudo if needed)
#   ./install.sh --uninstall   remove it
#   PREFIX=$HOME/.local ./install.sh    install just for you, no sudo
set -e

PREFIX="${PREFIX:-/usr/local}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BIN="$PREFIX/bin/hsc"
SHARE="$PREFIX/share/hsc"
MAGIC_FILE=/etc/magic
START="# >>> HSC magic >>>"
END="# <<< HSC magic <<<"
OS="$(uname -s)"
APPS="$PREFIX/share/applications"
MIME="$PREFIX/share/mime"

# Re-run with sudo if we can't write to the install location.
need_root() {
    target="$PREFIX"
    while [ ! -d "$target" ]; do target="$(dirname "$target")"; done
    if [ ! -w "$target" ] || { [ "$OS" = Linux ] && [ ! -w /etc ] && [ "$PREFIX" = /usr/local ]; }; then
        if [ "$(id -u)" -ne 0 ]; then
            echo "Need admin rights for $PREFIX - re-running with sudo..."
            exec sudo env PREFIX="$PREFIX" sh "$0" "$@"
        fi
    fi
}

remove_magic() {
    if [ -f "$MAGIC_FILE" ] && grep -qF "$START" "$MAGIC_FILE"; then
        tmp="$(mktemp)"
        awk -v s="$START" -v e="$END" '$0==s{skip=1} !skip{print} $0==e{skip=0}' "$MAGIC_FILE" > "$tmp"
        cat "$tmp" > "$MAGIC_FILE"
        rm -f "$tmp"
    fi
}

# Linux desktops (KDE, GNOME, ...): a .hsc file type and an "HSC" app entry,
# so double-clicking an archive opens the viewer. Best effort - never fatal.
refresh_desktop() {
    command -v update-mime-database >/dev/null 2>&1 && update-mime-database "$MIME" >/dev/null 2>&1
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" >/dev/null 2>&1
    return 0
}

install_desktop() {
    mkdir -p "$APPS" "$MIME/packages" || return 0
    cat > "$MIME/packages/hsc.xml" <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="application/x-hsc">
    <comment>HSC archive</comment>
    <magic priority="50"><match type="string" offset="0" value="HSC"/></magic>
    <glob pattern="*.hsc"/>
  </mime-type>
</mime-info>
XML
    cat > "$APPS/hsc.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=HSC
GenericName=Archive Viewer
Comment=Browse, preview and extract .hsc archives
Exec=$BIN view %f
Terminal=false
MimeType=application/x-hsc;
Categories=Utility;Archiving;Compression;
DESKTOP
    refresh_desktop
    # Make it the default for .hsc when installing just for this user
    if [ "$(id -u)" -ne 0 ] && command -v xdg-mime >/dev/null 2>&1; then
        xdg-mime default hsc.desktop application/x-hsc >/dev/null 2>&1 || true
    fi
}

if [ "$1" = "--uninstall" ]; then
    need_root "$@"
    rm -f "$BIN"
    rm -rf "$SHARE"
    rm -f "$APPS/hsc.desktop" "$MIME/packages/hsc.xml"
    [ "$OS" = Linux ] && refresh_desktop
    [ "$OS" = Linux ] && [ -w /etc ] && remove_magic
    echo "HSC removed."
    exit 0
fi

# --- Python check: HSC needs Python 3.8+
if ! command -v python3 >/dev/null 2>&1 || \
   ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
    echo "Python 3.8 or newer is required."
    if [ "$OS" = Darwin ]; then
        echo "  Install it with:  brew install python   (or from python.org)"
    else
        echo "  Install it with your package manager, e.g.:  sudo apt install python3"
    fi
    exit 1
fi

need_root "$@"

# --- install: hsc.py becomes the `hsc` command (its #! line runs it with python3)
mkdir -p "$PREFIX/bin" "$SHARE"
cp "$HERE/hsc.py" "$BIN"
chmod 755 "$BIN"
cp "$HERE/hsc.magic" "$SHARE/hsc.magic"

# --- teach `file` about .hsc (Linux; on macOS use: file -m $SHARE/hsc.magic x.hsc)
if [ "$OS" = Linux ] && [ -w /etc ]; then
    remove_magic
    { echo "$START"; cat "$HERE/hsc.magic"; echo "$END"; } >> "$MAGIC_FILE"
fi

[ "$OS" = Linux ] && install_desktop

echo "HSC installed: $BIN"
# Optional extras: passwords need 'cryptography', the viewer window needs tkinter
python3 -c 'import cryptography' 2>/dev/null || {
    echo "  Note: password-protected archives need the 'cryptography' package:"
    if [ "$OS" = Darwin ]; then echo "    python3 -m pip install cryptography"
    else echo "    sudo apt install python3-cryptography   (or: python3 -m pip install cryptography)"; fi
}
python3 -c 'import tkinter' 2>/dev/null || {
    echo "  Note: the viewer window (hsc view) needs tkinter:"
    if [ "$OS" = Darwin ]; then echo "    brew install python-tk"
    else echo "    sudo apt install python3-tk   (Fedora: sudo dnf install python3-tkinter)"; fi
}
case ":$PATH:" in
    *":$PREFIX/bin:"*) echo "Try it:  hsc --help" ;;
    *) echo "Note: $PREFIX/bin isn't on your PATH yet. Add this to your shell profile:"
       echo "  export PATH=\"$PREFIX/bin:\$PATH\"" ;;
esac
