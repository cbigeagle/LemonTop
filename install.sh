#!/usr/bin/env bash
# Install LemonTop on Ubuntu and put `lemontop` on your PATH. Safe to run repeatedly.
#
#   curl -fsSL https://raw.githubusercontent.com/cbigeagle/LemonTop/main/install.sh | bash
#
# Or, if you already cloned the repo:
#
#   ./install.sh
#
# Installs to ~/LemonTop (override with LEMONTOP_DIR=/opt/lemontop) and symlinks
# the launcher into ~/.local/bin. Nothing is installed system-wide except the
# apt prerequisites, and re-running just updates in place.
set -euo pipefail

REPO_URL="https://github.com/cbigeagle/LemonTop.git"
INSTALL_DIR="${LEMONTOP_DIR:-$HOME/LemonTop}"
BIN_DIR="$HOME/.local/bin"

# If this script is being run from inside an existing clone, install that clone
# rather than cloning a second copy somewhere else.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ] && [ -d "$SCRIPT_DIR/.git" ]; then
    INSTALL_DIR="$SCRIPT_DIR"
fi

echo "==> Checking prerequisites"
missing=()
command -v git >/dev/null || missing+=(git)
command -v python3 >/dev/null || missing+=(python3)
# ensurepip is the piece Debian/Ubuntu split out into python3-venv.
python3 -c 'import ensurepip' 2>/dev/null || missing+=(python3-venv)
if [ ${#missing[@]} -gt 0 ]; then
    echo "    installing: ${missing[*]}  (sudo required)"
    sudo apt-get update -qq
    sudo apt-get install -y "${missing[@]}"
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "LemonTop needs Python 3.10 or newer, found $(python3 -V)." >&2
    echo "On Ubuntu 20.04 install a newer Python (deadsnakes PPA or pyenv) first." >&2
    exit 1
fi

if [ -d "$INSTALL_DIR/.git" ]; then
    echo "==> Updating $INSTALL_DIR"
    git -C "$INSTALL_DIR" pull --ff-only
else
    echo "==> Cloning into $INSTALL_DIR"
    git clone --quiet "$REPO_URL" "$INSTALL_DIR"
fi

echo "==> Installing into $INSTALL_DIR/.venv"
[ -d "$INSTALL_DIR/.venv" ] || python3 -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
# Editable, so a later `git pull` is the whole update.
"$INSTALL_DIR/.venv/bin/python" -m pip install --quiet -e "$INSTALL_DIR"

echo "==> Linking into $BIN_DIR"
mkdir -p "$BIN_DIR"
ln -sf "$INSTALL_DIR/.venv/bin/lemontop" "$BIN_DIR/lemontop"

# Ubuntu's ~/.profile only adds ~/.local/bin to PATH if it existed at login, so
# a first-time install needs the entry written explicitly.
needs_reload=false
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        line='export PATH="$HOME/.local/bin:$PATH"'
        grep -qxF "$line" "$HOME/.bashrc" 2>/dev/null || echo "$line" >>"$HOME/.bashrc"
        needs_reload=true
        ;;
esac

"$BIN_DIR/lemontop" --help >/dev/null

echo
echo "LemonTop installed."
if [ "$needs_reload" = true ]; then
    echo "  Run this once to pick up the PATH change:  source ~/.bashrc"
fi
echo "  Try it:      lemontop --demo"
echo "  Live view:   lemontop"
echo "  Update:      $INSTALL_DIR/install.sh"
echo
echo "For the event log panel, grant journal access (needs a re-login):"
echo "  sudo usermod -aG systemd-journal \"\$USER\""
