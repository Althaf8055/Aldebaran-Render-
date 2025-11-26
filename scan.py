import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ---------------------------------------------------------
# ENV VARIABLES
# ---------------------------------------------------------
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
SESSION_STRING = os.getenv("SESSION_STRING")  # User account
BOT_TOKEN = os.getenv("BOT_TOKEN")
SOURCE_GROUP_ID = int(os.getenv("SOURCE_GROUP_ID"))

if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID  # supergroup correction

# ---------------------------------------------------------
# DOI REGEX
# ---------------------------------------------------------
DOI_PATTERN = r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+"

# ---------------------------------------------------------
# INIT CLIENTS
# ---------------------------------------------------------
user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client = TelegramClient("bot", API_ID, API_HASH)

# ---------------------------------------------------------
# GLOBALS
# ---------------------------------------------------------
BOT_ID = None
USER_ID = None

# Store mapping from DOI to original message ID
doi_message_map = {}

# ---------------------------------------------------------
# LOAD ARCHIVE.JSON
# ---------------------------------------------------------
def load_archive():
    try:
        with open("archive.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

# ---------------------------------------------------------
# EXTRACT DOI
# ---------------------------------------------------------
def extract_doi(text):
    if not text:
        return None
    dois = re.findall(DOI_PATTERN, text, re.IGNORECASE)
    if len(dois) != 1:
        return None
    return dois[0]

# ---------------------------------------------------------
# FIND PDF IN ARCHIVE
# ---------------------------------------------------------
async def find_pdf_in_archive(doi):
    archive = load_archive()
    if doi not in archive:
        return None
    entries = archive[doi]
    if not entries:
        return None
    entry = entries[0]
    group_id = int(entry["group_id"])
    message_id = int(entry["message_id"])
    try:
        msg = await user_client.get_messages(group_id, ids=message_id)
        if msg and msg.document:
            return msg
    except Exception as e:
        print(f"Error fetching archive message {message_id}: {e}")
    return None

# ---------------------------------------------------------
# USER CLIENT HANDLER
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    global doi_message_map

    # Ignore messages sent by the user or bot itself
    if event.sender_id in (USER_ID, BOT_ID):
        return

    text = event.raw_text
    doi = extract_doi(text)
    if not doi:
        return

    pdf_msg = await find_pdf_in_archive(doi)
    if not pdf_msg:
        print(f"No PDF found in archive for {doi}")
        return

    print(f"PDF found for DOI: {doi}, sending to bot...")

    # Store original message ID to map DOI → source message
    doi_message_map[doi] = event.message.id

    try:
        # Send PDF to bot as private message
        await user_client.send_file(
            BOT_ID,
            pdf_msg.document,
            caption=pdf_msg.text or doi,
            parse_mode="html",
            force_document=True
        )
        # Optionally send DOI as separate message to bot (if needed)
        await user_client.send_message(BOT_ID, f"DOI:{doi}")
        print(f"PDF sent to bot for DOI: {doi}")
    except Exception as e:
        print(f"Error sending PDF to bot: {e}")

# ---------------------------------------------------------
# BOT CLIENT HANDLER
# ---------------------------------------------------------
@bot_client.on(events.NewMessage(from_users=USER_ID))
async def handle_from_user(event):
    # This handler listens for PDFs sent by the user client
    try:
        # Find DOI in caption or in next message
        doi = None
        if event.message.document and event.message.caption:
            doi = extract_doi(event.message.caption)
        elif event.message.text and event.message.text.startswith("DOI:"):
            doi = event.message.text.split("DOI:")[1].strip()

        if not doi or doi not in doi_message_map:
            return

        original_message_id = doi_message_map[doi]

        # Send PDF as reply to the original message in source group
        await bot_client.send_file(
            SOURCE_GROUP_ID,
            file=event.message.document,
            caption=event.message.caption or "",
            reply_to=original_message_id,
            parse_mode="html"
        )
        print(f"PDF sent as reply for DOI: {doi}")

        # Remove DOI from map
        doi_message_map.pop(doi, None)

    except Exception as e:
        print(f"Error sending PDF as reply: {e}")

# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------
async def main():
    global BOT_ID, USER_ID

    print("Starting user client...")
    await user_client.start()
    print("Starting bot client...")
    await bot_client.start(bot_token=BOT_TOKEN)

    BOT_ID = (await bot_client.get_me()).id
    USER_ID = (await user_client.get_me()).id

    print(f"Monitoring source group: {SOURCE_GROUP_ID}")
    await user_client.run_until_disconnected()

# ---------------------------------------------------------
# RUN
# ---------------------------------------------------------
if __name__ == "__main__":
    with user_client:
        user_client.loop.run_until_complete(main())
