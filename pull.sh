#!/usr/bin/env bash
# Pull EC2 discord-bot-commands back to local as a backup.
# Syncs all project files (excludes runtime data like .env, logs, temp files).
# Usage: ./pull.sh [file1 file2 ...] — specific files, or no args for full pull.

set -euo pipefail

EC2_HOST="ec2-user@54.183.66.94"
KEY="$(dirname "$0")/selfbot-key.pem"
REMOTE_DIR="/home/ec2-user/discord-bot-commands"
LOCAL_DIR="$(cd "$(dirname "$0")" && pwd)"

SSH_OPTS="-i $KEY -o StrictHostKeyChecking=no -o ConnectTimeout=10"

if [ $# -gt 0 ]; then
    # Pull specific files
    for f in "$@"; do
        echo "← Pulling $f"
        scp $SSH_OPTS "$EC2_HOST:$REMOTE_DIR/$f" "$LOCAL_DIR/$f"
    done
else
    # Full pull (exclude runtime/sensitive files)
    echo "← Full pull from EC2..."
    rsync -avz \
        -e "ssh $SSH_OPTS" \
        --exclude='.env' \
        --exclude='selfbot-key.pem' \
        --exclude='__pycache__/' \
        --exclude='.opus-prompt.tmp' \
        "$EC2_HOST:$REMOTE_DIR/" "$LOCAL_DIR/"
fi

echo "✓ Pull complete"
