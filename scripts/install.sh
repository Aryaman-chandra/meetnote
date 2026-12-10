#!/usr/bin/env sh
# MeetNote one-line installer for macOS and Linux (zero git required!)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Aryaman-chandra/meetnote/main/scripts/install.sh | sh
#   curl -fsSL ... | sh -s -- v0.2.0-beta.2
set -eu

REPO_SLUG="${MEETNOTE_REPO_SLUG:-Aryaman-chandra/meetnote}"
REF="${1:-${MEETNOTE_REF:-main}}"
WHEEL_URL="${MEETNOTE_WHEEL_URL:-}"
OS="$(uname -s)"

echo "==> Installing MeetNote (${REF}) on ${OS}..."

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if [ "$OS" = "Darwin" ]; then
    EXTRAS="local-stt,diarize-light,hotkey,tray"
else
    EXTRAS="local-stt,diarize-light"
fi

if [ -n "$WHEEL_URL" ]; then
    PKG_URL="$WHEEL_URL"
else
    case "$REF" in
        v[0-9]*) PKG_URL="https://github.com/${REPO_SLUG}/archive/refs/tags/${REF}.tar.gz" ;;
        *)       PKG_URL="https://github.com/${REPO_SLUG}/archive/refs/heads/${REF}.tar.gz" ;;
    esac
fi

echo "==> Installing meetnote[${EXTRAS}] from ${PKG_URL}..."
uv tool install --force "meetnote[${EXTRAS}] @ ${PKG_URL}"

export PATH="$HOME/.local/bin:$PATH"
echo "==> Initializing config & running diagnostics..."
meetnote config --init >/dev/null || true
meetnote doctor

echo ""
echo "MeetNote installed! Quick commands:"
echo "  meetnote ui       # Open the local Web GUI (http://127.0.0.1:8765)"
echo "  meetnote toggle   # Start / stop recording"
if [ "$OS" = "Darwin" ]; then
    echo "  meetnote tray     # Launch Menu Bar icon + Web GUI + Global Hotkeys"
fi
