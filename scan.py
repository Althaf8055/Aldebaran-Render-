#!/usr/bin/env python3
"""
main.py - Hybrid Telethon + Bot handler (latest-entry, per-message deduplication)

Environment variables required:
- API_ID, API_HASH, SESSION_STR
- BOT_TOKEN
- SOURCE_GROUP_IDS  (comma separated ints, e.g. "-100111..., -100222...")
- ARCHIVE_JSON_PATH (defaults to "archive.json")
- PROCESSED_JSON_PATH (optional, defaults to "processed.json")
"""

import os
import re
import json
import io
import asyncio
import logging
from typing import Optional, Tuple, Dict, List

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telegram import Bot

# -------------------------
# Configuration / env
# -------------------------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STR = os.environ["SESSION_STR"]

BOT_TOKEN = os.environ["BOT_TOKEN"]

SOURCE_GROUP_IDS = [
    int(x.strip()) for x in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if x.strip()
]

ARCHIVE_JSON_PATH = os.environ.get("ARCHIVE_JSON_PATH", "archive.json")
PROCESSED_JSON_PATH = os.environ.get("PROCESSED_JSON_PATH", "processed.json")

# -------------------------
# Logging
# -------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# -------------------------
# Regex for DOI
# -------------------------
DOI_REGEX = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)

# -------------------------
# Load archive.json
# - We normalize DOI keys to lowercase for robust matching
# -------------------------
if not os.path.exists(ARCHIVE_JSON_PATH):
    logger.error(f"archive.json not found at {ARCHIVE_JSON_PATH}")
    raise SystemExit(1)

with open(ARCHIVE_JSON_PATH, "r", encoding="utf-8") as fh:
    raw_archive = json.load(fh)

# Normalize: lower-case DOI -> list of entries
ARCHIVE: Dict[str, List[Dict]] = {}
for k, v in raw_archive.items():
    ARCHIVE[k.lower()] = v if isinstance(v, list) else [v]

logger.info(f"Loaded archive with {len(ARCHIVE)} DOI keys (case-insensitive)")

# -------------------------
# Telethon client and Bot
# -------------------------
client = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
bot = Bot(BOT_TOKEN)

# -------------------------
# Processed messages (persistent)
# store keys as "chat_id:message_id"
# -------------------------
_processed_lock = asyncio.Lock()
try:
    if os.path.exists(PROCESSED_JSON_PATH):
        with open(PROCESSED_JSON_PATH, "r", encoding="utf-8") as fh:
            processed_list = json.load(fh)
            PROCESSED_MESSAGES = set(processed_list if isinstance(processed_list, list) else [])
            logger.info(f"Loaded {len(PROCESSED_MESSAGES)} processed message keys from {PROCESSED_JSON_PATH}")
    else:
        PROCESSED_MESSAGES = set()
except Exception:
    logger.exception("Failed to load processed.json; starting with empty set")
    PROCESSED_MESSAGES = set()


async def save_processed():
    """Atomically save PROCESSED_MESSAGES -> PROCESSED_JSON_PATH"""
    async with _processed_lock:
        tmp_path = PROCESSED_JSON_PATH + ".tmp"
        try:
            # write to temp file
            loop = asyncio.get_event_loop()
            data = list(PROCESSED_MESSAGES)
            def _write():
                with open(tmp_path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_path, PROCESSED_JSON_PATH)
            await loop.run_in_executor(None, _write)
            logger.debug("Saved processed.json")
        except Exception:
            logger.exception("Failed to save processed.json")


# -------------------------
# Helper: choose LATEST archive entry for DOI
# -------------------------
def pick_latest_entry(entries: List[Dict]) -> Optional[Dict]:
    """
    Given list of archive entries (each must have 'message_id', 'group_id'),
    pick the entry with the largest message_id (treated as latest).
    """
    if not entries:
        return None
    # ensure ints
    def _key(e):
        try:
            return int(e.get("message_id", 0))
        except Exception:
            return 0
    latest = max(entries, key=_key)
    return latest


# -------------------------
# Helper: fetch message & ensure it has document
# -------------------------
async def fetch_archive_message(client: TelegramClient, group_id: int, msg_id: int):
    try:
        msg = await client.get_messages(group_id, ids=msg_id)
        return msg
    except Exception:
        return None


# -------------------------
# Main event handler
# -------------------------
@client.on(events.NewMessage(chats=SOURCE_GROUP_IDS or None))
async def on_source_message(event: events.NewMessage.Event):
    """
    Trigger on new messages in source groups.
    Behavior:
     - detect exactly one DOI
     - if this exact message (chat_id:message_id) already processed -> skip
     - lookup DOI in archive (case-insensitive)
     - pick latest archive entry (max message_id)
     - download PDF bytes once
     - send via bot as reply to the original message
     - record processed message and save
    """
    # Extract necessary ids
    chat_id = int(event.chat_id)
    # Telethon event.message may be None
    if not event.message:
        return
    msg_id = int(event.message.id)
    text = (event.message.message or "") + (getattr(event.message, "caption", "") or "")
    text = text.strip()
    if not text:
        return

    # find DOIs
    found = DOI_REGEX.findall(text)
    if len(found) != 1:
        # ignore messages with 0 or multiple DOIs
        return

    doi = found[0].lower()
    message_key = f"{chat_id}:{msg_id}"

    # If this exact message already processed -> skip
    if message_key in PROCESSED_MESSAGES:
        logger.debug(f"Skipping already-processed message {message_key}")
        return

    # Lookup doi in archive
    entries = ARCHIVE.get(doi)
    if not entries:
        logger.debug(f"DOI {doi} not found in archive")
        return

    # Pick latest entry
    latest = pick_latest_entry(entries)
    if not latest:
        logger.debug(f"No valid archive entry for DOI {doi}")
        return

    archive_group = int(latest["group_id"])
    archive_msg_id = int(latest["message_id"])

    # Fetch archive message
    archive_msg = await fetch_archive_message(client, archive_group, archive_msg_id)
    if not archive_msg or not archive_msg.document:
        logger.debug(f"Archive message not found or has no document: {archive_group}/{archive_msg_id}")
        # still mark original message as processed to avoid repeated attempts? 
        # We'll NOT mark it processed here because future archive updates might later provide a document.
        return

    # Download PDF bytes (once)
    try:
        pdf_bytes = await archive_msg.download_media(bytes)
        if not pdf_bytes:
            logger.error("Failed to download bytes for archive document")
            return
    except Exception:
        logger.exception("Error downloading archive PDF")
        return

    # Prepare file-like object for sending
    fileobj = io.BytesIO(pdf_bytes)
    # set a filename (so Telegram displays it nicely)
    filename = getattr(archive_msg.document, "file_name", None) or getattr(archive_msg, "file", None)
    if not filename:
        # create a safe filename from doi
        safe_name = doi.replace("/", "_").replace(":", "_")
        filename = f"{safe_name}.pdf"
    # attach name attribute used by python-telegram-bot's send_document
    fileobj.name = filename
    fileobj.seek(0)

    # Send via bot as a reply
    try:
        # send_document is async in modern PTB; use await
        await bot.send_document(
            chat_id=chat_id,
            document=fileobj,
            caption=(archive_msg.message or ""),
            reply_to_message_id=msg_id,
        )
        logger.info(f"Sent PDF for DOI {doi} in response to {chat_id}:{msg_id}")

        # mark as processed and persist
        PROCESSED_MESSAGES.add(message_key)
        # persist asynchronously
        asyncio.create_task(save_processed())

    except Exception:
        logger.exception("Failed to send document via bot")
        # do not mark as processed if send failed


# -------------------------
# Runner
# -------------------------
async def main():
    logger.info("Starting Telethon client...")
    await client.start()
    me = await client.get_me()
    logger.info(f"Logged in as {me.username or me.first_name} ({me.id})")
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutting down (KeyboardInterrupt)")
