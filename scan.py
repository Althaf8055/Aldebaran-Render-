import os
import re
import json
from io import BytesIO
from telethon import TelegramClient, events, functions, types
from telethon.sessions import StringSession
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter

# ---------------------------------------------------------
# ENV VARIABLES
# ---------------------------------------------------------
API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
SESSION_STRING = os.getenv("SESSION_STRING")   # USER SESSION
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
# FIND ORIGINAL MESSAGE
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
# CONVERT ANY FILE TO PDF
# ---------------------------------------------------------
def convert_to_pdf(file_bytes, original_name):
    # If already PDF → return as is
    if original_name.lower().endswith(".pdf"):
        return file_bytes, original_name

    pdf_buffer = BytesIO()
    c = canvas.Canvas(pdf_buffer, pagesize=letter)
    c.setFont("Helvetica", 12)
    c.drawString(50, 750, f"Converted file: {original_name}")

    # Embed raw bytes as text (hex) – generic fallback
    c.setFont("Helvetica", 8)
    y = 720
    hex_dump = file_bytes.hex()
    for i in range(0, len(hex_dump), 80):
        line = hex_dump[i:i+80]
        c.drawString(50, y, line)
        y -= 12
        if y < 50:
            c.showPage()
            y = 750

    c.showPage()
    c.save()
    return pdf_buffer.getvalue(), original_name.rsplit(".", 1)[0] + ".pdf"

# ---------------------------------------------------------
# HANDLE NEW MESSAGE
# ---------------------------------------------------------
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    bot_me = await bot_client.get_me()
    if event.sender_id == bot_me.id:
        return  # prevent infinite loop

    doi = extract_doi(event.raw_text)
    if not doi:
        return

    print(f"\nDOI detected: {doi}")
    original_msg = await find_file_in_archive(doi)
    if not original_msg:
        print("File not found in archive.")
        return

    print("File found. Processing...")

    try:
        # Download original file
        file_bytes = await original_msg.download_media(file=bytes)
        original_name = original_msg.file.name or "unnamed.bin"

        # Convert to PDF if needed
        pdf_bytes, pdf_name = convert_to_pdf(file_bytes, original_name)

        # Send PDF back as reply
        await bot_client.send_file(
            entity=SOURCE_GROUP_ID,
            file=pdf_bytes,
            caption=original_msg.text or "",
            reply_to=event.message.id,
            file_name=pdf_name,
            parse_mode="markdown"
        )

        # React with 👍 using SendReactionRequest
        await bot_client(functions.messages.SendReactionRequest(
            peer=event.chat_id,
            msg_id=event.message.id,
            reaction=types.ReactionEmoji('👍')
        ))

        print("Sent PDF successfully and reacted with 👍!")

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
