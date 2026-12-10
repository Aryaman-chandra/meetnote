#!/usr/bin/env sh
# MeetNote one-line installer for macOS and Linux
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Aryaman-chandra/meetnote/main/scripts/install.sh | sh
#   curl -fsSL ... | sh -s -- v0.2.0-beta.1
set -eu

REPO="${MEETNOTE_REPO:-https://github.com/Aryaman-chandra/meetnote.git}"
REF="${1:-${MEETNOTE_REF:-main}}"
OS="$(uname -s)"

echo "==> Installing MeetNote (${REF}) on ${OS}..."

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if [ "$OS" = "Darwin" ]; then
    EXTRAS="local-stt,diarize-light,hotkey"
else
    EXTRAS="local-stt,diarize-light"
fi

echo "==> Installing meetnote[${EXTRAS}] via uv tool..."
uv tool install --force "meetnote[${EXTRAS}] @ git+${REPO}@${REF}"

export PATH="$HOME/.local/bin:$PATH"
echo "==> Initializing config & running diagnostics..."
meetnote config --init >/dev/null || true
meetnote doctor

echo ""
echo "MeetNote installed! Quick commands:"
echo "  meetnote ui       # Open the local Web GUI (http://127.0.0.1:8765)"
echo "  meetnote toggle   # Start / stop recording"
if [ "$OS" = "Darwin" ]; then
    echo "  meetnote hotkey   # Global shortcuts (Alt+Shift+R toggle, Alt+Shift+P pause, Alt+Shift+B mark)"
fi
