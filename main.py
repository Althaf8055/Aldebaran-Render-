import os
import re
import logging
import asyncio
import pandas as pd
from datetime import datetime
from fastapi import FastAPI, Request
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
RENDER_URL = os.environ["RENDER_URL"]

SOURCE_GROUP_IDS = [
    int(x.strip()) for x in os.environ["SOURCE_GROUP_IDS"].replace(",", " ").split() if x.strip()
]
TARGET_GROUP_A = [
    int(x.strip()) for x in os.environ["TARGET_GROUP_A"].replace(",", " ").split() if x.strip()
]
SOURCE_GROUP_ID = int(os.environ["DOI_REQUEST_SOURCE_GROUP"])
ARCHIVE_GROUP_ID = int(os.environ["ARCHIVE_GROUP_ID"])
EXCEL_FILE = os.environ["EXCEL_FILE"]

logging.basicConfig(level=logging.INFO, format="%(asctime)s — %(levelname)s — %(message)s")
log = logging.getLogger(__name__)

DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)

# Track forwarded messages for deletion detection
FORWARDED_MESSAGES = {}  # {original_msg_id: [list of forwarded message details]}
MESSAGE_CACHE = {}  # {(chat_id, msg_id): message_data}

# =============================================
# LOAD DOI INDEX
# =============================================
def load_doi_index():
    try:
        df = pd.read_excel(EXCEL_FILE, usecols=["DOI", "Message_IDs"])
        df = df.dropna(subset=["DOI", "Message_IDs"])
        df["DOI"] = df["DOI"].astype(str).str.strip().str.lower()
        df["Message_IDs"] = pd.to_numeric(df["Message_IDs"], errors="coerce")
        df = df.dropna(subset=["Message_IDs"])
        index = dict(zip(df["DOI"], df["Message_IDs"].astype(int)))
        log.info(f"📊 Loaded {len(index)} DOIs from Excel")
        return index
    except Exception as e:
        log.warning(f"⚠️ Could not load Excel: {e}")
        return {}

DOI_INDEX = load_doi_index()

# =============================================
# HELPER FUNCTIONS
# =============================================
async def set_reaction(context, chat_id, message_id, emoji=None):
    reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
    try:
        await context.bot._post(
            "setMessageReaction",
            data={"chat_id": chat_id, "message_id": message_id, "reaction": reaction}
        )
        return True
    except Exception as e:
        log.warning(f"⚠️ Could not set reaction: {e}")
        return False

async def is_admin(context, chat_id, user_id):
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ["creator", "administrator"]
    except Exception as e:
        log.warning(f"⚠️ Admin check failed: {e}")
        return False

async def message_exists(context, chat_id, message_id):
    """Check if a message still exists by trying to get it"""
    try:
        await context.bot.forward_message(
            chat_id=chat_id,
            from_chat_id=chat_id,
            message_id=message_id
        )
        return True
    except BadRequest as e:
        if "message to forward not found" in str(e).lower() or "message not found" in str(e).lower():
            return False
        return True
    except Exception:
        return True

def cache_message(chat_id, message_id, data):
    """Cache message data for tracking"""
    MESSAGE_CACHE[(chat_id, message_id)] = {
        **data,
        "timestamp": datetime.now()
    }

def get_cached_message(chat_id, message_id):
    """Retrieve cached message data"""
    return MESSAGE_CACHE.get((chat_id, message_id))

def track_forwarded_message(original_msg_id, target_chat_id, target_msg_id):
    """Track forwarded messages for deletion cascade"""
    if original_msg_id not in FORWARDED_MESSAGES:
        FORWARDED_MESSAGES[original_msg_id] = []
    FORWARDED_MESSAGES[original_msg_id].append({
        "chat_id": target_chat_id,
        "message_id": target_msg_id,
        "timestamp": datetime.now()
    })

# =============================================
# MESSAGE HANDLERS
# =============================================
async def pdf_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if (not message or not message.document or message.document.mime_type != "application/pdf" or
        not message.reply_to_message or message.chat_id not in SOURCE_GROUP_IDS):
        return

    parent_text = (message.reply_to_message.text or "").strip()
    dois = DOI_REGEX.findall(parent_text)
    
    # Only process if there's exactly ONE unique DOI (duplicates are fine)
    unique_dois = list(dict.fromkeys([d.lower() for d in dois]))
    if len(unique_dois) != 1:
        log.info(f"⚠️ Skipping PDF - found {len(unique_dois)} unique DOIs (need exactly 1)")
        return
    
    doi = unique_dois[0]
    log.info(f"📌 DOI detected: {doi} — forwarding PDF...")
    
    # Cache the original message
    cache_message(message.chat_id, message.message_id, {
        "doi": doi,
        "type": "pdf_reply",
        "parent_message_id": message.reply_to_message.message_id
    })
    
    forwarded_count = 0
    for chat_id in TARGET_GROUP_A:
        try:
            sent_msg = await context.bot.send_document(
                chat_id=chat_id,
                document=message.document.file_id,
                caption=doi,
                parse_mode=ParseMode.MARKDOWN
            )
            track_forwarded_message(message.message_id, chat_id, sent_msg.message_id)
            forwarded_count += 1
        except Exception as e:
            log.error(f"❌ Error sending to {chat_id}: {e}")
    
    log.info(f"✅ Forwarded PDF to {forwarded_count}/{len(TARGET_GROUP_A)} targets")

async def handle_reaction_command(update: Update, context: ContextTypes.DEFAULT_TYPE, remove=False):
    message = update.message
    if not message or not message.reply_to_message:
        return
    
    chat_id = message.chat.id
    if not await is_admin(context, chat_id, message.from_user.id):
        await context.bot.delete_message(chat_id=chat_id, message_id=message.message_id)
        return
    
    emoji = None if remove else "👍"
    try:
        await asyncio.gather(
            set_reaction(context, chat_id, message.reply_to_message.message_id, emoji),
            context.bot.delete_message(chat_id=chat_id, message_id=message.message_id),
            return_exceptions=True
        )
        log.info(f"{'❌ Removed' if remove else '👍 Added'} reaction in chat {chat_id}")
    except Exception as e:
        log.error(f"❌ Error handling reaction command: {e}")

async def handle_react_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await handle_reaction_command(update, context, remove=False)

async def handle_remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await handle_reaction_command(update, context, remove=True)

async def handle_doi_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or message.chat_id != SOURCE_GROUP_ID:
        return
    
    text = message.text or ""
    if text.strip().lower() in ["/react", "/remove"]:
        return
    
    dois = DOI_REGEX.findall(text)
    unique_dois = list(dict.fromkeys([d.lower() for d in dois]))
    
    # Only process if there's exactly ONE unique DOI (duplicates are OK)
    if len(unique_dois) != 1:
        if len(unique_dois) > 1:
            log.info(f"⚠️ Skipping request - found {len(unique_dois)} unique DOIs (need exactly 1)")
        return
    
    # Find if any of the unique DOIs is in the index
    doi, archive_message_id = next(
        ((d, DOI_INDEX[d]) for d in unique_dois if d in DOI_INDEX), 
        (None, None)
    )
    
    if doi is None:
        log.info(f"❓ No matching DOI found in index for: {unique_dois[0]}")
        return
    
    original_message_id = message.message_id
    
    # Cache the request
    cache_message(SOURCE_GROUP_ID, original_message_id, {
        "doi": doi,
        "type": "doi_request",
        "archive_message_id": archive_message_id
    })
    
    # Step 1: Set reaction immediately
    reaction_success = await set_reaction(context, SOURCE_GROUP_ID, original_message_id, "👍")
    
    if not reaction_success:
        log.warning(f"⚠️ Could not set reaction for message {original_message_id} - message may be deleted")
        return
    
    log.info(f"✅ Set reaction for DOI request: {doi}, waiting 10 seconds...")
    
    # Step 2: Wait 10 seconds
    await asyncio.sleep(10)
    
    # Step 3: Check if message still exists by trying to get/react to it
    try:
        # Try to set the same reaction again - if message is deleted, this will fail
        await context.bot._post(
            "setMessageReaction",
            data={"chat_id": SOURCE_GROUP_ID, "message_id": original_message_id, "reaction": [{"type": "emoji", "emoji": "👍"}]}
        )
        log.info(f"✅ Message {original_message_id} still exists after 10 seconds, sending PDF...")
    except BadRequest as e:
        error_msg = str(e).lower()
        if "message not found" in error_msg or "message to react not found" in error_msg or "message_id_invalid" in error_msg:
            log.info(f"⚠️ Message {original_message_id} was deleted during wait period - not sending PDF")
            return
        log.warning(f"⚠️ Unexpected error checking message: {e}")
        # If we can't verify the message exists, don't send PDF to be safe
        return
    except Exception as e:
        log.warning(f"⚠️ Error checking if message exists: {e}")
        return
    
    # Step 4: Send the PDF (only if message still exists)
    try:
        sent_msg = await context.bot.copy_message(
            chat_id=SOURCE_GROUP_ID,
            from_chat_id=ARCHIVE_GROUP_ID,
            message_id=archive_message_id,
            reply_to_message_id=original_message_id,
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
        )
        track_forwarded_message(original_message_id, SOURCE_GROUP_ID, sent_msg.message_id)
        log.info(f"✅ Sent PDF for DOI: {doi}")
    except BadRequest as e:
        if "reply message not found" in str(e).lower():
            log.info(f"⚠️ Original message was deleted before PDF could be sent")
        else:
            log.error(f"❌ Error sending PDF for {doi}: {e}")
    except Exception as e:
        log.error(f"❌ Error sending PDF for {doi}: {e}")

# =============================================
# DELETION & EDIT DETECTION
# =============================================
async def handle_message_deleted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle deleted messages and cascade deletion to forwarded copies"""
    if not update.message or not update.message.delete_chat_member:
        return
    
    deleted_msg_id = update.message.delete_chat_member.message_id
    chat_id = update.effective_chat.id
    
    log.info(f"🗑️ Message deleted: {deleted_msg_id} in chat {chat_id}")
    
    # Check if this message has forwarded copies
    if deleted_msg_id in FORWARDED_MESSAGES:
        forwarded_copies = FORWARDED_MESSAGES[deleted_msg_id]
        log.info(f"🗑️ Cascading deletion to {len(forwarded_copies)} forwarded copies")
        
        for copy in forwarded_copies:
            try:
                await context.bot.delete_message(
                    chat_id=copy["chat_id"],
                    message_id=copy["message_id"]
                )
                log.info(f"✅ Deleted forwarded message {copy['message_id']} in chat {copy['chat_id']}")
            except Exception as e:
                log.warning(f"⚠️ Could not delete forwarded message: {e}")
        
        # Clean up tracking
        del FORWARDED_MESSAGES[deleted_msg_id]
    
    # Clean up message cache
    cache_key = (chat_id, deleted_msg_id)
    if cache_key in MESSAGE_CACHE:
        del MESSAGE_CACHE[cache_key]

async def handle_message_edited(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle edited messages"""
    if not update.edited_message:
        return
    
    message = update.edited_message
    log.info(f"✏️ Message edited: {message.message_id} in chat {message.chat_id}")
    
    # Check if this is a DOI request message being edited
    cached = get_cached_message(message.chat_id, message.message_id)
    if cached and cached.get("type") == "doi_request":
        log.info(f"📝 DOI request message edited - Note: will not reprocess (to avoid spam)")

# =============================================
# RELOAD COMMAND (for admins)
# =============================================
async def handle_reload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reload the DOI index from Excel file"""
    message = update.message
    if not message:
        return
    
    chat_id = message.chat.id
    user_id = message.from_user.id
    
    # Check if user is admin
    if not await is_admin(context, chat_id, user_id):
        await message.reply_text("⛔ Only admins can reload the DOI index.")
        return
    
    try:
        global DOI_INDEX
        DOI_INDEX = load_doi_index()
        await message.reply_text(f"✅ DOI index reloaded successfully!\n📊 Loaded {len(DOI_INDEX)} DOIs")
        log.info(f"🔄 DOI index reloaded by user {user_id}")
    except Exception as e:
        await message.reply_text(f"❌ Error reloading index: {str(e)}")
        log.error(f"❌ Error reloading DOI index: {e}")

# =============================================
# STATS COMMAND
# =============================================
async def handle_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show bot statistics"""
    message = update.message
    if not message:
        return
    
    stats_text = f"""📊 **Bot Statistics**

📚 DOIs in index: {len(DOI_INDEX)}
📨 Cached messages: {len(MESSAGE_CACHE)}
🔗 Tracked forwards: {len(FORWARDED_MESSAGES)}
⏰ Uptime: Running

✅ Status: Active"""
    
    await message.reply_text(stats_text, parse_mode=ParseMode.MARKDOWN)

# =============================================
# FASTAPI WEBHOOK SETUP
# =============================================
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"
app = FastAPI()
ptb_app: ApplicationBuilder | None = None

@app.on_event("startup")
async def startup():
    global ptb_app
    ptb_app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Command handlers
    ptb_app.add_handler(CommandHandler("react", handle_react_command))
    ptb_app.add_handler(CommandHandler("remove", handle_remove_command))
    ptb_app.add_handler(CommandHandler("reload", handle_reload_command))
    ptb_app.add_handler(CommandHandler("stats", handle_stats_command))
    
    # Message handlers
    ptb_app.add_handler(MessageHandler(filters.Document.PDF, pdf_reply_handler))
    ptb_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_doi_request))
    
    # Edit handler
    ptb_app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, handle_message_edited))
    
    await ptb_app.initialize()
    await ptb_app.bot.set_webhook(RENDER_URL + WEBHOOK_PATH)
    await ptb_app.start()
    log.info("🚀 Enhanced webhook bot started on Render")
    log.info(f"📊 Loaded {len(DOI_INDEX)} DOIs from index")

@app.on_event("shutdown")
async def shutdown():
    if ptb_app:
        await ptb_app.stop()
        await ptb_app.shutdown()
    log.info("🛑 Bot shutdown complete")

@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    try:
        update = Update.de_json(await request.json(), ptb_app.bot)
        await ptb_app.process_update(update)
        return {"ok": True}
    except Exception as e:
        log.error(f"❌ Error processing webhook: {e}")
        return {"ok": False, "error": str(e)}

@app.get("/")
async def root():
    return {
        "status": "alive",
        "bot": "DOI Manager Bot",
        "dois_loaded": len(DOI_INDEX),
        "cached_messages": len(MESSAGE_CACHE),
        "tracked_forwards": len(FORWARDED_MESSAGES)
    }

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "doi_index_size": len(DOI_INDEX),
        "cache_size": len(MESSAGE_CACHE)
    }
