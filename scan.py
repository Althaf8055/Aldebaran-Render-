#!/usr/bin/env python3
"""
Hybrid DOI Forwarder
--------------------
Telethon (MTProto) + Bot API hybrid:
- Telethon (user session) scans TARGET_GROUP_IDS and indexes DOI -> (chat_id, msg_id)
- Telethon listens to SOURCE_GROUP_IDS for new messages with exactly ONE DOI
- When DOI matches, Telethon downloads the PDF to a temp file
- The Bot (BOT_TOKEN) uploads the PDF to the source chat using Bot API (so it appears from the bot)
- processed.json is maintained locally and optionally pushed to GitHub if GITHUB_* env vars are set

Env vars required:
- API_ID, API_HASH, SESSION          # for Telethon (user session)
- BOT_TOKEN                          # for sending file as a bot
- SOURCE_GROUP_IDS (comma separated) # where DOI messages arrive
- TARGET_GROUP_IDS (comma separated) # archive channels to index
- PROCESSED_PATH (optional, default=processed.json)
- GITHUB_TOKEN (optional)            # to push processed.json updates
- GITHUB_REPO (optional)             # format: owner/repo
- GITHUB_BRANCH (optional, default=main)

Save as: hybrid_telethon_bot.py
"""

import os
import re
import json
import base64
import tempfile
import logging
import asyncio
from typing import Dict, Tuple, Optional, List

import requests
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import Message

# ----------------- CONFIG -----------------
API_ID = int(os.environ.get("API_ID", 0))
API_HASH = os.environ.get("API_HASH")
SESSION = os.environ.get("SESSION")
BOT_TOKEN = os.environ.get("BOT_TOKEN")

SOURCE_GROUP_IDS = [x.strip() for x in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if x.strip()]
TARGET_GROUP_IDS = [x.strip() for x in os.environ.get("TARGET_GROUP_IDS", "").split(",") if x.strip()]

PROCESSED_PATH = os.environ.get("PROCESSED_PATH", "processed.json")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO")
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

DOI_REGEX = r"10\.\d{4,9}/[-._;()/:A-Z0-9]+"

# In-memory index: doi -> (chat_id, msg_id, caption)
archive_index: Dict[str, Tuple[int, int, Optional[str]]] = {}
# processed source message ids to avoid duplicates
processed: Dict[str, dict] = {}

# ------------ Helpers ----------------

def parse_chat_identifier(x: str):
    x = x.strip()
    if not x:
        return None
    if x.lstrip("-").isdigit():
        return int(x)
    return x


def extract_dois(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return [m for m in re.findall(DOI_REGEX, text, flags=re.IGNORECASE)]


def load_processed():
    global processed
    if os.path.exists(PROCESSED_PATH):
        try:
            with open(PROCESSED_PATH, "r", encoding="utf-8") as f:
                processed = json.load(f)
                logger.info(f"Loaded processed ({len(processed)}) from {PROCESSED_PATH}")
        except Exception:
            logger.exception("Failed to load processed.json; starting fresh")
            processed = {}
    else:
        processed = {}


def save_processed():
    try:
        with open(PROCESSED_PATH, "w", encoding="utf-8") as f:
            json.dump(processed, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved processed ({len(processed)}) to {PROCESSED_PATH}")
        # optionally push to GitHub
        if GITHUB_TOKEN and GITHUB_REPO:
            try:
                push_file_to_github(PROCESSED_PATH, GITHUB_REPO, GITHUB_BRANCH, GITHUB_TOKEN)
            except Exception:
                logger.exception("Failed to push processed.json to GitHub")
    except Exception:
        logger.exception("Failed to save processed.json")


# Minimal GitHub file put (create/update)
def push_file_to_github(path: str, repo: str, branch: str, token: str):
    import base64
    api = f"https://api.github.com/repos/{repo}/contents/{os.path.basename(path)}"
    headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
    with open(path, "rb") as f:
        content = f.read()
    b64 = base64.b64encode(content).decode("utf-8")

    # get sha if exists
    resp = requests.get(api + f"?ref={branch}", headers=headers)
    if resp.status_code == 200:
        sha = resp.json().get("sha")
    else:
        sha = None

    payload = {
        "message": f"Update {os.path.basename(path)}",
        "content": b64,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    r = requests.put(api, headers=headers, json=payload)
    if r.status_code not in (200, 201):
        logger.error(f"GitHub upload failed: {r.status_code} {r.text}")
    else:
        logger.info("Pushed processed.json to GitHub")


# ------------ Bot (send via Bot API) ----------------

def send_document_via_bot(chat_id: int, file_path: str, caption: Optional[str]):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
    with open(file_path, "rb") as f:
        files = {"document": f}
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        r = requests.post(url, data=data, files=files, timeout=120)
    if r.status_code != 200:
        logger.error(f"Bot send failed: {r.status_code} {r.text}")
        return False
    return True


# ------------ Indexing & Telethon listeners ----------------

async def add_message_to_index(msg: Message, source_chat):
    try:
        caption = None
        if getattr(msg, "caption", None):
            caption = msg.caption
        elif getattr(msg, "message", None) and isinstance(msg.message, str):
            caption = msg.message

        if not msg.document:
            return

        mime = getattr(msg.document, "mime_type", "")
        if mime and "pdf" not in mime.lower():
            return

        dois = extract_dois(caption)
        if not dois:
            return

        for doi in dois:
            key = doi.lower()
            if key not in archive_index:
                archive_index[key] = (int(source_chat), int(msg.id), caption)
                logger.info(f"Indexed DOI {key} -> ({source_chat}, {msg.id})")
    except Exception:
        logger.exception("Failed to index message")


async def build_index(client: TelegramClient):
    logger.info("Building archive index from TARGET_GROUP_IDS...")
    for raw in TARGET_GROUP_IDS:
        chat = parse_chat_identifier(raw)
        if chat is None:
            continue
        logger.info(f"Scanning archive channel: {raw} ({chat})")
        try:
            async for msg in client.iter_messages(chat, reverse=True):
                await add_message_to_index(msg, chat)
        except Exception:
            logger.exception(f"Error scanning {raw}")
    logger.info(f"Index built. {len(archive_index)} DOIs indexed.")


# When a DOI appears in a source group
async def on_source_message(event: events.NewMessage.Event):
    msg = event.message
    chat_id = event.chat_id

    # only if configured
    if SOURCE_GROUP_IDS and (str(chat_id) not in SOURCE_GROUP_IDS and chat_id not in [parse_chat_identifier(x) for x in SOURCE_GROUP_IDS]):
        return

    text = msg.message if isinstance(msg.message, str) else None
    caption = getattr(msg, "caption", None)
    combined = "".join([p for p in [text or "", caption or ""]])

    dois = extract_dois(combined)
    if not dois:
        return
    if len(dois) != 1:
        logger.info(f"Ignoring message {msg.id} in {chat_id} with {len(dois)} DOIs")
        return

    doi = dois[0].lower()
    logger.info(f"Detected DOI: {doi} in source {chat_id} msg {msg.id}")

    # skip if processed
    key = f"{chat_id}:{msg.id}"
    if key in processed:
        logger.info("Already processed")
        return

    entry = archive_index.get(doi)
    if not entry:
        logger.info(f"No archive match for DOI {doi}")
        return

    src_chat, src_msg_id, src_caption = entry
    logger.info(f"Match found in archive {src_chat}/{src_msg_id}; downloading")

    # download via Telethon
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmpf:
            tmp_path = tmpf.name
        await event.client.download_media(await event.client.get_messages(src_chat, ids=src_msg_id), file=tmp_path)
        logger.info(f"Downloaded to {tmp_path}")

        # send via Bot API (blocking) in executor
        loop = asyncio.get_event_loop()
        ok = await loop.run_in_executor(None, send_document_via_bot, chat_id, tmp_path, src_caption)
        if ok:
            processed[key] = {"doi": doi, "archive": [src_chat, src_msg_id]}
            save_processed()
            logger.info("Processed and saved")
        else:
            logger.error("Failed to send document via bot")
    except Exception:
        logger.exception("Failed processing DOI message")


# When a new message appears in target archive: index it
async def on_target_message(event: events.NewMessage.Event):
    msg = event.message
    chat_id = event.chat_id
    if TARGET_GROUP_IDS and (str(chat_id) not in TARGET_GROUP_IDS and chat_id not in [parse_chat_identifier(x) for x in TARGET_GROUP_IDS]):
        return
    await add_message_to_index(msg, chat_id)


# --------------- Main -----------------
if __name__ == "__main__":
    if not (API_ID and API_HASH and SESSION and BOT_TOKEN):
        logger.error("Missing required env vars: API_ID, API_HASH, SESSION, BOT_TOKEN")
        raise SystemExit(1)

    # normalize lists
    SOURCE_GROUP_IDS = [parse_chat_identifier(x) for x in SOURCE_GROUP_IDS]
    TARGET_GROUP_IDS = [parse_chat_identifier(x) for x in TARGET_GROUP_IDS]

    load_processed()

    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)

    client.add_event_handler(on_source_message, events.NewMessage(chats=SOURCE_GROUP_IDS or None))
    client.add_event_handler(on_target_message, events.NewMessage(chats=TARGET_GROUP_IDS or None))

    async def runner():
        await client.start()
        me = await client.get_me()
        logger.info(f"Logged in as {me.username or me.first_name} ({me.id})")

        # build index (can take time)
        await build_index(client)

        logger.info("Index ready. Listening for DOI messages...")
        await client.run_until_disconnected()

    try:
        asyncio.run(runner())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down")
        client.disconnect()
