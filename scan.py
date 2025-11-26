import os
import re
import logging
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Environment variables
BOT_TOKEN = os.getenv('BOT_TOKEN')
SOURCE_GROUP_IDS = [int(id.strip()) for id in os.getenv('SOURCE_GROUP_IDS', '').split(',') if id.strip()]
TARGET_GROUP_IDS = [int(id.strip()) for id in os.getenv('TARGET_GROUP_IDS', '').split(',') if id.strip()]

# DOI pattern - matches common DOI formats
DOI_PATTERN = re.compile(
    r'(?:https?://)?(?:dx\.)?doi\.org/([^\s]+)|'
    r'\b(10\.\d{4,}(?:\.\d+)?/[^\s]+)\b',
    re.IGNORECASE
)

# Store archive messages {doi: message_id}
archive_cache = {}

def extract_dois(text: str) -> list:
    """Extract DOIs from text"""
    if not text:
        return []
    
    dois = []
    matches = DOI_PATTERN.findall(text)
    for match in matches:
        doi = match[0] if match[0] else match[1]
        doi = doi.strip().rstrip('.,;:)')
        dois.append(doi.lower())
    
    return list(set(dois))

async def index_archive_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Index messages from archive channels"""
    message = update.message or update.channel_post
    
    if not message or message.chat_id not in TARGET_GROUP_IDS:
        return
    
    # Check if message has a document (PDF)
    if not message.document:
        return
    
    # Extract DOIs from caption
    caption = message.caption or ""
    dois = extract_dois(caption)
    
    if dois:
        for doi in dois:
            archive_cache[doi] = {
                'message_id': message.message_id,
                'chat_id': message.chat_id
            }
        logger.info(f"Indexed {len(dois)} DOIs from archive message {message.message_id}")

async def search_and_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Search for DOI in source channels and forward if found in archive"""
    message = update.message or update.channel_post
    
    if not message or message.chat_id not in SOURCE_GROUP_IDS:
        return
    
    # Extract DOIs from message text
    text = message.text or message.caption or ""
    dois = extract_dois(text)
    
    if not dois:
        return
    
    logger.info(f"Found {len(dois)} DOIs in source message: {dois}")
    
    # Check each DOI against archive
    for doi in dois:
        if doi in archive_cache:
            archive_info = archive_cache[doi]
            try:
                # Forward the PDF from archive to source channel
                await context.bot.forward_message(
                    chat_id=message.chat_id,
                    from_chat_id=archive_info['chat_id'],
                    message_id=archive_info['message_id']
                )
                logger.info(f"Forwarded PDF for DOI: {doi}")
            except Exception as e:
                logger.error(f"Error forwarding message for DOI {doi}: {e}")
        else:
            logger.info(f"DOI not found in archive: {doi}")

async def load_archive(application: Application):
    """Load existing archive messages on startup"""
    logger.info("Loading archive messages...")
    
    for target_id in TARGET_GROUP_IDS:
        try:
            # Get recent messages from archive channel
            offset_id = 0
            count = 0
            
            # Fetch messages in batches
            for _ in range(10):  # Limit to 1000 recent messages (100 per batch)
                try:
                    # This is a simplified approach - in production, you'd need to iterate properly
                    # Telegram bots have limited history access, so consider using a database
                    break
                except Exception as e:
                    logger.error(f"Error loading archive from {target_id}: {e}")
                    break
            
            logger.info(f"Loaded {count} messages from archive {target_id}")
        except Exception as e:
            logger.error(f"Error accessing archive channel {target_id}: {e}")
    
    logger.info("Archive loading complete")

def main():
    """Start the bot"""
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is required")
    
    if not SOURCE_GROUP_IDS or not TARGET_GROUP_IDS:
        raise ValueError("SOURCE_GROUP_IDS and TARGET_GROUP_IDS must be configured")
    
    logger.info(f"Starting bot with {len(SOURCE_GROUP_IDS)} source and {len(TARGET_GROUP_IDS)} target channels")
    
    # Create application
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Add handlers
    # Handler for archive channels (to index PDFs)
    application.add_handler(
        MessageHandler(
            filters.Document.PDF & filters.ChatType.CHANNEL,
            index_archive_message
        )
    )
    
    # Handler for source channels (to detect DOIs)
    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.ChatType.CHANNEL,
            search_and_forward
        )
    )
    
    # Also check captions in source channels
    application.add_handler(
        MessageHandler(
            filters.CAPTION & filters.ChatType.CHANNEL,
            search_and_forward
        )
    )
    
    # Start the bot
    logger.info("Bot started successfully")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
