import os
import re
import logging
import asyncio
import pandas as pd
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    CommandHandler,
    ContextTypes,
    filters
)
from telegram.constants import ParseMode
from telegram.error import BadRequest

# =============================================
# CONFIGURATION
# =============================================
BOT_TOKEN = os.environ["BOT_TOKEN"]

SOURCE_GROUP_IDS = [
    int(x.strip()) for x in os.environ["SOURCE_GROUP_IDS"].replace(",", " ").split() if x.strip()
]
TARGET_GROUP_A = [
    int(x.strip()) for x in os.environ["TARGET_GROUP_A"].replace(",", " ").split() if x.strip()
]
SOURCE_GROUP_ID = int(os.environ["DOI_REQUEST_SOURCE_GROUP"])
ARCHIVE_GROUP_ID = int(os.environ["ARCHIVE_GROUP_ID"])
EXCEL_FILE = os.environ["EXCEL_FILE"]

# =============================================
# LOGGING & CONSTANTS
# =============================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s — %(levelname)s — %(message)s"
)
log = logging.getLogger(__name__)

DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)

# =============================================
# LOAD DOI INDEX
# =============================================
def load_doi_index():
    """Load DOI-to-MessageID mapping from Excel file."""
    try:
        df = pd.read_excel(EXCEL_FILE, usecols=["DOI", "Message_IDs"])
        df = df.dropna(subset=["DOI", "Message_IDs"])
        df["DOI"] = df["DOI"].astype(str).str.strip().str.lower()
        df["Message_IDs"] = pd.to_numeric(df["Message_IDs"], errors="coerce")
        df = df.dropna(subset=["Message_IDs"])
        
        index = dict(zip(df["DOI"], df["Message_IDs"].astype(int)))
        log.info(f"📊 Loaded {len(index)} DOIs from Excel")
        return index
    except FileNotFoundError:
        log.warning(f"⚠️ Excel file '{EXCEL_FILE}' not found. DOI request feature disabled.")
        return {}
    except Exception as e:
        log.error(f"❌ Error loading Excel: {e}")
        return {}

DOI_INDEX = load_doi_index()

# =============================================
# HELPER FUNCTIONS
# =============================================
async def set_reaction(context, chat_id, message_id, emoji=None):
    """Set or remove reaction on a message."""
    reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
    await context.bot._post(
        "setMessageReaction",
        data={"chat_id": chat_id, "message_id": message_id, "reaction": reaction}
    )

async def is_admin(context, chat_id, user_id):
    """Check if user is admin or creator."""
    try:
        chat_member = await context.bot.get_chat_member(chat_id, user_id)
        return chat_member.status in ["creator", "administrator"]
    except Exception as e:
        log.warning(f"⚠️ Could not check admin status: {e}")
        return False

# =============================================
# HANDLER 1: PDF FORWARDING WITH DOI
# =============================================
async def pdf_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Forward PDF replies with DOI captions to target groups."""
    message = update.effective_message
    
    if (not message or not message.document or 
        message.document.mime_type != "application/pdf" or
        not message.reply_to_message or 
        message.chat_id not in SOURCE_GROUP_IDS):
        return

    parent_text = (message.reply_to_message.text or "").strip()
    dois = DOI_REGEX.findall(parent_text)
    
    if len(dois) != 1:
        return

    doi = dois[0]
    log.info(f"📌 DOI detected: {doi} — forwarding PDF...")

    for chat_id in TARGET_GROUP_A:
        try:
            await context.bot.send_document(
                chat_id=chat_id,
                document=message.document.file_id,
                caption=doi,
                parse_mode=ParseMode.MARKDOWN
            )
            log.info(f"➡️ Sent to TARGET_GROUP_A: {chat_id}")
        except Exception as e:
            log.error(f"❌ Error sending to {chat_id}: {e}")

# =============================================
# HANDLER 2: REACTION COMMANDS
# =============================================
async def handle_reaction_command(update: Update, context: ContextTypes.DEFAULT_TYPE, remove=False):
    """Handle /react and /remove commands on replied messages."""
    message = update.message
    
    if not message or not message.reply_to_message:
        return
    
    chat_id = message.chat.id
    
    if not await is_admin(context, chat_id, message.from_user.id):
        log.info(f"⛔ User {message.from_user.id} is not an admin")
        await context.bot.delete_message(chat_id=chat_id, message_id=message.message_id)
        return
    
    emoji = None if remove else "👍"
    
    try:
        await asyncio.gather(
            set_reaction(context, chat_id, message.reply_to_message.message_id, emoji),
            context.bot.delete_message(chat_id=chat_id, message_id=message.message_id),
            return_exceptions=True
        )
        log.info(f"{'🚫 Removed reactions' if remove else '👍 Reacted to'} {message.reply_to_message.message_id}")
    except Exception as e:
        log.error(f"❌ Error: {e}")

async def handle_react_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await handle_reaction_command(update, context, remove=False)

async def handle_remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await handle_reaction_command(update, context, remove=True)

# =============================================
# HANDLER 3: DOI REQUEST-RESPONSE
# =============================================
async def handle_doi_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Respond to DOI requests by copying from archive after 10-second wait."""
    message = update.message
    
    if not message or message.chat_id != SOURCE_GROUP_ID:
        return
    
    text = message.text or ""
    
    if text.strip().lower() in ["/react", "/remove"]:
        log.info(f"⏭️ Skipping DOI handler for command: {text.strip()}")
        return

    dois = DOI_REGEX.findall(text)
    unique_dois = list(dict.fromkeys([d.lower() for d in dois]))

    if not unique_dois:
        return

    # Find first DOI that exists in index
    doi, archive_message_id = next(
        ((d, DOI_INDEX[d]) for d in unique_dois if d in DOI_INDEX),
        (None, None)
    )
    
    if doi is None:
        return

    original_message_id = message.message_id
    log.info(f"📥 DOI request: {doi} → Acknowledging and waiting 10 seconds...")

    # Acknowledge request
    try:
        await set_reaction(context, SOURCE_GROUP_ID, original_message_id, "👍")
        log.info(f"👍 Acknowledged DOI request: {doi}")
    except Exception as e:
        log.warning(f"⚠️ Could not react to message: {e}")

    await asyncio.sleep(10)

    # Check if message still exists
    try:
        await set_reaction(context, SOURCE_GROUP_ID, original_message_id, "👍")
        log.info(f"✅ Message still exists after 10s - will send PDF")
    except Exception as e:
        log.info(f"🚫 Cannot react to message (likely deleted) — not sending PDF for DOI: {doi}")
        return

    log.info(f"📤 Proceeding to send PDF for DOI: {doi}")

    try:
        await context.bot.copy_message(
            chat_id=SOURCE_GROUP_ID,
            from_chat_id=ARCHIVE_GROUP_ID,
            message_id=archive_message_id,
            reply_to_message_id=original_message_id,
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
        )
        log.info(f"✅ Responded to DOI request: {doi}")
    except BadRequest as e:
        error_msg = str(e).lower()
        if "replied message not found" in error_msg or "message not found" in error_msg:
            log.info(f"🚫 Original message deleted during send — DOI: {doi}")
        else:
            log.error(f"❌ BadRequest sending PDF for {doi}: {e}")
    except Exception as e:
        log.error(f"❌ Error sending PDF for {doi}: {e}")

# =============================================
# MAIN
# =============================================
def main():
    """Initialize and run the integrated bot."""
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("react", handle_react_command))
    app.add_handler(CommandHandler("remove", handle_remove_command))
    app.add_handler(MessageHandler(filters.Document.PDF, pdf_reply_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.Regex(r"^/"), handle_doi_request))

    log.info("🚀 Integrated DOI bot started and running...")
    log.info(f"   📤 PDF Forwarding: {len(SOURCE_GROUP_IDS)} source(s) → {len(TARGET_GROUP_A)} target(s)")
    log.info(f"   📥 DOI Requests: {len(DOI_INDEX)} DOIs loaded from Excel (10s delay)")
    log.info(f"   👍 Reaction Commands: /react and /remove available")
    
    app.run_polling()

if __name__ == "__main__":
    main()
