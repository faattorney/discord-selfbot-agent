#!/usr/bin/env python3
"""One-off: re-backfill owner-messages.jsonl with NEWEST messages (before May 19 2026),
then run Opus analysis to regenerate owner-profile.md."""

import os
import sys
import json
import asyncio
from pathlib import Path
from datetime import datetime

import discord

# Load .env
env_path = Path(__file__).parent / ".env"
if env_path.exists():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))

TOKEN = os.environ.get("DISCORD_USER_TOKEN")
if not TOKEN:
    print("ERROR: DISCORD_USER_TOKEN not set")
    sys.exit(1)

PROFILE_DIR = Path(__file__).parent
PROFILE_FILE = PROFILE_DIR / "owner-profile.md"
OWNER_MESSAGES_LOG = PROFILE_DIR / "owner-messages.jsonl"
CUTOFF = datetime(2026, 5, 19)
TARGET_MSGS = 2000

client = discord.Client()


@client.event
async def on_ready():
    print(f"Connected as {client.user} (ID: {client.user.id})")

    # Load existing timestamps to dedupe
    existing_timestamps = set()
    if OWNER_MESSAGES_LOG.exists():
        for line in OWNER_MESSAGES_LOG.read_text().strip().splitlines():
            try:
                d = json.loads(line)
                existing_timestamps.add(d.get("timestamp", ""))
            except:
                pass
    print(f"Existing entries: {len(existing_timestamps)}")

    # Clear the file — we're rebuilding with newest messages
    OWNER_MESSAGES_LOG.write_text("")

    channels_to_scan = []
    for channel in client.private_channels:
        if isinstance(channel, (discord.DMChannel, discord.GroupChannel)):
            channels_to_scan.append(channel)

    # Also add monitored group channels
    group_ids_str = os.environ.get("DISCORD_SELFBOT_GROUPS", "")
    if group_ids_str:
        for cid in group_ids_str.split(","):
            cid = cid.strip()
            if cid.isdigit():
                ch = client.get_channel(int(cid))
                if ch and ch not in channels_to_scan:
                    channels_to_scan.append(ch)

    # Cap per channel so we get diversity across conversations
    MAX_PER_CHANNEL = 200
    print(f"Scanning {len(channels_to_scan)} channels (newest first, before {CUTOFF.date()}, max {MAX_PER_CHANNEL}/channel)...")

    total_collected = 0
    all_entries = []

    for channel in channels_to_scan:
        try:
            ch_type = "DM" if isinstance(channel, discord.DMChannel) else \
                      "Group DM" if isinstance(channel, discord.GroupChannel) else "Channel"
            recipient = str(getattr(channel, 'recipient', channel))
            count = 0

            async for msg in channel.history(limit=50000, oldest_first=False):
                if count >= MAX_PER_CHANNEL:
                    break
                # Skip messages after cutoff
                if msg.created_at.replace(tzinfo=None) >= CUTOFF:
                    continue
                if msg.author.id == client.user.id and msg.content:
                    ts = msg.created_at.isoformat()
                    all_entries.append({
                        "timestamp": ts,
                        "content": msg.content[:500],
                        "channel_type": ch_type,
                        "recipient": recipient,
                        "source": "backfill-recent",
                    })
                    total_collected += 1
                    count += 1

            if count > 0:
                print(f"  {ch_type} ({recipient}): {count} messages")
        except Exception as e:
            print(f"  Error scanning {channel}: {e}")
            continue

    # Sort by timestamp descending (newest first) then take top TARGET_MSGS
    all_entries.sort(key=lambda x: x["timestamp"], reverse=True)
    all_entries = all_entries[:TARGET_MSGS]

    # Write to file
    with open(OWNER_MESSAGES_LOG, "w") as f:
        for entry in all_entries:
            f.write(json.dumps(entry) + "\n")

    print(f"\nCollected {len(all_entries)} messages total")
    print(f"Date range: {all_entries[-1]['timestamp'][:10] if all_entries else '?'} to {all_entries[0]['timestamp'][:10] if all_entries else '?'}")

    # Now run analysis
    print("\nRunning Opus analysis...")
    import boto3

    lines = [json.loads(l) for l in OWNER_MESSAGES_LOG.read_text().strip().splitlines()]
    # Use most recent 500 for analysis
    msg_lines = []
    for d in lines[:500]:
        msg_lines.append(f"[{d.get('channel_type','?')} → {d.get('recipient','?')}] {d['content']}")
    messages = "\n".join(msg_lines)

    prompt = (
        "TASK: Produce a communication style profile based on the Discord messages below. "
        "Output ONLY the markdown profile, nothing else. No meta-commentary, no questions, no explanations.\n\n"
        "MESSAGES FROM THE ACCOUNT OWNER:\n"
        f"---\n{messages}\n---\n\n"
        "OUTPUT FORMAT (markdown, under 2000 words):\n\n"
        "# Owner Communication Profile\n\n"
        "## Tone & Voice\n(formal vs casual, humor style, energy level)\n\n"
        "## Vocabulary\n(common words/phrases, slang, abbreviations — give specific examples)\n\n"
        "## Sentence Structure\n(short vs long, fragments vs full sentences, punctuation habits)\n\n"
        "## Emoji & Formatting\n(which emojis, how often, markdown usage)\n\n"
        "## Response Patterns\n(how they greet, say bye, express agreement/disagreement)\n\n"
        "## Topics & Interests\n(what they talk about, how deeply)\n\n"
        "## Per-Person Notes\n(any patterns specific to certain recipients)\n\n"
        "BEGIN OUTPUT NOW:"
    )

    try:
        br = boto3.client("bedrock-runtime", region_name="us-west-2")
        response = br.converse(
            modelId="us.anthropic.claude-opus-4-6-v1",
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 4096, "temperature": 0.7},
        )
        output_msg = response.get("output", {}).get("message", {})
        parts = output_msg.get("content", [])
        text_parts = [p["text"] for p in parts if "text" in p]
        result = "\n".join(text_parts).strip()

        if result:
            PROFILE_FILE.write_text(result)
            print(f"✓ Profile written: {len(result)} chars → {PROFILE_FILE}")
        else:
            print("✗ No output from Opus")
    except Exception as e:
        print(f"✗ Analysis error: {e}")

    await client.close()


client.run(TOKEN)
