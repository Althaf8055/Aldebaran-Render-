#!/usr/bin/env python3
import os
import re
import json
import asyncio
import logging

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telegram import Bot

# -----------------------------
# ENV CONFIG
# -----------------------------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STR = os.environ["SESSION_STR"]  # Telethon string session

BOT_TOKEN = os.environ["BOT_TOKEN"]

SOURCE_GROUP_IDS = [
    int(x.strip()) for x in os.environ["SOURCE_GROUP_IDS"].split(",")
]

ARCHIVE_GROUP_ID = int(os.environ["ARCHIVE_GROUP_ID"])

ARCHIVE_JSON_PATH = "archive.json"

# -----------------------------
# REGEX
# -----------------------------
DOI_REGEX = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)

# -----------------------------
# LOAD ARCHIVE.JSON
# -----------------------------
with open(ARCHIVE_JSON_PATH, "r", encoding="utf-8") as f:
    ARCHIVE = json.load(f)

# -----------------------------
# TELETHON + BOT INIT
# -----------------------------
client = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
bot = Bot(BOT_TOKEN)


# -----------------------------------------------------
# HELPERS
# -----------------------------------------------------
async def find_pdf_in_archive(doi: str, client: TelegramClient):
    """
    Given a DOI, return the PDF message (document + caption) from archive group.
    Returns (document, caption) or (None, None)
    """

    if doi not in ARCHIVE:
        return None, None

    # Each entry has group_id and message_id
    entries = ARCHIVE[doi]

    # We expect multiple messages but normally only one
    for entry in entries:
        group_id = entry["group_id"]
        msg_id = entry["message_id"]

        try:
            msg = await client.get_messages(group_id, ids=msg_id)
        except:
            continue

        if msg and msg.document:  # must be a file
            return msg, msg.message  # (pdf_message, caption)

    return None, None


# -----------------------------------------------------
# MAIN HANDLER
# -----------------------------------------------------
@client.on(events.NewMessage(chats=SOURCE_GROUP_IDS))
async def handler(event):

    if not event.raw_text:
        return

    # Find DOIs
    found = DOI_REGEX.findall(event.raw_text)

    # MUST contain exactly ONE DOI
    if len(found) != 1:
        return

    doi = found[0]

    # Check if DOI exists in archive
    pdf_msg, caption = await find_pdf_in_archive(doi, client)

    if not pdf_msg:
        # Not in archive → ignore silently
        return

    # Send PDF via BOT
    try:
        await bot.send_document(
            chat_id=event.chat_id,
            document=await pdf_msg.download_media(bytes),
            caption=caption or ""
        )

        print(f"[OK] Sent PDF for DOI {doi} to {event.chat_id}")

    except Exception as e:
        print("BOT SEND ERROR:", e)


# -----------------------------------------------------
# RUN
# -----------------------------------------------------
async def main():
    print("Starting Telethon listener...")
    await client.start()
    await client.run_until_disconnected()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
