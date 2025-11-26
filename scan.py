#!/usr/bin/env python3
"""
Telegram DOI Scanner Bot (Railway + GitHub Safe)
------------------------------------------------
✔ Monitors SOURCE_GROUP_IDS for DOI messages
✔ Detects exactly ONE DOI per message
✔ Searches TARGET_GROUP_IDS (archive channels) for a matching PDF with that DOI in the caption
✔ Forwards the matched PDF back to the source group
✔ Stateless — no JSON storage needed
✔ Fully Bot API compatible
"""

import os
import re
import logging
from telegram import Update, InputFile
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    ContextTypes,
    CommandHandler,
    filters,
)
from telegram.constants import ParseMode

# --------------------------------------------------------
# Logging
# --------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# --------------------------------------------------------
# Environment Variables
# --------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
SOURCE_GROUP_IDS = [int(x.strip()) for x in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if x.strip()]
TARGET_GROUP_IDS = [int(x.strip()) for x in os.environ.get("TARGET_GROUP_IDS", "").split(",") if x.strip()]

DOI_REGEX = r"10\.\d{4,9}/[-._;()/:A-Z0-9]+"

# --------------------------------------------------------
# Extract DOI
# --------------------------------------------------------
def extract_doi(text: str):
    if not text:
        return None
    dois = re.findall(DOI_REGEX, text, flags=re.IGNORECASE)
    if len(dois) == 1:
        return dois[0]
    return None

# --------------------------------------------------------
# Handler for /start
# --------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("DOI Bot is running. Send messages containing DOI.")

# --------------------------------------------------------
# Main message handler
# --------------------------------------------------------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat_id = msg.chat_id

    # Ignore if not from source groups
    if chat_id not in SOURCE_GROUP_IDS:
        return

    doi = extract_doi(msg.text or "")
    if not doi:
        return

    logger.info(f"Detected DOI: {doi}")

    # Search archive channels for matching caption
    for target in TARGET_GROUP_IDS:
        try:
            async for m in context.bot.get_chat_history(chat_id=target, limit=4000):
                if not (m.caption and doi in m.caption):
                    continue

                if not (m.document and m.document.mime_type == "application/pdf"):
                    continue

                logger.info(f"Match found in archive channel {target} → forwarding…")

                # Forward PDF with caption
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=m.document.file_id,
                    caption=m.caption,
                    parse_mode=ParseMode.HTML,
                )
                return

        except Exception as e:
            logger.error(f"Error while scanning archive channel {target}: {e}")

    logger.info(f"No match found for DOI {doi}")

# --------------------------------------------------------
# Bot Setup
# --------------------------------------------------------
async def main():
    application = ApplicationBuilder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    await application.updater.idle()

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
