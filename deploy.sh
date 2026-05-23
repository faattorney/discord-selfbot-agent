#!/usr/bin/env bash
# Deploy local discord-bot-commands to EC2, keeping local as source of truth.
# Usage: ./deploy.sh [file1 file2 ...] — specific files, or no args for full sync.

set -euo pipefail

EC2_HOST="ec2-user@54.183.66.94"
KEY="$(dirname "$0")/selfbot-key.pem"
REMOTE_DIR="/home/ec2-user/discord-bot-commands"
LOCAL_DIR="$(cd "$(dirname "$0")" && pwd)"

SSH_OPTS="-i $KEY -o StrictHostKeyChecking=no -o ConnectTimeout=10"

if [ $# -gt 0 ]; then
    # Deploy specific files
    for f in "$@"; do
        echo "→ Uploading $f"
        scp $SSH_OPTS "$LOCAL_DIR/$f" "$EC2_HOST:$REMOTE_DIR/$f"
    done
else
    # Full sync (exclude .env, key, and local-only files)
    echo "→ Full sync to EC2..."
    rsync -avz --delete \
        -e "ssh $SSH_OPTS" \
        --exclude='.env' \
        --exclude='selfbot-key.pem' \
        --exclude='.git/' \
        --exclude='__pycache__/' \
        --exclude='.opus-prompt.tmp' \
        "$LOCAL_DIR/" "$EC2_HOST:$REMOTE_DIR/"
fi

echo "✓ Deploy complete"
