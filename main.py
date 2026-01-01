import os
import re
import logging
import asyncio
import time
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
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession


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

# Telethon configuration for Nexus bot fallback
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
TELETHON_SESSION = os.environ.get("TELETHON_SESSION", "")
CONNECTOR_GROUP = int(os.environ.get("CONNECTOR_GROUP", "0"))
NEXUS_BOT = os.environ.get("NEXUS_BOT", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s — %(levelname)s — %(message)s")
log = logging.getLogger(__name__)

DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)

# Track forwarded messages for deletion detection
FORWARDED_MESSAGES = {}  # {original_msg_id: [list of forwarded message details]}
MESSAGE_CACHE = {}  # {(chat_id, msg_id): message_data}

# Nexus bot state
nexus_queue = asyncio.Queue()
nexus_doi_state = {}  # doi -> {'src_chat': chat_id, 'src_msg_id': msg_id, 'timestamp': time, 'request_type': 'nexus_fallback'}
nexus_bot_entity = None
tg = None  # Telethon client

# Global reference to bot application (needed for connector handler)
bot_application = None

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
async def set_reaction(bot, chat_id, message_id, emoji=None):
    """Set reaction on a message. Pass bot instance directly."""
    reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
    try:
        await bot._post(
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

def extract_dois(text: str):
    """Extract all DOIs from text"""
    if not text:
        return []
    return DOI_REGEX.findall(text)

def valid_doi_message(text: str):
    """
    Check if message contains a valid single DOI or multiple identical DOIs.
    Returns the DOI if valid, None otherwise.
    """
    dois = extract_dois(text)
    if not dois:
        return None
    
    # Get unique DOIs (case-insensitive)
    unique_dois = list(set([d.lower() for d in dois]))
    
    # If multiple unique DOIs, return None
    if len(unique_dois) > 1:
        log.info(f"Multiple unique DOIs found, ignoring: {unique_dois}")
        return None
    
    # Return the single DOI
    return unique_dois[0]

# =============================================
# NEXUS BOT INTEGRATION
# =============================================
async def get_nexus_bot_entity():
    """Get and cache the Nexus bot entity"""
    global nexus_bot_entity
    
    if nexus_bot_entity is not None:
        return nexus_bot_entity
    
    if not tg:
        log.error("Telethon client not initialized")
        return None
    
    try:
        # Ensure username starts with @ if it doesn't
        username = NEXUS_BOT if NEXUS_BOT.startswith('@') else f'@{NEXUS_BOT}'
        
        # Get the entity
        nexus_bot_entity = await tg.get_entity(username)
        log.info(f"✅ Successfully resolved Nexus bot entity: {username} (ID: {nexus_bot_entity.id})")
        return nexus_bot_entity
    
    except Exception as e:
        log.error(f"❌ Error resolving Nexus bot entity '{NEXUS_BOT}': {e}")
        log.info("Attempting to search for bot in dialogs...")
        
        # Try to find the bot in dialogs
        try:
            async for dialog in tg.iter_dialogs():
                if dialog.is_user and dialog.entity.bot:
                    if dialog.entity.username and dialog.entity.username.lower() == NEXUS_BOT.lower().replace('@', ''):
                        nexus_bot_entity = dialog.entity
                        log.info(f"✅ Found Nexus bot in dialogs: @{dialog.entity.username} (ID: {nexus_bot_entity.id})")
                        return nexus_bot_entity
        except Exception as dialog_error:
            log.error(f"❌ Error searching dialogs: {dialog_error}")
        
        return None

async def click_button_by_keyword(message, keyword):
    """
    Click a button that contains the keyword in its text.
    Returns True if button was found and clicked, False otherwise.
    """
    if not message.buttons:
        return False
    
    for row in message.buttons:
        for button in row:
            if keyword.upper() in button.text.upper():
                try:
                    await button.click()
                    log.info(f"Clicked button: {button.text}")
                    return True
                except Exception as e:
                    log.error(f"Error clicking button '{button.text}': {e}")
                    return False
    
    return False

async def nexus_worker(bot_app):
    """Process DOI requests sequentially by querying Nexus bot"""
    log.info("Nexus worker started")
    
    # Try to initialize/start conversation with Nexus bot once
    nexus_initialized = False
    
    while True:
        try:
            # Get next DOI request from queue
            request = await nexus_queue.get()
            doi = request['doi']
            src_chat = request['src_chat']
            src_msg_id = request['src_msg_id']
            
            log.info(f"🔍 Processing DOI via Nexus: {doi}")
            
            # Store in state
            nexus_doi_state[doi] = {
                'src_chat': src_chat,
                'src_msg_id': src_msg_id,
                'timestamp': time.time(),
                'request_type': 'nexus_fallback'
            }
            
            try:
                # Try to set initial reaction
                await set_reaction(bot_app.bot, src_chat, src_msg_id, "🔍")
                
                # Wait 10 seconds before processing
                await asyncio.sleep(10)
                
                # Get Nexus bot entity
                nexus_entity = await get_nexus_bot_entity()
                if not nexus_entity:
                    log.error("Nexus bot entity not available")
                    await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                    nexus_doi_state.pop(doi, None)
                    continue
                
                # Initialize bot if not done yet
                if not nexus_initialized:
                    try:
                        await tg.send_message(nexus_entity, '/start')
                        await asyncio.sleep(2)
                        nexus_initialized = True
                    except Exception as e:
                        log.warning(f"⚠️ Could not send /start to Nexus bot: {e}")
                
                # Send DOI
                sent_msg = await tg.send_message(nexus_entity, doi)
                log.info(f"✅ DOI sent to Nexus bot: {doi}")
                
                start_time = time.time()
                pdf_found = False
                timeout = 10 
                
                # Wait for response
                while time.time() - start_time < timeout:
                    messages = []
                    async for msg in tg.iter_messages(nexus_entity, limit=10, min_id=sent_msg.id):
                        messages.append(msg)
                    
                    for msg in reversed(messages):
                        text = msg.text or ""
                        
                        if "Oops! Something goes wrong" in text:
                            log.info(f"❌ Nexus bot error for DOI {doi}")
                            await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                            pdf_found = True
                            break
                        
                        if msg.buttons:
                            has_pdf_button = False
                            for row in msg.buttons:
                                for btn in row:
                                    if "PDF" in btn.text.upper():
                                        has_pdf_button = True
                                        break
                            
                            if has_pdf_button:
                                log.info(f"📄 PDF button found for DOI {doi}, clicking...")
                                
                                if await click_button_by_keyword(msg, "PDF"):
                                    pdf_wait_start = time.time()
                                    pdf_timeout = 15
                                    
                                    while time.time() - pdf_wait_start < pdf_timeout:
                                        async for pdf_msg in tg.iter_messages(nexus_entity, limit=10):
                                            if pdf_msg.document and pdf_msg.id > msg.id:
                                                log.info(f"✅ PDF received for DOI {doi}, forwarding to connector group")
                                                
                                                await tg.send_file(
                                                    CONNECTOR_GROUP,
                                                    pdf_msg.document,
                                                    caption=f"DOI: {doi}"
                                                )
                                                pdf_found = True
                                                break
                                        
                                        if pdf_found:
                                            break
                                        await asyncio.sleep(0.5)
                                    
                                    if not pdf_found:
                                        log.warning(f"⏱️ Timeout waiting for PDF after button click for DOI {doi}")
                                        await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                                else:
                                    log.error(f"❌ Failed to click PDF button for DOI {doi}")
                                    await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                                break
                    
                    if pdf_found:
                        break
                    await asyncio.sleep(1)
                
                if not pdf_found:
                    log.info(f"⏱️ Timeout waiting for PDF from Nexus for DOI {doi}")
                    await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                    nexus_doi_state.pop(doi, None)
            
            except FloodWaitError as e:
                log.warning(f"⚠️ Flood wait error: {e.seconds} seconds")
                await asyncio.sleep(e.seconds)
                await nexus_queue.put(request)
            
            except Exception as e:
                log.error(f"❌ Error processing DOI {doi} via Nexus: {e}", exc_info=True)
                await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                nexus_doi_state.pop(doi, None)
            
            finally:
                await asyncio.sleep(2)
                nexus_queue.task_done()
        
        except Exception as e:
            log.error(f"❌ Unexpected error in nexus worker: {e}", exc_info=True)
            await asyncio.sleep(5)

async def cleanup_old_nexus_state():
    """Periodically clean up old DOI states (older than 5 minutes)"""
    while True:
        try:
            await asyncio.sleep(60) 
            current_time = time.time()
            to_remove = []
            
            for doi, state in nexus_doi_state.items():
                if current_time - state['timestamp'] > 300:  
                    to_remove.append(doi)
            
            for doi in to_remove:
                nexus_doi_state.pop(doi, None)
                log.info(f"🧹 Cleaned up old Nexus state for DOI: {doi}")
        
        except Exception as e:
            log.error(f"❌ Error in Nexus cleanup task: {e}")

# =============================================
# MESSAGE HANDLERS
# =============================================
async def pdf_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if (not message or not message.document or message.document.mime_type != "application/pdf" or
        not message.reply_to_message or message.chat_id not in SOURCE_GROUP_IDS):
        return

    parent_text = (message.reply_to_message.text or "").strip()
    doi = valid_doi_message(parent_text)
    
    if not doi:
        return
    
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
            set_reaction(context.bot, chat_id, message.reply_to_message.message_id, emoji),
            context.bot.delete_message(chat_id=chat_id, message_id=message.message_id),
            return_exceptions=True
        )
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
    
    doi = valid_doi_message(text)
    
    if not doi:
        return
    
    original_message_id = message.message_id
    
    # Check if DOI exists in archive
    archive_message_id = DOI_INDEX.get(doi.lower())
    
    if archive_message_id:
        # DOI found in archive - use original flow
        log.info(f"✅ DOI found in archive: {doi}")
        
        cache_message(SOURCE_GROUP_ID, original_message_id, {
            "doi": doi,
            "type": "doi_request",
            "archive_message_id": archive_message_id
        })
        
        reaction_success = await set_reaction(context.bot, SOURCE_GROUP_ID, original_message_id, "👍")
        
        if not reaction_success:
            return
        
        await asyncio.sleep(10)
        
        # Send from archive
        try:
            sent_msg = await context.bot.copy_message(
                chat_id=SOURCE_GROUP_ID,
                from_chat_id=ARCHIVE_GROUP_ID,
                message_id=archive_message_id,
                reply_to_message_id=original_message_id,
                caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
            )
            track_forwarded_message(original_message_id, SOURCE_GROUP_ID, sent_msg.message_id)
            log.info(f"✅ Sent PDF from archive for DOI: {doi}")
        except BadRequest as e:
            if "reply message not found" in str(e).lower():
                log.info(f"⚠️ Original message was deleted before PDF could be sent")
            else:
                log.error(f"❌ Error sending PDF for {doi}: {e}")
        except Exception as e:
            log.error(f"❌ Error sending PDF for {doi}: {e}")
    
    else:
        # DOI NOT found in archive - use Nexus fallback
        log.info(f"🔍 DOI NOT found in archive: {doi} - attempting Nexus fallback")
        
        if not tg or not NEXUS_BOT:
            log.warning(f"⚠️ Nexus fallback not configured, cannot fetch DOI: {doi}")
            return
        
        cache_message(SOURCE_GROUP_ID, original_message_id, {
            "doi": doi,
            "type": "doi_request_nexus",
            "archive_message_id": None
        })
        
        await nexus_queue.put({
            'doi': doi,
            'src_chat': SOURCE_GROUP_ID,
            'src_msg_id': original_message_id,
            'timestamp': time.time()
        })
        
        log.info(f"📥 Queued DOI for Nexus processing: {doi}")

async def connector_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle PDF documents in connector group and forward to source groups"""
    msg = update.message
    if not msg or not msg.document or msg.chat.id != CONNECTOR_GROUP:
        return
    
    log.info(f"📄 Document received in connector group - Caption: {msg.caption}")
    
    # Check caption for DOI
    caption = msg.caption or ""
    doi = valid_doi_message(caption)
    
    if not doi:
        log.info(f"⚠️ No valid DOI found in caption")
        return
    
    if doi not in nexus_doi_state:
        log.info(f"⚠️ No matching DOI state found for: {doi}")
        return
    
    state = nexus_doi_state[doi]
    src_chat = state['src_chat']
    src_msg_id = state['src_msg_id']
    
    log.info(f"✅ Found state for DOI {doi} - src_chat: {src_chat}, src_msg_id: {src_msg_id}")
    
    try:
        # We assume the message exists and attempt to reply. 
        # Using context.bot is safer than tg.get_messages because the Bot API bot is definitely in the group.
        
        # Send PDF to source group as reply
        sent_msg = await context.bot.send_document(
            chat_id=src_chat,
            document=msg.document.file_id,
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین.",
            reply_to_message_id=src_msg_id
        )
        
        log.info(f"✅ PDF successfully sent to source group {src_chat}")
        
        # Update reaction
        await set_reaction(context.bot, src_chat, src_msg_id, "👍")
        
        track_forwarded_message(src_msg_id, src_chat, sent_msg.message_id)
        nexus_doi_state.pop(doi, None)
    
    except BadRequest as e:
        error_msg = str(e).lower()
        if "reply message not found" in error_msg or "message to reply not found" in error_msg:
            log.info(f"⚠️ Original message {src_msg_id} was deleted before PDF could be sent")
            # Try sending without reply
            try:
                sent_msg = await context.bot.send_document(
                    chat_id=src_chat,
                    document=msg.document.file_id,
                    caption=f"DOI: {doi}\n\nاگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
                )
                log.info(f"✅ PDF sent without reply")
                nexus_doi_state.pop(doi, None)
            except Exception as retry_error:
                log.error(f"❌ Failed to send even without reply: {retry_error}")
        else:
            log.error(f"❌ BadRequest error forwarding PDF: {e}")
            nexus_doi_state.pop(doi, None)
    
    except Exception as e:
        log.error(f"❌ Unexpected error forwarding PDF: {e}")
        try:
            await set_reaction(context.bot, src_chat, src_msg_id, "❌")
        except:
            pass
        nexus_doi_state.pop(doi, None)

# =============================================
# DELETION & EDIT DETECTION
# =============================================
async def handle_message_deleted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.delete_chat_member:
        return
    
    deleted_msg_id = update.message.delete_chat_member.message_id
    if deleted_msg_id in FORWARDED_MESSAGES:
        forwarded_copies = FORWARDED_MESSAGES[deleted_msg_id]
        for copy in forwarded_copies:
            try:
                await context.bot.delete_message(
                    chat_id=copy["chat_id"],
                    message_id=copy["message_id"]
                )
            except Exception:
                pass
        del FORWARDED_MESSAGES[deleted_msg_id]
    
    cache_key = (update.effective_chat.id, deleted_msg_id)
    if cache_key in MESSAGE_CACHE:
        del MESSAGE_CACHE[cache_key]

async def handle_message_edited(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pass 

# =============================================
# RELOAD COMMAND
# =============================================
async def handle_reload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return
    
    if not await is_admin(context, message.chat.id, message.from_user.id):
        await message.reply_text("⛔ Only admins can reload the DOI index.")
        return
    
    try:
        global DOI_INDEX
        DOI_INDEX = load_doi_index()
        await message.reply_text(f"✅ DOI index reloaded successfully!\n📊 Loaded {len(DOI_INDEX)} DOIs")
    except Exception as e:
        await message.reply_text(f"❌ Error reloading index: {str(e)}")

# =============================================
# STATS COMMAND
# =============================================
async def handle_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return
    
    nexus_status = "✅ Enabled" if tg and NEXUS_BOT else "❌ Disabled"
    
    stats_text = f"""📊 **Bot Statistics**

📚 DOIs in index: {len(DOI_INDEX)}
📨 Cached messages: {len(MESSAGE_CACHE)}
🔗 Tracked forwards: {len(FORWARDED_MESSAGES)}
🔍 Nexus fallback: {nexus_status}
📥 Nexus queue size: {nexus_queue.qsize()}
🗂️ Nexus active requests: {len(nexus_doi_state)}

✅ Status: Active"""
    
    await message.reply_text(stats_text, parse_mode=ParseMode.MARKDOWN)

# =============================================
# FASTAPI WEBHOOK SETUP
# =============================================
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"
app = FastAPI()
ptb_app: ApplicationBuilder | None = None

@app.post(WEBHOOK_PATH)
async def webhook(request: Request):
    try:
        data = await request.json()
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.process_update(update)
        return {"ok": True}
    except Exception as e:
        log.error(f"❌ Webhook error: {e}")
        return {"ok": False}

@app.get("/")
async def health_check():
    return {"status": "ok", "bot": "running"}

@app.on_event("startup")
async def startup():
    global ptb_app, tg, bot_application

    # 1. Initialize Telegram Bot (PTB)
    ptb_app = ApplicationBuilder().token(BOT_TOKEN).build()
    bot_application = ptb_app

    # 2. Initialize Telethon (Nexus fallback)
    # We do this ONCE. If it fails, tg is None, but other handlers still work.
    if API_ID and API_HASH and TELETHON_SESSION and NEXUS_BOT and CONNECTOR_GROUP:
        try:
            tg = TelegramClient(StringSession(TELETHON_SESSION), API_ID, API_HASH)
            await tg.start()
            log.info("✅ Telethon client started")

            # Resolve Nexus bot entity
            nexus_entity = await get_nexus_bot_entity()
            if not nexus_entity:
                log.error("❌ Failed to resolve Nexus bot entity. Nexus fallback disabled.")
                tg = None # Disable TG if entity not found
            else:
                log.info(f"✅ Nexus bot entity resolved: ID={nexus_entity.id}")
                # Start worker tasks
                asyncio.create_task(nexus_worker(ptb_app))
                asyncio.create_task(cleanup_old_nexus_state())
                log.info("✅ Nexus worker and cleanup tasks started")

        except Exception as e:
            log.error(f"❌ Telethon initialization failed: {e}", exc_info=True)
            tg = None
    else:
        log.info("⚠️ Nexus fallback not configured or missing vars")
        tg = None

    # 3. Add Handlers (Register handlers regardless of Telethon success for robust startup)
    
    # Commands
    ptb_app.add_handler(CommandHandler("react", handle_react_command))
    ptb_app.add_handler(CommandHandler("remove", handle_remove_command))
    ptb_app.add_handler(CommandHandler("reload", handle_reload_command))
    ptb_app.add_handler(CommandHandler("stats", handle_stats_command))

    # Connector Handler (IMPORTANT: Add even if tg failed, so we can see if files appear)
    if CONNECTOR_GROUP:
        ptb_app.add_handler(
            MessageHandler(
                filters.Document.ALL & filters.Chat(CONNECTOR_GROUP),
                connector_handler
            )
        )
        log.info(f"✅ Connector handler registered for group {CONNECTOR_GROUP}")

    # PDF Reply Handler
    ptb_app.add_handler(MessageHandler(filters.Document.PDF & filters.REPLY, pdf_reply_handler))

    # DOI Request Handler
    ptb_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Chat(SOURCE_GROUP_ID), handle_doi_request))

    # Edit Handler
    ptb_app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, handle_message_edited))

    # 4. Start PTB
    await ptb_app.initialize()

    # Set webhook
    webhook_url = f"{RENDER_URL}{WEBHOOK_PATH}"
    log.info(f"Setting webhook to: {webhook_url}")
    await ptb_app.bot.set_webhook(webhook_url)

    await ptb_app.start()
    log.info("🚀 Enhanced webhook bot started on Render")

@app.on_event("shutdown")
async def shutdown():
    if ptb_app:
        await ptb_app.stop()
        await ptb_app.shutdown()
    if tg:
        await tg.disconnect()
    log.info(f"👋 Bot stopped")
