#!/bin/sh
# Install recollfox: index Firefox history with Recoll
set -e

REPO="https://raw.githubusercontent.com/blemli/recollfox/main"
INSTALL_DIR="$HOME/.local/share/recollfox"
SCRIPT="$INSTALL_DIR/recollfox.py"
DAYS="${RECOLLFOX_DAYS:-90}"  # how far back to index history (0 = everything)
case "$DAYS" in
    ''|*[!0-9]*) echo "RECOLLFOX_DAYS must be a number of days" >&2; exit 1 ;;
esac

echo "Installing recollfox..."

# Download export script
mkdir -p "$INSTALL_DIR"
curl -fsSL "$REPO/recollfox.py" -o "$SCRIPT"
chmod +x "$SCRIPT"

# Enable Recoll web queue indexing
mkdir -p "$HOME/.recoll"
if ! grep -q "processwebqueue" "$HOME/.recoll/recoll.conf" 2>/dev/null; then
    echo "processwebqueue = 1" >> "$HOME/.recoll/recoll.conf"
fi

# Install cron job (skip if already present)
if ! crontab -l 2>/dev/null | grep -q recollfox; then
    (crontab -l 2>/dev/null; echo "* * * * * $SCRIPT --days $DAYS") | crontab -
fi

# Initial export
"$SCRIPT" --days "$DAYS" --verbose

echo "Done! Firefox history will be indexed by Recoll every minute."
