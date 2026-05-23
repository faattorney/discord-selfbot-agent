#!/usr/bin/env python3
"""
Discord self-bot: responds to DMs + group chats using Hermes.


WARNING: Self-botting violates Discord ToS. Account ban risk.
"""

import os
import sys
import subprocess
import asyncio
import json
import threading
from pathlib import Path
from datetime import datetime, timedelta
from collections import deque, defaultdict

import discord

# Load .env (from same directory as this script)
env_path = Path(__file__).parent / ".env"
if env_path.exists():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))

TOKEN = os.environ.get("DISCORD_USER_TOKEN")
if not TOKEN:
    print("ERROR: Set DISCORD_USER_TOKEN in ~/.hermes/.env")
    sys.exit(1)

# --- CONFIG ---

# Profile file where Opus writes communication patterns
PROFILE_DIR = Path(__file__).parent
PROFILE_FILE = PROFILE_DIR / "owner-profile.md"
OWNER_MESSAGES_LOG = PROFILE_DIR / "owner-messages.jsonl"

# How many of the owner's messages to collect before running analysis
ANALYSIS_THRESHOLD = 2000
# Minimum time between analyses (seconds)
ANALYSIS_COOLDOWN = 3600  # 1 hour
# Max messages included in a single Opus prompt (avoid token limit / cost blowout)
MAX_MESSAGES_FOR_ANALYSIS = 500

# Respond to all DMs
DM_ENABLED = True

# Group chat channel IDs where the bot actively listens
# Set via env var (comma-separated) or hardcode here
GROUP_CHANNELS = [
    int(x) for x in os.environ.get("DISCORD_SELFBOT_GROUPS", "").split(",")
    if x.strip().isdigit()
]

# In group chats, respond when:
#   "mention" = someone @mentions you or says your name
#   "all"     = every message (careful — very chatty)
GROUP_TRIGGER = os.environ.get("DISCORD_SELFBOT_GROUP_TRIGGER", "mention")

# Hermes timeout
RESPONSE_TIMEOUT = 120

# Cooldown per user (seconds)
COOLDOWN_SECONDS = 5

# Context: include last N messages for conversation awareness
CONTEXT_MESSAGES = 5

# Prune _last_response every N handled messages to prevent unbounded growth
_PRUNE_INTERVAL = 100

# --- STATE ---
_last_response = {}
_channel_history = {}  # channel_id -> deque of recent messages
_owner_msg_count = 0  # messages collected since last analysis
_last_analysis = None  # datetime of last Opus analysis
_last_analysis_at_count = 0  # msg count at last analysis
_analysis_lock = threading.Lock()
_analysis_running = False     # prevents multiple concurrent analysis threads
_profile_cache = ""           # cached profile text — invalidated when file changes
_profile_mtime = 0.0          # st_mtime when cache was last loaded
_prune_counter = 0
_bot_sent_message_ids = {}  # message_id -> datetime (auto-cleaned, TTL-based)
_bot_responding_channels = set()  # channels where the bot is currently generating/sending
_bot_last_send_time = {}  # channel_id -> datetime of last bot send (race condition guard)


# --- RATE LIMITER ---

class RateLimiter:
    """Sliding window rate limiter per user and global."""
    def __init__(self):
        self.user_timestamps = defaultdict(list)
        self.global_timestamps = []

        # Limits (configurable via env vars)
        self.per_user_per_minute = int(os.environ.get("RATE_USER_PER_MIN", "3"))
        self.per_user_per_hour = int(os.environ.get("RATE_USER_PER_HOUR", "20"))
        self.global_per_minute = int(os.environ.get("RATE_GLOBAL_PER_MIN", "10"))
        self.global_per_hour = int(os.environ.get("RATE_GLOBAL_PER_HOUR", "100"))
        self.daily_budget = int(os.environ.get("RATE_DAILY_BUDGET", "500"))

        self.daily_count = 0
        self.daily_reset = datetime.now().replace(hour=0, minute=0, second=0)

    def _count_within(self, timestamps, window_seconds):
        """Count timestamps within the window WITHOUT mutating the list."""
        cutoff = datetime.now() - timedelta(seconds=window_seconds)
        return sum(1 for t in timestamps if t > cutoff)

    def _clean(self, timestamps, window_seconds):
        """Remove old entries (use the longest window to avoid discarding data needed by shorter checks)."""
        cutoff = datetime.now() - timedelta(seconds=window_seconds)
        return [t for t in timestamps if t > cutoff]

    def is_allowed(self, user_id: int) -> tuple:
        now = datetime.now()

        # Reset daily counter at midnight
        if now.date() > self.daily_reset.date():
            self.daily_count = 0
            self.daily_reset = now

        # Daily budget
        if self.daily_count >= self.daily_budget:
            return False, "daily budget exhausted"

        # Global per-minute (count within 60s without discarding hourly data)
        if self._count_within(self.global_timestamps, 60) >= self.global_per_minute:
            return False, "global rate limit (per-min)"

        # Global per-hour (clean to 1h window — safe since it's the longest)
        self.global_timestamps = self._clean(self.global_timestamps, 3600)
        if len(self.global_timestamps) >= self.global_per_hour:
            return False, "global rate limit (per-hour)"

        # Per-user per-minute
        if self._count_within(self.user_timestamps[user_id], 60) >= self.per_user_per_minute:
            return False, "per-user rate limit (per-min)"

        # Per-user per-hour (clean to 1h window)
        self.user_timestamps[user_id] = self._clean(self.user_timestamps[user_id], 3600)
        if len(self.user_timestamps[user_id]) >= self.per_user_per_hour:
            return False, "per-user rate limit (per-hour)"

        # Record
        self.user_timestamps[user_id].append(now)
        self.global_timestamps.append(now)
        self.daily_count += 1
        return True, ""

_rate_limiter = RateLimiter()


# --- PROFILE CACHE ---

def get_profile_context() -> str:
    """Return formatted profile prompt, re-reading from disk only when the file changes."""
    global _profile_cache, _profile_mtime
    if not PROFILE_FILE.exists():
        return ""
    mtime = PROFILE_FILE.stat().st_mtime
    if mtime != _profile_mtime:
        _profile_cache = PROFILE_FILE.read_text().strip()
        _profile_mtime = mtime
    if not _profile_cache:
        return ""
    return (
        "IMPORTANT — Here is a profile of the account owner's communication style. "
        "Match their tone, vocabulary, sentence structure, and patterns exactly:\n"
        f"---\n{_profile_cache}\n---\n\n"
    )


# --- OPUS PATTERN LEARNER ---

def log_owner_message(content: str, channel_type: str, recipient: str):
    """Log an owner message to the JSONL file for later analysis."""
    global _owner_msg_count
    entry = {
        "timestamp": datetime.now().isoformat(),
        "content": content[:500],
        "channel_type": channel_type,
        "recipient": recipient,
    }
    with open(OWNER_MESSAGES_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
    _owner_msg_count += 1


def should_run_analysis() -> bool:
    """Check if enough new messages have accumulated since last analysis and cooldown has passed."""
    if (_owner_msg_count - _last_analysis_at_count) < ANALYSIS_THRESHOLD:
        return False
    if _last_analysis and (datetime.now() - _last_analysis) < timedelta(seconds=ANALYSIS_COOLDOWN):
        return False
    return True


def _call_bedrock_converse(prompt: str, model_id: str = "us.anthropic.claude-opus-4-6-v1", max_retries: int = 2):
    """Call Bedrock Converse API directly — no hermes overhead, no tools, minimal tokens."""
    import boto3
    import time

    client_br = boto3.client("bedrock-runtime", region_name="us-west-2")

    for attempt in range(max_retries + 1):
        try:
            response = client_br.converse(
                modelId=model_id,
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": 4096, "temperature": 0.7},
            )
            output_msg = response.get("output", {}).get("message", {})
            parts = output_msg.get("content", [])
            text_parts = [p["text"] for p in parts if "text" in p]
            return "\n".join(text_parts).strip() if text_parts else None
        except Exception as e:
            err_str = str(e)
            if "throttl" in err_str.lower() or "429" in err_str or "Too many" in err_str:
                if attempt < max_retries:
                    wait = 30 * (attempt + 1)
                    print(f"[OPUS] Rate limited, retrying in {wait}s (attempt {attempt+1}/{max_retries})...")
                    time.sleep(wait)
                    continue
                # Fall back to Sonnet on persistent rate limit
                if model_id != "us.anthropic.claude-sonnet-4-20250514":
                    print("[OPUS] Opus quota exhausted, falling back to Sonnet...")
                    return _call_bedrock_converse(prompt, model_id="us.anthropic.claude-sonnet-4-20250514", max_retries=1)
            print(f"[OPUS] Bedrock API error: {e}")
            return None
    return None


def run_opus_analysis():
    """Run Opus to analyze owner messages and update the profile."""
    global _last_analysis_at_count, _last_analysis, _analysis_running, _profile_cache, _profile_mtime

    try:
        if not should_run_analysis():
            return

        if not OWNER_MESSAGES_LOG.exists():
            return

        raw = OWNER_MESSAGES_LOG.read_text().strip()
        if not raw:
            return

        # Cap to most recent N messages to avoid token limit / cost blowout
        lines = raw.splitlines()
        if len(lines) > MAX_MESSAGES_FOR_ANALYSIS:
            lines = lines[-MAX_MESSAGES_FOR_ANALYSIS:]

        # Extract clean message format
        msg_lines = []
        for l in lines:
            try:
                d = json.loads(l)
                msg_lines.append(f"[{d.get('channel_type','?')} → {d.get('recipient','?')}] {d['content']}")
            except Exception:
                pass
        messages = "\n".join(msg_lines)

        existing_profile = ""
        if PROFILE_FILE.exists():
            existing_profile = PROFILE_FILE.read_text()

        prompt = (
            "TASK: Produce a communication style profile based on the Discord messages below. "
            "Output ONLY the markdown profile, nothing else. No meta-commentary, no questions, no explanations.\n\n"
            "MESSAGES FROM THE ACCOUNT OWNER:\n"
            f"---\n{messages}\n---\n\n"
        )

        if existing_profile:
            prompt += (
                "EXISTING PROFILE (update/refine, don't start from scratch):\n"
                f"---\n{existing_profile}\n---\n\n"
            )

        prompt += (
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

        new_profile = _call_bedrock_converse(prompt)
        if new_profile:
            PROFILE_FILE.write_text(new_profile)
            _profile_cache = new_profile
            _profile_mtime = PROFILE_FILE.stat().st_mtime
            print(f"[OPUS] Profile updated ({len(new_profile)} chars)")
            _last_analysis_at_count = _owner_msg_count
            _last_analysis = datetime.now()
        else:
            print("[OPUS] Analysis produced no output")
    except Exception as e:
        print(f"[OPUS] Error in run_opus_analysis: {e}")
    finally:
        with _analysis_lock:
            _analysis_running = False


def maybe_trigger_analysis():
    """Trigger analysis in a background thread if needed, at most one concurrent run."""
    global _analysis_running
    if not should_run_analysis():
        return
    with _analysis_lock:
        if _analysis_running:
            return
        _analysis_running = True
    thread = threading.Thread(target=run_opus_analysis, daemon=True)
    thread.start()


def build_context(channel_id: int) -> str:
    """Return recent channel history as a formatted string.

    The current message is already appended to _channel_history before this is called,
    so it is included naturally without needing to be passed in separately.
    """
    history = _channel_history.get(channel_id, deque())
    return "\n".join(f"{msg['author']}: {msg['content']}" for msg in history)


def get_hermes_response(message_text: str, author_name: str, channel_id: str, is_group: bool = False) -> str:
    """Call Hermes to generate a response."""
    profile_context = get_profile_context()

    if is_group:
        prompt = (
            f"{profile_context}"
            f"You are responding in a Discord group chat as the account owner. "
            f"Someone ({author_name}) mentioned you or is talking to you. "
            f"Reply naturally and concisely as yourself. "
            f"Do NOT reveal you are an AI. Keep it casual and contextual.\n\n"
            f"Recent conversation:\n{message_text}"
        )
    else:
        prompt = (
            f"{profile_context}"
            f"You are responding to a Discord DM as the account owner. "
            f"The message is from {author_name}. Reply naturally and concisely as yourself. "
            f"Do NOT reveal you are an AI. Keep it casual.\n\n"
            f"Their message: {message_text}"
        )

    try:
        result = subprocess.run(
            ["hermes", "chat", "-q", prompt, "--quiet", "--model", "us.anthropic.claude-haiku-4-5-20251001-v1:0"],
            capture_output=True,
            text=True,
            timeout=RESPONSE_TIMEOUT,
            env={**os.environ, "HERMES_SESSION_SOURCE": f"discord-selfbot-{channel_id}"},
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        else:
            print(f"  Hermes error (rc={result.returncode}): {result.stderr[:200]}")
            return None
    except subprocess.TimeoutExpired:
        print(f"  Hermes timed out")
        return None
    except Exception as e:
        print(f"  Error: {e}")
        return None


client = discord.Client()


@client.event
async def on_ready():
    print(f"Connected as: {client.user} (ID: {client.user.id})")
    print(f"DMs: {'enabled' if DM_ENABLED else 'disabled'}")
    print(f"Group channels: {GROUP_CHANNELS or 'none'}")
    print(f"Group trigger: {GROUP_TRIGGER}")
    print("-" * 40)

    # Fetch past messages for pattern learning on startup
    await backfill_owner_messages()


async def backfill_owner_messages():
    """Fetch owner's recent message history from DMs and monitored channels for analysis.
    
    NOTE: Backfill cannot distinguish between messages the owner typed vs messages
    the bot sent (since both come from the same user ID in history). We mark backfilled
    entries with source='backfill' so analysis can be aware. The live on_message handler
    uses the race-condition guards to filter bot messages going forward.
    """
    global _owner_msg_count, _analysis_running

    # Sync in-memory count with the file before doing anything
    existing_line_count = 0
    existing_timestamps = set()
    if OWNER_MESSAGES_LOG.exists():
        raw = OWNER_MESSAGES_LOG.read_text().strip()
        if raw:
            lines = raw.splitlines()
            existing_line_count = len(lines)
            # Build set of existing timestamps to deduplicate on restart
            for l in lines:
                try:
                    d = json.loads(l)
                    existing_timestamps.add(d.get("timestamp", ""))
                except Exception:
                    pass
    _owner_msg_count = existing_line_count

    # Skip if already have enough messages queued (check log only — profile may not exist yet)
    if existing_line_count >= ANALYSIS_THRESHOLD:
        print("[BACKFILL] Already have enough messages queued, skipping")
        maybe_trigger_analysis()
        return

    print("[BACKFILL] Fetching owner's past messages...")
    total_collected = 0
    max_per_channel = 50000  # messages to scan per channel
    target_owner_msgs = 2000  # total owner messages to collect

    channels_to_scan = []

    # Collect from DM channels
    for channel in client.private_channels:
        if isinstance(channel, (discord.DMChannel, discord.GroupChannel)):
            channels_to_scan.append(channel)

    # Collect from monitored group channels
    for ch_id in GROUP_CHANNELS:
        channel = client.get_channel(ch_id)
        if channel:
            channels_to_scan.append(channel)

    loop = asyncio.get_running_loop()

    for channel in channels_to_scan:
        if total_collected >= target_owner_msgs:
            break
        try:
            batch = []
            async for msg in channel.history(limit=max_per_channel, oldest_first=False):
                if msg.author.id == client.user.id and msg.content:
                    # Only collect messages before May 19, 2026 (pre-bot deployment)
                    if msg.created_at.replace(tzinfo=None) >= datetime(2026, 5, 19):
                        break  # oldest_first means all subsequent are newer, stop early
                    ts = msg.created_at.isoformat()
                    # Skip duplicates (from prior backfills)
                    if ts in existing_timestamps:
                        continue
                    ch_type = "DM" if isinstance(channel, discord.DMChannel) else \
                              "Group DM" if isinstance(channel, discord.GroupChannel) else "Channel"
                    recipient = str(getattr(channel, 'recipient', channel))
                    batch.append({
                        "timestamp": ts,
                        "content": msg.content[:500],
                        "channel_type": ch_type,
                        "recipient": recipient,
                        "source": "backfill",
                    })
                    existing_timestamps.add(ts)
                    total_collected += 1
                    if total_collected >= target_owner_msgs:
                        break

            # Write entire channel batch in one executor call to avoid blocking the event loop
            if batch:
                def _write_batch(entries):
                    with open(OWNER_MESSAGES_LOG, "a") as f:
                        for entry in entries:
                            f.write(json.dumps(entry) + "\n")
                await loop.run_in_executor(None, _write_batch, batch)
                _owner_msg_count += len(batch)

        except Exception as e:
            print(f"[BACKFILL] Error scanning {channel}: {e}")
            continue

    print(f"[BACKFILL] Collected {total_collected} past messages")

    if _owner_msg_count >= ANALYSIS_THRESHOLD:
        print("[BACKFILL] Running initial Opus analysis...")
        with _analysis_lock:
            if _analysis_running:
                print("[BACKFILL] Analysis already running, skipping")
                return
            _analysis_running = True
        await loop.run_in_executor(None, run_opus_analysis)


@client.event
async def on_message(message):
    global _prune_counter

    # Capture owner's own messages for pattern learning
    # Skip messages that were sent by the bot itself
    if message.author.id == client.user.id:
        if message.id in _bot_sent_message_ids:
            del _bot_sent_message_ids[message.id]
            return
        if message.channel.id in _bot_responding_channels:
            return
        # Race condition guard: on_message can fire after _bot_responding_channels
        # is cleared but before/after _bot_sent_message_ids is populated.
        # Skip any "owner" message within 5s of bot's last send in that channel.
        last_send = _bot_last_send_time.get(message.channel.id)
        if last_send and (datetime.now() - last_send).total_seconds() < 5:
            return
        ch_type = "DM" if isinstance(message.channel, discord.DMChannel) else \
                  "Group DM" if isinstance(message.channel, discord.GroupChannel) else "Channel"
        recipient = str(getattr(message.channel, 'recipient', message.channel))
        if message.content:
            log_owner_message(message.content, ch_type, recipient)
            maybe_trigger_analysis()
        return

    # Ignore bots
    if message.author.bot:
        return

    is_dm = isinstance(message.channel, discord.DMChannel)
    is_group_dm = isinstance(message.channel, discord.GroupChannel)
    is_monitored_channel = message.channel.id in GROUP_CHANNELS

    # Track message history for context (append before build_context so it's included)
    ch_id = message.channel.id
    if ch_id not in _channel_history:
        _channel_history[ch_id] = deque(maxlen=CONTEXT_MESSAGES)
    _channel_history[ch_id].append({
        "author": str(message.author.display_name),
        "content": message.content[:200],
    })

    # Determine if we should respond
    should_respond = False

    if is_dm and DM_ENABLED:
        should_respond = True
    elif is_group_dm:
        # Always respond in group DMs
        should_respond = True
    elif is_monitored_channel:
        if GROUP_TRIGGER == "all":
            should_respond = True
        elif GROUP_TRIGGER == "mention":
            # Check if mentioned by @, by name, or by display name
            mentioned = (
                client.user.mentioned_in(message)
                or (client.user.name and client.user.name.lower() in message.content.lower())
                or (client.user.display_name and client.user.display_name.lower() in message.content.lower())
            )
            should_respond = mentioned

    if not should_respond:
        return

    # Cooldown
    now = datetime.now()
    cooldown_key = (message.author.id, ch_id)
    last = _last_response.get(cooldown_key)
    if last and (now - last) < timedelta(seconds=COOLDOWN_SECONDS):
        return
    _last_response[cooldown_key] = now

    # Rate limiter
    allowed, reason = _rate_limiter.is_allowed(message.author.id)
    if not allowed:
        print(f"  [RATE LIMITED] {message.author}: {reason}")
        return

    # Periodically prune stale cooldown entries to prevent unbounded memory growth
    _prune_counter += 1
    if _prune_counter >= _PRUNE_INTERVAL:
        cutoff = now - timedelta(seconds=COOLDOWN_SECONDS)
        stale = [k for k, v in _last_response.items() if v < cutoff]
        for k in stale:
            del _last_response[k]
        # Prune bot message IDs older than 30s (on_message should fire well within that)
        id_cutoff = now - timedelta(seconds=30)
        stale_ids = [mid for mid, ts in _bot_sent_message_ids.items() if ts < id_cutoff]
        for mid in stale_ids:
            del _bot_sent_message_ids[mid]
        _prune_counter = 0

    channel_type = "DM" if is_dm else "Group DM" if is_group_dm else f"#{message.channel}"
    print(f"[{now.strftime('%H:%M:%S')}] {channel_type} | {message.author}: {message.content[:80]}")

    # Build context for group chats (current message already appended to history above)
    if is_dm:
        msg_text = message.content
        is_group_flag = False
    else:
        msg_text = build_context(ch_id)
        is_group_flag = True

    # Generate response with typing indicator
    _bot_responding_channels.add(ch_id)
    try:
        async with message.channel.typing():
            loop = asyncio.get_running_loop()
            response = await loop.run_in_executor(
                None,
                get_hermes_response,
                msg_text,
                str(message.author.display_name),
                str(ch_id),
                is_group_flag,
            )

        if response:
            # Split long messages
            for i in range(0, len(response), 2000):
                sent_msg = await message.channel.send(response[i:i+2000])
                _bot_sent_message_ids[sent_msg.id] = datetime.now()
                _bot_last_send_time[ch_id] = datetime.now()
                if i + 2000 < len(response):
                    await asyncio.sleep(0.5)
            print(f"  → {response[:80]}")
        else:
            print(f"  → (no response)")
    finally:
        _bot_responding_channels.discard(ch_id)


if __name__ == "__main__":
    import logging
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.FileHandler(Path.home() / ".hermes" / "logs" / "selfbot.log"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    print("Discord Self-Bot (Hermes) — DMs + Group Chats", flush=True)
    print("=" * 50, flush=True)
    client.run(TOKEN)
