import os
import re
import json
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename

# Load environment variables
API_ID = os.getenv('API_ID')
API_HASH = os.getenv('API_HASH')
SESSION_STRING = os.getenv('SESSION_STRING')  # User account session
BOT_TOKEN = os.getenv('BOT_TOKEN')  # Bot token
SOURCE_GROUP_ID = int(os.getenv('SOURCE_GROUP_ID'))
ARCHIVE_CHANNEL_ID = int(os.getenv('ARCHIVE_CHANNEL_ID'))

# DOI regex pattern - matches standard DOI format
DOI_PATTERN = r'\b(10\.\d{4,}(?:\.\d+)*\/(?:(?!["&\'<>])\S)+)\b'

# Initialize user client (for fetching from archive)
user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)

# Initialize bot client (for sending to source group)
bot_client = TelegramClient('bot', API_ID, API_HASH)

# Load archive.json
def load_archive():
    try:
        with open('archive.json', 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}

# Extract DOI from message
def extract_doi(text):
    if not text:
        return None
    
    # Find all DOIs in the message
    dois = re.findall(DOI_PATTERN, text, re.IGNORECASE)
    
    # Return None if there are multiple DOIs or no DOIs
    if len(dois) != 1:
        return None
    
    return dois[0].lower()

# Search for PDF in archive channel using user account
async def find_pdf_in_archive(doi):
    archive = load_archive()
    
    # Check if DOI exists in archive.json
    if doi in archive:
        # Get the first entry from the array (to avoid duplicates)
        entries = archive[doi]
        if entries and len(entries) > 0:
            first_entry = entries[0]
            group_id = first_entry.get('group_id')
            message_id = first_entry.get('message_id')
            
            try:
                # Fetch the message from the archive channel using USER account
                message = await user_client.get_messages(group_id, ids=message_id)
                if message and message.document:
                    return message
            except Exception as e:
                print(f"Error fetching message {message_id} from group {group_id}: {e}")
    
    return None

# User client monitors the source group
@user_client.on(events.NewMessage(chats=SOURCE_GROUP_ID))
async def handle_new_message(event):
    try:
        # Extract DOI from the message
        doi = extract_doi(event.message.text)
        
        if not doi:
            return  # Ignore if no DOI or multiple DOIs found
        
        print(f"DOI detected: {doi}")
        
        # Search for PDF in archive using user account
        archive_message = await find_pdf_in_archive(doi)
        
        if not archive_message:
            print(f"No PDF found for DOI: {doi}")
            return  # Ignore if DOI not found in archive
        
        print(f"PDF found for DOI: {doi}, sending via bot...")
        
        # Send the PDF as a reply using the BOT
        await bot_client.send_file(
            SOURCE_GROUP_ID,
            archive_message.document,
            caption=archive_message.text,
            reply_to=event.message.id,
            parse_mode='html'  # Preserves bold and hyperlinks
        )
        
        print(f"PDF sent successfully for DOI: {doi}")
        
    except Exception as e:
        print(f"Error handling message: {e}")

async def main():
    # Start both clients
    await user_client.start()
    await bot_client.start(bot_token=BOT_TOKEN)
    
    print("User client started successfully!")
    print("Bot client started successfully!")
    print(f"Monitoring source group: {SOURCE_GROUP_ID}")
    print(f"Archive channel: {ARCHIVE_CHANNEL_ID}")
    
    # Keep both clients running
    await user_client.run_until_disconnected()

if __name__ == '__main__':
    with user_client:
        user_client.loop.run_until_complete(main())
