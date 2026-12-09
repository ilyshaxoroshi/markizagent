#!/data/data/com.termux/files/usr/bin/env bash
# MarkizAgent installer for Android (Termux).
# Run from a clone of the repo:  bash install-termux.sh
# Or from anywhere in Termux:   bash <(curl -fsSL https://raw.githubusercontent.com/ilyshaxoroshi/markizagent/main/install-termux.sh)
set -eu

REPO_URL="https://github.com/ilyshaxoroshi/markizagent.git"
APP_DIR="$HOME/markizagent"

echo "==> MarkizAgent — Android (Termux) installer"

if ! command -v pkg >/dev/null 2>&1; then
    echo "error: this script must run inside Termux (Android)." >&2
    echo "Install Termux from https://termux.dev and run it again." >&2
    exit 1
fi

# Base tools. flac is needed by SpeechRecognition's Google encoder,
# termux-api provides termux-microphone-record for voice input.
echo "==> Installing Termux packages (python, git, curl, flac, termux-api)…"
pkg install -y python git curl flac termux-api

# NOTE: never `pip install --upgrade pip` in Termux — Termux patches pip to
# forbid installing/upgrading pip itself ("Installing pip is forbidden…").
# The pip bundled with Termux's python package is the right one.
python3 -m pip --version

# Work from a repo checkout if we are in one; otherwise clone.
if [ ! -f "pyproject.toml" ]; then
    if [ -d "$APP_DIR/.git" ]; then
        echo "==> Updating existing clone in $APP_DIR…"
        git -C "$APP_DIR" pull --ff-only
    else
        echo "==> Cloning MarkizAgent into $APP_DIR…"
        git clone "$REPO_URL" "$APP_DIR"
    fi
    cd "$APP_DIR"
fi

# Core deps only on Android (see pyproject.toml markers): Textual, Rich, httpx.
# Model calls use the built-in stdlib client; no Rust wheels are built.
echo "==> Installing MarkizAgent (core, pure-Python deps)…"
python3 -m pip install .

# Best-effort voice-to-text backend (Google). Never fail the install over it.
echo "==> Trying the optional SpeechRecognition package for voice input…"
python3 -m pip install SpeechRecognition \
    || echo "    (skipped — voice input will tell you it is unavailable)"

echo
echo "Done. Run:"
echo "  markizagent"
echo
echo "Notes:"
echo "  * Press F2 and pick a model, or configure a provider with F3 / a .env file."
echo "  * Voice (F4) needs the Termux:API Android app installed, plus network."
echo "  * If 'markizagent' is not found, reopen Termux so PATH refreshes."
