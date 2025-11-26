import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ---------------------------------------------------------
# ENV VARIABLES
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
# DOI REGEX
# ---------------------------------------------------------
DOI_PATTERN = r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+'

# ---------------------------------------------------------
# INIT CLIENTS
# ---------------------------------------------------------
user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client = TelegramClient("bot", API_ID, API_HASH)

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
    if not entries or len(entries) == 0:
        return None

    # Use the first entry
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
# HANDLE NEW MESSAGE
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    text = event.raw_text
    print("\n------------------------------------------------------")
    print("New message detected!")
    print("Text:", text)

    doi = extract_doi(text)
    print("Extracted DOI:", doi)

    if not doi:
        print("No valid DOI found.")
        return

    pdf_msg = await find_pdf_in_archive(doi)

    if not pdf_msg:
        print("No PDF found in archive for", doi)
        return

    print("PDF located! Forwarding as a reply...")

    try:
        # Forward the PDF as a reply to the DOI message
        await bot_client.forward_messages(
            entity=SOURCE_GROUP_ID,        # Destination chat/group
            messages=pdf_msg,              # The message object from user account
            from_peer=pdf_msg.sender_id,   # Original sender
            reply_to=event.message.id      # Reply to the DOI message
        )
        print("PDF forwarded successfully as a reply!")
    except Exception as e:
        print("Error forwarding PDF:", e)

# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------
async def main():
    print("Starting user client...")
    await user_client.start()

    print("Starting bot client...")
    await bot_client.start(bot_token=BOT_TOKEN)

    print("Both clients active!")
    print(f"Monitoring source group: {SOURCE_GROUP_ID}")

    await user_client.run_until_disconnected()

# ---------------------------------------------------------
# RUN
# ---------------------------------------------------------
if __name__ == "__main__":
    with user_client:
        user_client.loop.run_until_complete(main())
