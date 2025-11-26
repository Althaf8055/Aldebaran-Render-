import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# -------------------------
# ENV VARIABLES
# -------------------------
API_ID = int(os.getenv('API_ID'))
API_HASH = os.getenv('API_HASH')
SESSION_STRING = os.getenv('SESSION_STRING')  # User account session
BOT_TOKEN = os.getenv('BOT_TOKEN')
SOURCE_GROUP_ID = int(os.getenv('SOURCE_GROUP_ID'))

if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID  # ensure supergroup

# -------------------------
# DOI REGEX
# -------------------------
DOI_PATTERN = r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+'

# -------------------------
# CLIENTS
# -------------------------
user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client = TelegramClient("bot", API_ID, API_HASH)

# -------------------------
# GLOBALS
# -------------------------
BOT_ID = None
USER_ID = None

# -------------------------
# LOAD ARCHIVE
# -------------------------
def load_archive():
    try:
        with open("archive.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

# -------------------------
# EXTRACT DOI
# -------------------------
def extract_doi(text):
    if not text:
        return None
    dois = re.findall(DOI_PATTERN, text, re.IGNORECASE)
    if len(dois) != 1:
        return None
    return dois[0]

# -------------------------
# FIND PDF
# -------------------------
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

# -------------------------
# HANDLE NEW MESSAGE
# -------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    # --- Prevent infinite loop: ignore messages from bot or user client ---
    if event.sender_id in (BOT_ID, USER_ID):
        return

    text = event.raw_text
    doi = extract_doi(text)
    if not doi:
        return

    pdf_msg = await find_pdf_in_archive(doi)
    if not pdf_msg:
        print(f"No PDF found for DOI: {doi}")
        return

    print(f"PDF found for DOI: {doi}, sending as reply...")

    try:
        # Download PDF into memory
        file_bytes = await pdf_msg.download_media(file=bytes)

        # Send PDF as true reply with HTML formatting
        await bot_client.send_file(
            SOURCE_GROUP_ID,
            file=file_bytes,
            caption=pdf_msg.text or "",
            reply_to=event.message.id,
            parse_mode="html"
        )
        print(f"PDF sent successfully for DOI: {doi}")

    except Exception as e:
        print(f"Error sending PDF: {e}")

# -------------------------
# MAIN
# -------------------------
async def main():
    global BOT_ID, USER_ID
    await user_client.start()
    await bot_client.start(bot_token=BOT_TOKEN)

    # Store bot/user IDs once for loop prevention
    BOT_ID = (await bot_client.get_me()).id
    USER_ID = (await user_client.get_me()).id

    print(f"Monitoring source group: {SOURCE_GROUP_ID}")
    await user_client.run_until_disconnected()

# -------------------------
# RUN
# -------------------------
if __name__ == "__main__":
    with user_client:
        user_client.loop.run_until_complete(main())
