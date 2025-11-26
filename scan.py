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
SESSION_STRING = os.getenv("SESSION_STRING")   # USER SESSION
BOT_TOKEN = os.getenv("BOT_TOKEN")
SOURCE_GROUP_ID = int(os.getenv("SOURCE_GROUP_ID"))

# Supergroups must be negative
if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID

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
# LOAD ARCHIVE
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
# FIND ORIGINAL MESSAGE FROM ARCHIVE
# ---------------------------------------------------------
async def find_file_in_archive(doi):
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
        print(f"Error fetching archived message {message_id}: {e}")

    return None

# ---------------------------------------------------------
# HANDLE NEW MESSAGE
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):

    # Prevent infinite loops — ignore bot messages
    bot_me = await bot_client.get_me()
    if event.sender_id == bot_me.id:
        return

    doi = extract_doi(event.raw_text)
    if not doi:
        return

    print(f"\nDOI detected: {doi}")

    original_msg = await find_file_in_archive(doi)
    if not original_msg:
        print("File not found in archive.")
        return

    print("File found. Sending...")

    try:
        # Download original file in memory with correct format
        file_bytes = await original_msg.download_media(file=bytes)

        # Send file back as reply, original format preserved
        await bot_client.send_file(
            entity=SOURCE_GROUP_ID,
            file=file_bytes,
            caption=original_msg.text or "",
            reply_to=event.message.id,
            parse_mode="markdown"
        )

        # React with thumbs up 👍
        await bot_client.reaction(event.message, '👍', add=True)

        print("Sent successfully with 👍 reaction!")

    except Exception as e:
        print("Error sending file:", e)

# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------
async def main():
    print("Starting user client...")
    await user_client.start()

    print("Starting bot client...")
    await bot_client.start(bot_token=BOT_TOKEN)

    print(f"Monitoring group: {SOURCE_GROUP_ID}")
    await user_client.run_until_disconnected()

# ---------------------------------------------------------
# RUN
# ---------------------------------------------------------
if __name__ == "__main__":
    with user_client:
        user_client.loop.run_until_complete(main())
