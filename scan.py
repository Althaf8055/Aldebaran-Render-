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

# Store archive messages {doi: message_info}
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

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle all incoming messages"""
    message = update.message or update.channel_post
    
    if not message:
        return
    
    chat_id = message.chat_id
    
    logger.info(f"Received message from chat_id: {chat_id}")
    
    # Handle archive channel messages (TARGET - store PDFs)
    if chat_id in TARGET_GROUP_IDS:
        if message.document:
            caption = message.caption or ""
            dois = extract_dois(caption)
            
            if dois:
                for doi in dois:
                    archive_cache[doi] = {
                        'message_id': message.message_id,
                        'chat_id': chat_id
                    }
                logger.info(f"✓ Indexed {len(dois)} DOIs from archive: {dois}")
            else:
                logger.info(f"PDF in archive has no DOIs in caption")
        return
    
    # Handle source channel messages (SOURCE - search for DOIs)
    if chat_id in SOURCE_GROUP_IDS:
        text = message.text or message.caption or ""
        dois = extract_dois(text)
        
        if dois:
            logger.info(f"✓ Found {len(dois)} DOIs in source channel: {dois}")
            
            # Check each DOI against archive
            for doi in dois:
                if doi in archive_cache:
                    archive_info = archive_cache[doi]
                    try:
                        # Forward the PDF from archive to source channel
                        forwarded = await context.bot.forward_message(
                            chat_id=chat_id,
                            from_chat_id=archive_info['chat_id'],
                            message_id=archive_info['message_id']
                        )
                        logger.info(f"✓✓✓ Forwarded PDF for DOI: {doi}")
                    except Exception as e:
                        logger.error(f"✗ Error forwarding message for DOI {doi}: {e}")
                else:
                    logger.info(f"✗ DOI not found in archive: {doi}")
        else:
            logger.debug(f"No DOIs found in message: {text[:100]}")
        return
    
    # Message from unknown chat
    logger.warning(f"Message from unknown chat_id: {chat_id} (not in SOURCE or TARGET lists)")

def main():
    """Start the bot"""
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is required")
    
    if not SOURCE_GROUP_IDS or not TARGET_GROUP_IDS:
        raise ValueError("SOURCE_GROUP_IDS and TARGET_GROUP_IDS must be configured")
    
    logger.info(f"Starting bot...")
    logger.info(f"SOURCE channels (monitoring for DOIs): {SOURCE_GROUP_IDS}")
    logger.info(f"TARGET channels (archive with PDFs): {TARGET_GROUP_IDS}")
    
    # Create application
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Single handler for all messages and channel posts
    application.add_handler(
        MessageHandler(
            filters.ALL,
            handle_message
        )
    )
    
    # Start the bot
    logger.info("✓ Bot started successfully - waiting for messages...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
