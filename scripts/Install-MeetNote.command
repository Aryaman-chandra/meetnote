#!/usr/bin/env bash
# MeetNote Double-Click Installer for macOS (zero git / Xcode CLI tools required!)
# Creates a clickable /Applications/MeetNote.app (Menu Bar tray + Web GUI + Global Hotkeys)
set -euo pipefail

# Release workflow stamps MEETNOTE_REF and MEETNOTE_WHEEL_URL for each release tag
REPO_SLUG="${MEETNOTE_REPO_SLUG:-Aryaman-chandra/meetnote}"
REF="${1:-${MEETNOTE_REF:-main}}"
WHEEL_URL="${MEETNOTE_WHEEL_URL:-}"

echo "============================================================"
echo "  MeetNote Installer for macOS"
echo "  Local Meeting Recorder, Timestamped Notes & Menu Bar App"
echo "============================================================"
echo ""
echo "Installing version: ${REF}"
echo "This takes about 1-2 minutes on first install..."
echo ""

# Ensure Homebrew paths are visible when launched from Finder
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if command -v brew >/dev/null 2>&1; then
    if ! command -v ffmpeg >/dev/null 2>&1; then
        echo "==> Installing ffmpeg via Homebrew..."
        brew install ffmpeg || true
    fi
    if ! brew list --cask blackhole-2ch >/dev/null 2>&1; then
        echo "==> Installing BlackHole 2ch (for system speaker audio capture)..."
        brew install --cask blackhole-2ch || brew install blackhole-2ch || true
    fi
else
    echo "==> Tip: Install Homebrew (https://brew.sh) then run 'brew install ffmpeg blackhole-2ch'"
    echo "    for full system speaker capture on macOS."
fi

if [ -n "$WHEEL_URL" ]; then
    PKG_URL="$WHEEL_URL"
elif [[ "$REF" =~ ^v[0-9] ]]; then
    PKG_URL="https://github.com/${REPO_SLUG}/archive/refs/tags/${REF}.tar.gz"
else
    PKG_URL="https://github.com/${REPO_SLUG}/archive/refs/heads/${REF}.tar.gz"
fi

echo "==> Installing MeetNote from ${PKG_URL}..."
uv tool install --force "meetnote[local-stt,diarize-light,hotkey,tray] @ ${PKG_URL}"

MEETNOTE_BIN="$(command -v meetnote || echo "$HOME/.local/bin/meetnote")"
"$MEETNOTE_BIN" config --init >/dev/null || true

# Create clickable /Applications/MeetNote.app bundle
APP_DIR="/Applications/MeetNote.app"
if [ ! -w "/Applications" ]; then
    APP_DIR="$HOME/Applications/MeetNote.app"
fi

echo "==> Creating clickable app bundle at ${APP_DIR}..."
mkdir -p "${APP_DIR}/Contents/MacOS"

cat > "${APP_DIR}/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>MeetNote</string>
    <key>CFBundleDisplayName</key>
    <string>MeetNote</string>
    <key>CFBundleIdentifier</key>
    <string>com.meetnote.app</string>
    <key>CFBundleVersion</key>
    <string>0.2.0</string>
    <key>CFBundleExecutable</key>
    <string>MeetNote</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>LSUIElement</key>
    <true/>
</dict>
PLIST

cat > "${APP_DIR}/Contents/MacOS/MeetNote" <<LAUNCHER
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$HOME/.local/bin:\$PATH"
exec "${MEETNOTE_BIN}" tray
LAUNCHER
chmod +x "${APP_DIR}/Contents/MacOS/MeetNote"

echo ""
echo "==> Running quick audio check:"
"$MEETNOTE_BIN" doctor || true

echo ""
echo "============================================================"
echo "  MeetNote installed at: ${APP_DIR}"
echo "  Launching MeetNote now (check your macOS menu bar)!"
echo "============================================================"
open "${APP_DIR}" || ("$MEETNOTE_BIN" tray &)
