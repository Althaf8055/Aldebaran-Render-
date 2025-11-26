import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.messages import SetMessageReaction
from telethon.tl.types import InputEmojiReaction

# ---------------------------------------------------------
# ENV VARIABLES
# ---------------------------------------------------------
API_ID = int(os.getenv('API_ID'))
API_HASH = int(os.getenv('API_HASH'))
SESSION_STRING = os.getenv('SESSION_STRING')  # USER SESSION
BOT_TOKEN = os.getenv('BOT_TOKEN')
SOURCE_GROUP_ID = int(os.getenv('SOURCE_GROUP_ID'))

if SOURCE_GROUP_ID > 0:
    SOURCE_GROUP_ID = -SOURCE_GROUP_ID  # supergroup correction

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
# HANDLE NEW MESSAGE
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    text = event.raw_text
    sender_id = event.sender_id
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

    print("PDF located! Sending user ping and forwarding...")

    try:
        # 1. Ping the user first
        await bot_client.send_message(
            entity=SOURCE_GROUP_ID,
            message=f"<a href='tg://user?id={sender_id}'>Hey!</a>, here's the PDF for DOI: {doi}",
            parse_mode="html",
            reply_to=event.message.id
        )

        # 2. Download PDF from user account into memory
        file_bytes = await pdf_msg.download_media(file=bytes)

        # 3. Send PDF via bot as a reply
        sent_msg = await bot_client.send_file(
            entity=SOURCE_GROUP_ID,
            file=file_bytes,
            caption=pdf_msg.text or "",
            reply_to=event.message.id,
            parse_mode="html"
        )

        print("PDF sent successfully as a reply!")

        # 4. React with thumbs up to the original message
        await bot_client(SetMessageReaction(
            peer=SOURCE_GROUP_ID,
            msg_id=event.message.id,
            reaction=InputEmojiReaction(emoticon='👍'),
            add=True
        ))
        print("Reacted with 👍 to the original message.")

    except Exception as e:
        print("Error handling PDF:", e)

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
