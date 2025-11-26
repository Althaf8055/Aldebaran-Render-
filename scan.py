#!/usr/bin/env python3
"""
Telethon-only DOI Forwarder Bot
--------------------------------
- Uses a USER Telethon session (SESSION string) to access channel history.
- Builds an in-memory DOI -> (chat_id, msg_id) index by scanning TARGET_GROUP_IDS at startup.
- Watches SOURCE_GROUP_IDS for new messages containing a DOI. When a DOI is found,
  it forwards the matching PDF (if present in the index) from the archive channel to the source chat.
- Also watches TARGET_GROUP_IDS for new messages and updates the index live.

Env vars (Railway):
- API_ID (int)
- API_HASH (str)
- SESSION (str)        # Telethon StringSession for the user account
- SOURCE_GROUP_IDS    # comma-separated list of chat ids or usernames
- TARGET_GROUP_IDS    # comma-separated list of chat ids or usernames (archive channels)
- LOG_LEVEL (optional, default=INFO)

Save this file as: telethon_doi_bot.py
"""

import os
import re
import asyncio
import logging
from typing import Dict, Tuple, Optional, List

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import Message

# ------------------
# Config & Logging
# ------------------
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH")
SESSION = os.environ.get("SESSION")

SOURCE_GROUP_IDS = [x.strip() for x in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if x.strip()]
TARGET_GROUP_IDS = [x.strip() for x in os.environ.get("TARGET_GROUP_IDS", "").split(",") if x.strip()]

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# DOI regex (robust, case-insensitive)
DOI_REGEX = r"10\.\d{4,9}/[-._;()/:A-Z0-9]+"

# In-memory index: doi -> (chat_id, message_id)
archive_index: Dict[str, Tuple[int, int]] = {}

# ------------------
# Utilities
# ------------------

def parse_chat_identifier(x: str):
    """Convert environment string to something Telethon accepts.
    If it's numeric (starts with - or digits) return int, else return as-is (username).
    """
    x = x.strip()
    if not x:
        return None
    # allow usernames like @archive_channel or plain text
    if x.lstrip("-").isdigit():
        return int(x)
    return x


def extract_dois(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return [m for m in re.findall(DOI_REGEX, text, flags=re.IGNORECASE)]


async def add_message_to_index(msg: Message, source_chat) -> None:
    """If msg has a PDF (document) and DOI(s) in caption/text, add to index."""
    try:
        caption = None
        if getattr(msg, "caption", None):
            caption = msg.caption
        elif getattr(msg, "message", None) and isinstance(msg.message, str):
            caption = msg.message

        # We only consider messages that have a document (likely a PDF)
        if not msg.document:
            return

        # Optional: ensure mime type is pdf
        mime = getattr(msg.document, "mime_type", "")
        if mime and "pdf" not in mime.lower():
            return

        dois = extract_dois(caption)
        if not dois:
            return

        for doi in dois:
            doi_norm = doi.lower()
            # store first occurrence
            if doi_norm not in archive_index:
                archive_index[doi_norm] = (int(source_chat), int(msg.id))
                logger.info(f"Indexed DOI {doi_norm} -> ({source_chat}, {msg.id})")

    except Exception as e:
        logger.exception(f"Failed to index message {getattr(msg, 'id', None)}: {e}")


# ------------------
# Build the index at startup
# ------------------
async def build_index(client: TelegramClient):
    logger.info("Building archive index from TARGET_GROUP_IDS...")
    for raw in TARGET_GROUP_IDS:
        chat = parse_chat_identifier(raw)
        if chat is None:
            continue

        logger.info(f"Scanning archive channel: {raw} ({chat})")
        try:
            # Iterate over messages (oldest first)
            async for msg in client.iter_messages(chat, reverse=True):
                await add_message_to_index(msg, chat)
        except Exception as e:
            logger.exception(f"Error scanning {raw}: {e}")

    logger.info(f"Index built. {len(archive_index)} DOIs indexed.")


# ------------------
# Event handlers
# ------------------

async def handle_source_message(event: events.NewMessage.Event):
    msg = event.message
    chat_id = event.chat_id

    # Only monitor configured source groups
    if SOURCE_GROUP_IDS and (str(chat_id) not in SOURCE_GROUP_IDS and chat_id not in [parse_chat_identifier(x) for x in SOURCE_GROUP_IDS]):
        return

    text = msg.message if isinstance(msg.message, str) else None
    caption = getattr(msg, "caption", None)
    combined = "".join([p for p in [text or "", caption or ""]])

    dois = extract_dois(combined)
    if not dois:
        return

    # If more than one DOI, ignore (as per your earlier requirement) — you can change this
    if len(dois) != 1:
        logger.info(f"Message {msg.id} in {chat_id} has {len(dois)} DOIs; ignoring.")
        return

    doi = dois[0].lower()
    logger.info(f"Detected DOI: {doi} in chat {chat_id} msg {msg.id}")

    # Lookup in index
    entry = archive_index.get(doi)
    if not entry:
        logger.info(f"No match found for DOI {doi}")
        return

    src_chat, src_msg_id = entry
    logger.info(f"Found DOI {doi} in archive ({src_chat}, {src_msg_id}) — forwarding to {chat_id}")

    try:
        # Forward the message from archive to the source chat
        await client.forward_messages(entity=chat_id, messages=src_msg_id, from_peer=src_chat)
        logger.info(f"Forwarded message {src_msg_id} from {src_chat} to {chat_id}")
    except Exception as e:
        logger.exception(f"Failed to forward message: {e}")


async def handle_target_new_message(event: events.NewMessage.Event):
    msg = event.message
    chat_id = event.chat_id

    # Only update index for configured target groups
    if TARGET_GROUP_IDS and (str(chat_id) not in TARGET_GROUP_IDS and chat_id not in [parse_chat_identifier(x) for x in TARGET_GROUP_IDS]):
        return

    await add_message_to_index(msg, chat_id)


# ------------------
# Main
# ------------------

if __name__ == "__main__":
    if not (API_ID and API_HASH and SESSION):
        logger.error("Missing API_ID, API_HASH or SESSION environment variables. Aborting.")
        raise SystemExit(1)

    # Create Telethon client using StringSession
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)

    # Attach event handlers
    client.add_event_handler(handle_source_message, events.NewMessage(chats=SOURCE_GROUP_IDS or None))
    client.add_event_handler(handle_target_new_message, events.NewMessage(chats=TARGET_GROUP_IDS or None))

    async def runner():
        await client.start()
        me = await client.get_me()
        logger.info(f"Logged in as: {me.username or me.first_name} ({me.id})")

        # Build initial index
        await build_index(client)

        logger.info("Listening for new DOI messages in source groups...")
        await client.run_until_disconnected()

    try:
        asyncio.run(runner())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down...")
        client.disconnect()
