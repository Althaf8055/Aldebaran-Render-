import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ---------------------------------------------------------
# LOAD ENV VARIABLES
# ---------------------------------------------------------
API_ID = int(os.getenv('API_ID'))
API_HASH = os.getenv('API_HASH')
SESSION_STRING = os.getenv('SESSION_STRING')  # USER SESSION
BOT_TOKEN = os.getenv('BOT_TOKEN')
SOURCE_GROUP_ID = int(os.getenv('SOURCE_GROUP_ID'))

# Supergroups must be negative
if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID

# ---------------------------------------------------------
# DOI REGEX (stable)
# ---------------------------------------------------------
DOI_PATTERN = r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+'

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
# FIND PDF IN ARCHIVE
# Supports archive.json like:
# [
#   ["-1001143619054", 306379],
#   ["-1001143619054", 302178]
# ]
# ---------------------------------------------------------
async def find_pdf_in_archive(doi):
    archive = load_archive()

    if doi not in archive:
        return None

    entries = archive[doi]
    if not entries:
        return None

    # Expect: ["group_id", message_id]
    group_id = int(entries[0][0])
    message_id = int(entries[0][1])

    try:
        msg = await user_client.get_messages(group_id, ids=message_id)
        if msg and msg.document:
            return msg
    except Exception as e:
        print(f"Error fetching message {message_id} from archive: {e}")

    return None

# ---------------------------------------------------------
# MESSAGE HANDLER
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):

    text = event.raw_text
    print("------------------------------------------------------")
    print("New message received!")
    print("Text:", text)

    doi = extract_doi(text)
    print("Extracted DOI:", doi)

    if not doi:
        print("No valid DOI found.")
        return

    # Search in archive
    pdf_msg = await find_pdf_in_archive(doi)

    if not pdf_msg:
        print("No PDF found in archive for:", doi)
        return

    print("PDF found. Sending reply...")

    try:
        await bot_client.send_file(
            SOURCE_GROUP_ID,
            pdf_msg.document,
            caption=pdf_msg.text or "",
            reply_to=event.message.id,
            parse_mode="html"
        )
        print("PDF sent successfully!")

    except Exception as e:
        print("Error sending PDF:", e)

# ---------------------------------------------------------
# MAIN LOOP
# ---------------------------------------------------------
async def main():
    print("Starting USER client...")
    await user_client.start()

    print("Starting BOT client...")
    await bot_client.start(bot_token=BOT_TOKEN)

    print("Both clients started!")
    print("Monitoring group:", SOURCE_GROUP_ID)
    print("Waiting for messages...")

    await user_client.run_until_disconnected()

# ---------------------------------------------------------
# RUN
# ---------------------------------------------------------
if __name__ == "__main__":
    with user_client:
        user_client.loop.run_until_complete(main())
