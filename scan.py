import os
import re
import json
from io import BytesIO
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import InputReactionEmoji

# ---------------------------------------------------------
# ENV VARIABLES
# ---------------------------------------------------------
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
SESSION_STRING = os.getenv("SESSION_STRING")   # User session for reactions
BOT_TOKEN = os.getenv("BOT_TOKEN")
SOURCE_GROUP_ID = int(os.getenv("SOURCE_GROUP_ID"))

if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID

# ---------------------------------------------------------
# DOI REGEX
# ---------------------------------------------------------
DOI_PATTERN = r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+"

# ---------------------------------------------------------
# INIT CLIENTS
# ---------------------------------------------------------
user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)  # User for reactions
bot_client = TelegramClient("bot", API_ID, API_HASH)  # Bot for sending files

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
# FIND FILE IN ARCHIVE
# ---------------------------------------------------------
async def find_file_in_archive(doi):
    archive = load_archive()
    if doi not in archive:
        return None
    entry = archive[doi][0]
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
@bot_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    doi = extract_doi(event.raw_text)
    if not doi:
        return

    print(f"DOI detected: {doi}")

    original_msg = await find_file_in_archive(doi)
    if not original_msg:
        print("File not found in archive.")
        return

    try:
        # Download file into memory
        file_bytes = await original_msg.download_media(file=BytesIO)
        original_name = original_msg.file.name or "unnamed"
        # Ensure filename ends with .pdf
        if not original_name.lower().endswith(".pdf"):
            original_name += ".pdf"

        # Send as reply
        await bot_client.send_file(
            entity=SOURCE_GROUP_ID,
            file=file_bytes,
            caption=original_msg.text or "",
            reply_to=event.message.id,
            file_name=original_name
        )

        print("File sent successfully!")

        # React with thumbs up via user account
        await user_client(SendReactionRequest(
            peer=SOURCE_GROUP_ID,
            msg_id=event.message.id,
            reaction=InputReactionEmoji('👍')
        ))
        print("Reacted with 👍 using user account!")

    except Exception as e:
        print("Error sending file or reacting:", e)

# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------
async def main():
    print("Starting user client (for reactions)...")
    await user_client.start()
    print("Starting bot client (for sending files)...")
    await bot_client.start(bot_token=BOT_TOKEN)
    print(f"Monitoring group: {SOURCE_GROUP_ID}")
    await bot_client.run_until_disconnected()

# ---------------------------------------------------------
# RUN
# ---------------------------------------------------------
if __name__ == "__main__":
    with bot_client:
        bot_client.loop.run_until_complete(main())
