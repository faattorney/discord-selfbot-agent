#!/bin/bash
# Deploy Discord selfbot to AWS EC2
# Usage: ./deploy-aws.sh <ec2-ip> [ssh-key-path]
#
# Prerequisites:
#   1. Launch a t3.micro (or t4g.micro for ARM) on AWS
#      - Amazon Linux 2023 or Ubuntu 22.04
#      - Security group: allow SSH (port 22) from your IP only
#      - No other ports needed (bot connects outbound only)
#   2. Note the public IP and your SSH key path
#   3. Run this script from your Mac

set -e

SERVER="${1:?Usage: $0 <ec2-ip> [ssh-key-path]}"
KEY="${2:-~/.ssh/id_rsa}"
REMOTE_USER="ec2-user"  # "ubuntu" for Ubuntu AMI
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=== Deploying Discord Selfbot to $SERVER ==="

# Upload project files
echo "[1/5] Uploading project files..."
ssh -i "$KEY" "$REMOTE_USER@$SERVER" "mkdir -p ~/discord-bot-commands"
rsync -avz -e "ssh -i $KEY" \
    --exclude='.opus-prompt.tmp' \
    --exclude='owner-messages.jsonl' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    "$PROJECT_DIR/" "$REMOTE_USER@$SERVER:~/discord-bot-commands/"

# Install dependencies
echo "[2/5] Installing dependencies..."
ssh -i "$KEY" "$REMOTE_USER@$SERVER" << 'EOF'
# Install Python + pip
if command -v dnf &>/dev/null; then
    sudo dnf install -y python3 python3-pip
elif command -v apt &>/dev/null; then
    sudo apt update && sudo apt install -y python3 python3-pip
fi

# Install discord.py-self
pip3 install --user discord.py-self

# Install hermes
if ! command -v hermes &>/dev/null; then
    curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
fi
EOF

# Configure AWS credentials for Bedrock
echo "[3/5] Setting up AWS credentials..."
echo ""
echo "You need to configure AWS credentials on the server."
echo "Options:"
echo "  A) IAM Instance Role (recommended — attach to EC2, no keys needed)"
echo "  B) Access keys in ~/.aws/credentials"
echo ""
echo "If using instance role, attach a role with bedrock:InvokeModel permission."
echo "If using keys, run: ssh -i $KEY $REMOTE_USER@$SERVER 'aws configure'"
echo ""

# Set up systemd service
echo "[4/5] Creating systemd service..."
ssh -i "$KEY" "$REMOTE_USER@$SERVER" << 'EOF'
sudo tee /etc/systemd/system/discord-selfbot.service > /dev/null << 'UNIT'
[Unit]
Description=Discord Selfbot (Hermes)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ec2-user
WorkingDirectory=/home/ec2-user/discord-bot-commands
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 /home/ec2-user/discord-bot-commands/discord-selfbot-full.py
Restart=always
RestartSec=10
StandardOutput=append:/home/ec2-user/discord-bot-commands/selfbot.log
StandardError=append:/home/ec2-user/discord-bot-commands/selfbot.log

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable discord-selfbot
sudo systemctl start discord-selfbot
EOF

echo "[5/5] Verifying..."
sleep 3
ssh -i "$KEY" "$REMOTE_USER@$SERVER" "systemctl is-active discord-selfbot && echo 'Bot is running!' || echo 'FAILED to start — check logs'"

echo ""
echo "=== Deployment complete ==="
echo ""
echo "Useful commands:"
echo "  Status:   ssh -i $KEY $REMOTE_USER@$SERVER 'systemctl status discord-selfbot'"
echo "  Logs:     ssh -i $KEY $REMOTE_USER@$SERVER 'tail -50 ~/discord-bot-commands/selfbot.log'"
echo "  Restart:  ssh -i $KEY $REMOTE_USER@$SERVER 'sudo systemctl restart discord-selfbot'"
echo "  Stop:     ssh -i $KEY $REMOTE_USER@$SERVER 'sudo systemctl stop discord-selfbot'"
echo "  Redeploy: $0 $SERVER $KEY"
