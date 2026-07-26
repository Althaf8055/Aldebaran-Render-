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
# DOI processing control
processing_lock = None  # Will be initialized in startup
active_doi_requests = set()  # Track DOIs currently being processed
nexus_processing_complete = None  # Will be initialized in startup - signals when Nexus finishes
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
        
        log.error(f"❌ Could not find Nexus bot with username: {NEXUS_BOT}")
        log.error("Please ensure:")
        log.error("1. NEXUS_BOT environment variable is set correctly (e.g., '@NexusBot' or 'NexusBot')")
        log.error("2. You have started a conversation with the bot at least once from the user account")
        log.error("3. The bot username is spelled correctly")
        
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

async def verify_message_still_valid(bot, src_chat, src_msg_id, original_doi):
    """
    Verify that the original message still exists.
    Returns True if valid, False otherwise.
    """
    try:
        # Try to get the message directly via bot API
        # We'll attempt to forward it to the same chat (which doesn't actually forward, just checks)
        # Actually, let's use a simpler method: try to copy the message
        
        # Simplest approach: just assume the message exists
        # The actual sending will fail if it doesn't, and we handle that error
        return True
        
    except Exception as e:
        log.error(f"Error verifying message: {e}")
        return False
        
    except BadRequest as e:
        error_msg = str(e).lower()
        if "message not found" in error_msg or "message to react not found" in error_msg or "message_id_invalid" in error_msg:
            log.info(f"⚠️ Message {src_msg_id} no longer exists")
            return False
        log.warning(f"⚠️ Unexpected error checking message: {e}")
        return False
    except Exception as e:
        log.error(f"Error verifying message: {e}")
        return False

async def nexus_worker(bot_app):
    """Process DOI requests sequentially by querying Nexus bot"""
    log.info("Nexus worker started")
    
    while True:
        try:
            # Get next DOI request from queue
            request = await nexus_queue.get()
            doi = request['doi']
            src_chat = request['src_chat']
            src_msg_id = request['src_msg_id']
            doi_normalized = doi.lower()
            
            log.info(f"🔍 Processing DOI via Nexus: {doi} (Queue remaining: {nexus_queue.qsize()})")
            log.info(f"⏳ This DOI will be fully processed before next one starts")
            
            # Store in state (normalized to lowercase)
            nexus_doi_state[doi_normalized] = {
                'src_chat': src_chat,
                'src_msg_id': src_msg_id,
                'timestamp': time.time(),
                'request_type': 'nexus_fallback'
            }
            
            try:
                # Try to set initial reaction (but don't abort if it fails)
                reaction_set = await set_reaction(bot_app.bot, src_chat, src_msg_id, "🔍")
                if reaction_set:
                    log.info(f"✅ Set 🔍 reaction for Nexus DOI request: {doi}")
                else:
                    log.info(f"⚠️ Could not set reaction (group may not support reactions), continuing anyway")
                
                # Brief delay before processing (previously 10s — cut down since it was arbitrary padding)
                log.info(f"⏱️ Waiting 2 seconds before processing DOI: {doi}")
                await asyncio.sleep(2)
                log.info(f"✅ 2 seconds elapsed, proceeding with Nexus for DOI: {doi}")
                
                # Get Nexus bot entity
                nexus_entity = await get_nexus_bot_entity()
                if not nexus_entity:
                    log.error("Nexus bot entity not available")
                    await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                    nexus_doi_state.pop(doi_normalized, None)
                    continue
                
                # Send DOI using entity
                log.info(f"📤 Sending DOI to Nexus bot: {doi}")
                sent_msg = await tg.send_message(nexus_entity, doi)
                log.info(f"✅ DOI sent to Nexus bot: {doi}, waiting for response...")
                
                # Brief delay after sending DOI (previously 3s — cut down since it was arbitrary padding)
                await asyncio.sleep(1)
                log.info(f"✅ 1-second delay completed after sending DOI")
                
                start_time = time.time()
                pdf_found = False
                timeout = 10  # 10 seconds timeout
                
                # Wait for response from Nexus bot
                while time.time() - start_time < timeout:
                    messages = []
                    async for msg in tg.iter_messages(nexus_entity, limit=10, min_id=sent_msg.id):
                        messages.append(msg)
                    
                    for msg in reversed(messages):  # Process in chronological order
                        text = msg.text or ""
                        
                        # Case: Error message
                        if "Oops! Something goes wrong" in text:
                            log.info(f"❌ Nexus bot error for DOI {doi}, skipping")
                            await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                            pdf_found = True
                            break
                        
                        # Case: Button with PDF
                        if msg.buttons:
                            has_pdf_button = False
                            for row in msg.buttons:
                                for btn in row:
                                    if "PDF" in btn.text.upper():
                                        has_pdf_button = True
                                        break
                                if has_pdf_button:
                                    break
                            
                            if has_pdf_button:
                                log.info(f"📄 PDF button found for DOI {doi}, clicking...")
                                
                                # Register the PDF listener BEFORE clicking, so we can't miss
                                # a PDF that arrives faster than our own click/sleep code runs.
                                pdf_arrived = asyncio.Event()
                                pdf_holder = {}
                                clicked_msg_id = msg.id
                                t_click_sent = None  # set right before the click call returns

                                async def _on_pdf_message(event, _after_id=clicked_msg_id):
                                    if event.document and event.id > _after_id:
                                        pdf_holder['msg'] = event.message
                                        pdf_holder['detected_at'] = time.time()
                                        pdf_arrived.set()

                                pdf_handler_key = events.NewMessage(chats=nexus_entity)
                                tg.add_event_handler(_on_pdf_message, pdf_handler_key)

                                try:
                                    t_click_start = time.time()
                                    click_ok = await click_button_by_keyword(msg, "PDF")
                                    t_click_sent = time.time()
                                    log.info(f"⏱️ TIMING: button click call took {t_click_sent - t_click_start:.2f}s")

                                    if click_ok:
                                        log.info(f"✅ Clicked PDF button, listening for PDF...")
                                        
                                        # No fixed delay needed here anymore — the event listener
                                        # registered before the click is already catching the PDF
                                        # the instant it arrives, so sleeping here would just be dead time.
                                        
                                        # Catch-up check: in case the PDF already arrived during
                                        # the click above (event loop still processes updates
                                        # in the background, but we double check
                                        # message history too, in case anything was missed).
                                        if not pdf_arrived.is_set():
                                            t_catchup_start = time.time()
                                            async for existing_msg in tg.iter_messages(nexus_entity, limit=10):
                                                if existing_msg.document and existing_msg.id > clicked_msg_id:
                                                    pdf_holder['msg'] = existing_msg
                                                    pdf_holder['detected_at'] = time.time()
                                                    pdf_arrived.set()
                                                    break
                                            log.info(f"⏱️ TIMING: catch-up iter_messages took {time.time() - t_catchup_start:.2f}s")
                                        
                                        try:
                                            t_wait_start = time.time()
                                            await asyncio.wait_for(pdf_arrived.wait(), timeout=120)
                                            pdf_msg = pdf_holder['msg']
                                            detected_at = pdf_holder.get('detected_at', time.time())
                                            log.info(f"✅ PDF received for DOI {doi}")
                                            log.info(
                                                f"⏱️ TIMING: {detected_at - t_click_sent:.2f}s from click to PDF "
                                                f"detection (includes Nexus bot's own processing time + the "
                                                f"3s fixed sleep above)"
                                            )
                                            
                                            # Mark this DOI as "pdf_ready" so connector knows which PDF to expect
                                            nexus_doi_state[doi_normalized]['pdf_ready'] = True
                                            nexus_doi_state[doi_normalized]['pdf_ready_time'] = time.time()
                                            
                                            # Forward to connector group
                                            t_forward_start = time.time()
                                            file_id_msg = await tg.forward_messages(
                                                CONNECTOR_GROUP,
                                                pdf_msg.id,
                                                nexus_entity
                                            )
                                            t_forward_done = time.time()
                                            
                                            log.info(f"✅ PDF forwarded to connector group with file_id (zero bandwidth)")
                                            log.info(f"⏱️ TIMING: forward_messages() call took {t_forward_done - t_forward_start:.2f}s")
                                            log.info(f"⏳ Connector will process and send to original group...")
                                            
                                            # DON'T wait here - connector handler will work independently
                                            pdf_found = True
                                        except asyncio.TimeoutError:
                                            pdf_found = False
                                        
                                        if not pdf_found:
                                            log.warning(f"⏱️ Timeout waiting for PDF after button click for DOI {doi}")
                                            await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                                    else:
                                        log.error(f"❌ Failed to click PDF button for DOI {doi}")
                                        await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                                finally:
                                    tg.remove_event_handler(_on_pdf_message, pdf_handler_key)
                                
                                break
                    
                    if pdf_found:
                        break
                    
                    await asyncio.sleep(1)
                
                if not pdf_found:
                    log.info(f"⏱️ Timeout waiting for PDF from Nexus for DOI {doi}")
                    await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                    nexus_doi_state.pop(doi_normalized, None)
                else:
                    # PDF forwarded successfully - connector will handle delivery
                    log.info(f"✅ PDF forwarded to connector for DOI {doi}")
            
            except FloodWaitError as e:
                log.warning(f"⚠️ Flood wait error: {e.seconds} seconds")
                await asyncio.sleep(e.seconds)
                await nexus_queue.put(request)
            
            except Exception as e:
                log.error(f"❌ Error processing DOI {doi} via Nexus: {e}", exc_info=True)
                await set_reaction(bot_app.bot, src_chat, src_msg_id, "❌")
                nexus_doi_state.pop(doi_normalized, None)
            
            finally:
                # Remove from active requests
                async with processing_lock:
                    active_doi_requests.discard(doi_normalized)
                
                log.info(f"✅ Fully completed processing DOI: {doi}")
                
                # CRITICAL: Signal that processing is complete
                nexus_processing_complete.set()
                log.info(f"✅ Signaled completion - next DOI can now be processed")
                
                # Final 3-second delay before processing next request
                log.info(f"⏱️ Waiting 3 seconds before processing next request...")
                await asyncio.sleep(3)
                log.info(f"✅ 3-second delay completed, ready for next request")
                nexus_queue.task_done()
        
        except Exception as e:
            log.error(f"❌ Unexpected error in nexus worker: {e}", exc_info=True)
            # Make sure to set the event even on error
            nexus_processing_complete.set()
            await asyncio.sleep(5)

async def connector_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle PDF documents in connector group and forward to source groups"""
    msg = update.message
    if not msg or not msg.document or msg.chat.id != CONNECTOR_GROUP:
        return
    
    log.info(f"📄 Document received in connector group")
    log.info(f"📄 Document file_id: {msg.document.file_id}")
    
    # Find the OLDEST DOI that has pdf_ready flag set and hasn't been processed yet
    doi = None
    doi_normalized = None
    state = None
    
    current_time = time.time()
    
    # Get all DOIs that are ready for PDF (pdf was forwarded to connector)
    ready_dois = [
        (d, s) for d, s in nexus_doi_state.items() 
        if s.get('pdf_ready', False) and current_time - s.get('pdf_ready_time', 0) < 60
    ]
    
    if ready_dois:
        # Use the oldest ready DOI (FIFO - first in, first out)
        doi_normalized, state = min(ready_dois, key=lambda x: x[1].get('pdf_ready_time', 0))
        doi = doi_normalized
        log.info(f"✅ Matched forwarded PDF to Nexus DOI: {doi}")
        log.info(f"📊 PDF ready time: {state.get('pdf_ready_time', 0)}, current time: {current_time}")
    else:
        log.info(f"⚠️ No ready Nexus DOI found for this PDF")
        log.info(f"📊 Available DOIs in state: {list(nexus_doi_state.keys())}")
        log.info(f"📊 Ready DOIs: {[d for d, s in nexus_doi_state.items() if s.get('pdf_ready', False)]}")
        return
    
    src_chat = state['src_chat']
    src_msg_id = state['src_msg_id']
    
    log.info(f"✅ Found state for DOI {doi} - src_chat: {src_chat}, src_msg_id: {src_msg_id}")
    
    try:
        # Verify message still exists using Telethon
        log.info(f"🔍 Verifying message {src_msg_id} still exists in chat {src_chat}")
        
        try:
            # Use Telethon to verify the message exists
            msg_check = await tg.get_messages(src_chat, ids=src_msg_id)
            if not msg_check:
                log.info(f"⚠️ Message {src_msg_id} no longer exists")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            # Verify DOI still exists in the message
            current_doi = valid_doi_message(msg_check.text)
            if not current_doi:
                log.info(f"⚠️ Message {src_msg_id} no longer contains a valid DOI")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            # Normalize for comparison
            current_doi_normalized = current_doi.lower()
            
            # Check if DOI changed
            if current_doi_normalized != doi_normalized:
                log.info(f"⚠️ Message {src_msg_id} DOI changed from {doi} to {current_doi}")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            log.info(f"✅ Message {src_msg_id} verified successfully - DOI remains: {current_doi}")
            
        except Exception as verify_error:
            log.error(f"❌ Error verifying message: {verify_error}")
            nexus_doi_state.pop(doi_normalized, None)
            return
        
        # Send PDF to source group as reply using file_id (ZERO BANDWIDTH!)
        log.info(f"📤 Sending PDF to chat {src_chat} as reply to message {src_msg_id} using file_id")
        
        sent_msg = await context.bot.send_document(
            chat_id=src_chat,
            document=msg.document.file_id,  # THIS IS THE KEY - file_id = zero bandwidth!
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین.",
            reply_to_message_id=src_msg_id
        )
        
        log.info(f"✅ PDF successfully sent to source group {src_chat} using file_id (ZERO BANDWIDTH)")
        log.info(f"✅ Sent message_id: {sent_msg.message_id}")
        
        # Update reaction to thumbs up (success)
        reaction_result = await set_reaction(context.bot, src_chat, src_msg_id, "👍")
        if reaction_result:
            log.info(f"✅ Set 👍 reaction for message {src_msg_id}")
        else:
            log.info(f"⚠️ Could not set 👍 reaction (group may not support reactions)")
        
        track_forwarded_message(src_msg_id, src_chat, sent_msg.message_id)
        
        log.info(f"✅ Complete: PDF sent for DOI {doi} via Nexus")
        
        # Clean up state - THIS SIGNALS TO WORKER THAT WE'RE DONE
        nexus_doi_state.pop(doi_normalized, None)
        log.info(f"✅ Removed DOI {doi} from nexus_doi_state - worker can proceed")
    
    except BadRequest as e:
        error_msg = str(e).lower()
        log.error(f"❌ BadRequest error forwarding PDF: {e}")
        log.error(f"❌ Error details - src_chat: {src_chat}, src_msg_id: {src_msg_id}, file_id: {msg.document.file_id}")
        
        if "reply message not found" in error_msg or "message to reply not found" in error_msg:
            log.info(f"⚠️ Original message {src_msg_id} was deleted before PDF could be sent")
            # Try sending without reply
            try:
                log.info(f"🔄 Attempting to send without reply...")
                sent_msg = await context.bot.send_document(
                    chat_id=src_chat,
                    document=msg.document.file_id,
                    caption=f"DOI: {doi}\n\nاگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
                )
                log.info(f"✅ PDF sent without reply - message_id: {sent_msg.message_id}")
            except Exception as retry_error:
                log.error(f"❌ Failed to send even without reply: {retry_error}")
        else:
            log.error(f"❌ Other BadRequest error: {error_msg}")
        
        nexus_doi_state.pop(doi_normalized, None)
    
    except Exception as e:
        log.error(f"❌ Unexpected error forwarding PDF to source group: {e}", exc_info=True)
        log.error(f"❌ Error type: {type(e).__name__}")
        log.error(f"❌ Error details - src_chat: {src_chat}, src_msg_id: {src_msg_id}, doi: {doi}")
        
        # Try to set error reaction
        try:
            await set_reaction(context.bot, src_chat, src_msg_id, "❌")
        except Exception as reaction_error:
            log.error(f"❌ Could not set error reaction: {reaction_error}")
        
        nexus_doi_state.pop(doi_normalized, None)

async def connector_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle PDF documents in connector group and forward to source groups"""
    t_handler_entered = time.time()
    msg = update.message
    if not msg or not msg.document or msg.chat.id != CONNECTOR_GROUP:
        return
    
    log.info(f"📄 Document received in connector group")
    log.info(f"📄 Document file_id: {msg.document.file_id}")
    
    # Find the OLDEST DOI that has pdf_ready flag set and hasn't been processed yet
    doi = None
    doi_normalized = None
    state = None
    
    current_time = time.time()
    
    # Get all DOIs that are ready for PDF (pdf was forwarded to connector)
    ready_dois = [
        (d, s) for d, s in nexus_doi_state.items() 
        if s.get('pdf_ready', False) and current_time - s.get('pdf_ready_time', 0) < 60
    ]
    
    if ready_dois:
        # Use the oldest ready DOI (FIFO - first in, first out)
        doi_normalized, state = min(ready_dois, key=lambda x: x[1].get('pdf_ready_time', 0))
        doi = doi_normalized
        log.info(f"✅ Matched forwarded PDF to Nexus DOI: {doi}")
        log.info(f"📊 PDF ready time: {state.get('pdf_ready_time', 0)}, current time: {current_time}")
        log.info(f"⏱️ TIMING: {t_handler_entered - state.get('pdf_ready_time', t_handler_entered):.2f}s between "
                 f"forward_messages() completing and this webhook update arriving")
    else:
        log.info(f"⚠️ No ready Nexus DOI found for this PDF")
        log.info(f"📊 Available DOIs in state: {list(nexus_doi_state.keys())}")
        log.info(f"📊 Ready DOIs: {[d for d, s in nexus_doi_state.items() if s.get('pdf_ready', False)]}")
        return
    
    src_chat = state['src_chat']
    src_msg_id = state['src_msg_id']
    
    log.info(f"✅ Found state for DOI {doi} - src_chat: {src_chat}, src_msg_id: {src_msg_id}")
    
    try:
        # Verify message still exists using Telethon
        log.info(f"🔍 Verifying message {src_msg_id} still exists in chat {src_chat}")
        t_verify_start = time.time()
        
        try:
            # Use Telethon to verify the message exists
            msg_check = await tg.get_messages(src_chat, ids=src_msg_id)
            log.info(f"⏱️ TIMING: get_messages() verify call took {time.time() - t_verify_start:.2f}s")
            if not msg_check:
                log.info(f"⚠️ Message {src_msg_id} no longer exists")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            # Verify DOI still exists in the message
            current_doi = valid_doi_message(msg_check.text)
            if not current_doi:
                log.info(f"⚠️ Message {src_msg_id} no longer contains a valid DOI")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            # Normalize for comparison
            current_doi_normalized = current_doi.lower()
            
            # Check if DOI changed
            if current_doi_normalized != doi_normalized:
                log.info(f"⚠️ Message {src_msg_id} DOI changed from {doi} to {current_doi}")
                nexus_doi_state.pop(doi_normalized, None)
                return
            
            log.info(f"✅ Message {src_msg_id} verified successfully - DOI remains: {current_doi}")
            
        except Exception as verify_error:
            log.error(f"❌ Error verifying message: {verify_error}")
            nexus_doi_state.pop(doi_normalized, None)
            return
        
        # Send PDF to source group as reply using file_id (ZERO BANDWIDTH!)
        log.info(f"📤 Sending PDF to chat {src_chat} as reply to message {src_msg_id} using file_id")
        t_send_start = time.time()
        
        sent_msg = await context.bot.send_document(
            chat_id=src_chat,
            document=msg.document.file_id,  # THIS IS THE KEY - file_id = zero bandwidth!
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین.",
            reply_to_message_id=src_msg_id
        )
        
        log.info(f"✅ PDF successfully sent to source group {src_chat} using file_id (ZERO BANDWIDTH)")
        log.info(f"✅ Sent message_id: {sent_msg.message_id}")
        log.info(f"⏱️ TIMING: send_document() call took {time.time() - t_send_start:.2f}s")
        log.info(f"⏱️ TIMING: {time.time() - t_handler_entered:.2f}s total inside connector_handler")
        
        # Update reaction to thumbs up (success)
        reaction_result = await set_reaction(context.bot, src_chat, src_msg_id, "👍")
        if reaction_result:
            log.info(f"✅ Set 👍 reaction for message {src_msg_id}")
        else:
            log.info(f"⚠️ Could not set 👍 reaction (group may not support reactions)")
        
        track_forwarded_message(src_msg_id, src_chat, sent_msg.message_id)
        
        log.info(f"✅ Complete: PDF sent for DOI {doi} via Nexus")
        
        # Clean up state - THIS SIGNALS TO WORKER THAT WE'RE DONE
        nexus_doi_state.pop(doi_normalized, None)
        log.info(f"✅ Removed DOI {doi} from nexus_doi_state - worker can proceed")
    
    except BadRequest as e:
        error_msg = str(e).lower()
        log.error(f"❌ BadRequest error forwarding PDF: {e}")
        log.error(f"❌ Error details - src_chat: {src_chat}, src_msg_id: {src_msg_id}, file_id: {msg.document.file_id}")
        
        if "reply message not found" in error_msg or "message to reply not found" in error_msg:
            log.info(f"⚠️ Original message {src_msg_id} was deleted before PDF could be sent")
            # Try sending without reply
            try:
                log.info(f"🔄 Attempting to send without reply...")
                sent_msg = await context.bot.send_document(
                    chat_id=src_chat,
                    document=msg.document.file_id,
                    caption=f"DOI: {doi}\n\nاگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
                )
                log.info(f"✅ PDF sent without reply - message_id: {sent_msg.message_id}")
            except Exception as retry_error:
                log.error(f"❌ Failed to send even without reply: {retry_error}")
        else:
            log.error(f"❌ Other BadRequest error: {error_msg}")
        
        nexus_doi_state.pop(doi_normalized, None)
    
    except Exception as e:
        log.error(f"❌ Unexpected error forwarding PDF to source group: {e}", exc_info=True)
        log.error(f"❌ Error type: {type(e).__name__}")
        log.error(f"❌ Error details - src_chat: {src_chat}, src_msg_id: {src_msg_id}, doi: {doi}")
        
        # Try to set error reaction
        try:
            await set_reaction(context.bot, src_chat, src_msg_id, "❌")
        except Exception as reaction_error:
            log.error(f"❌ Could not set error reaction: {reaction_error}")
        
        nexus_doi_state.pop(doi_normalized, None)


async def cleanup_old_nexus_state():
    """Periodically clean up old DOI states (older than 5 minutes)"""
    while True:
        try:
            await asyncio.sleep(60)  # Run every minute
            current_time = time.time()
            to_remove = []
            
            for doi, state in nexus_doi_state.items():
                if current_time - state['timestamp'] > 300:  # 5 minutes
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
        log.info(f"⚠️ Skipping PDF - no valid DOI found")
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
    
    doi = valid_doi_message(text)
    
    if not doi:
        return
    
    doi_normalized = doi.lower()
    original_message_id = message.message_id
    
    # Prevent duplicate processing of the same DOI
    async with processing_lock:
        if doi_normalized in active_doi_requests:
            log.info(f"⏭️ DOI {doi} already being processed, skipping duplicate request")
            return
        
        # Mark this DOI as being processed
        active_doi_requests.add(doi_normalized)
    
    try:
        # Check if DOI exists in archive
        archive_message_id = DOI_INDEX.get(doi_normalized)
        
        if archive_message_id:
            # DOI found in archive - use original flow
            log.info(f"✅ DOI found in archive: {doi}")
            
            # Cache the request
            cache_message(SOURCE_GROUP_ID, original_message_id, {
                "doi": doi,
                "type": "doi_request",
                "archive_message_id": archive_message_id
            })
            
            # Step 1: Set reaction immediately
            reaction_success = await set_reaction(context.bot, SOURCE_GROUP_ID, original_message_id, "👍")
            
            if not reaction_success:
                log.warning(f"⚠️ Could not set reaction for message {original_message_id} - message may be deleted")
                return
            
            log.info(f"✅ Set reaction for DOI request: {doi}, waiting 10 seconds...")
            
            # Step 2: Wait 10 seconds
            await asyncio.sleep(10)
            
            # Step 3: Check if message still exists
            try:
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
                return
            except Exception as e:
                log.warning(f"⚠️ Error checking if message exists: {e}")
                return
            
            # Step 4: Send the PDF from archive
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
            
            # Cache the request
            cache_message(SOURCE_GROUP_ID, original_message_id, {
                "doi": doi,
                "type": "doi_request_nexus",
                "archive_message_id": None
            })
            
            # CRITICAL: Wait for any previous Nexus processing to complete
            log.info(f"⏳ Waiting for previous Nexus processing to complete before queuing DOI: {doi}")
            await nexus_processing_complete.wait()
            log.info(f"✅ Previous processing complete, now queuing DOI: {doi}")
            
            # Clear the event BEFORE queuing (so next request will wait)
            nexus_processing_complete.clear()
            
            # Queue for Nexus processing
            await nexus_queue.put({
                'doi': doi,
                'src_chat': SOURCE_GROUP_ID,
                'src_msg_id': original_message_id,
                'timestamp': time.time()
            })
            
            log.info(f"📥 Queued DOI for Nexus processing: {doi} (Queue size: {nexus_queue.qsize()})")
    
    finally:
        # Remove from active requests only for archive requests
        # For Nexus requests, removal happens in nexus_worker after complete processing
        if doi_normalized in DOI_INDEX:
            async with processing_lock:
                active_doi_requests.discard(doi_normalized)
            log.info(f"✅ Released DOI from active processing (archive): {doi}")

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
    if cached and cached.get("type") in ["doi_request", "doi_request_nexus"]:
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
    """Handle incoming webhook updates"""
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
    """Health check endpoint"""
    return {"status": "ok", "bot": "running"}

@app.on_event("startup")
async def startup():
    global ptb_app, tg, bot_application, processing_lock, nexus_processing_complete
    
    # Initialize the processing lock and event
    processing_lock = asyncio.Lock()
    nexus_processing_complete = asyncio.Event()
    nexus_processing_complete.set()  # Initially set (not processing anything)
    log.info("✅ Processing lock and completion event initialized")

    # Initialize Telegram Bot
    ptb_app = ApplicationBuilder().token(BOT_TOKEN).build()
    bot_application = ptb_app

    # Initialize Telethon FIRST (before adding handlers)
    if API_ID and API_HASH and TELETHON_SESSION and NEXUS_BOT and CONNECTOR_GROUP:
        try:
            tg = TelegramClient(
                StringSession(TELETHON_SESSION),
                API_ID,
                API_HASH
            )
            await tg.start()
            log.info("✅ Telethon client started")

            # Resolve Nexus bot entity
            nexus_entity = await get_nexus_bot_entity()
            if not nexus_entity:
                log.error("❌ Failed to resolve Nexus bot entity")
                tg = None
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
        log.info("⚠️ Nexus fallback not configured")
        tg = None

    # Now add handlers (after tg is initialized)
    ptb_app.add_handler(CommandHandler("react", handle_react_command))
    ptb_app.add_handler(CommandHandler("remove", handle_remove_command))
    ptb_app.add_handler(CommandHandler("reload", handle_reload_command))
    ptb_app.add_handler(CommandHandler("stats", handle_stats_command))

    # Connector group handler
    if CONNECTOR_GROUP and tg:  # Only add if tg is available
        ptb_app.add_handler(
            MessageHandler(
                filters.Document.ALL & filters.Chat(CONNECTOR_GROUP),
                connector_handler
            )
        )
        log.info(f"✅ Connector handler registered for group {CONNECTOR_GROUP}")

    # PDF reply handler
    ptb_app.add_handler(
        MessageHandler(
            filters.Document.PDF & filters.REPLY,
            pdf_reply_handler
        )
    )

    # DOI request handler
    ptb_app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Chat(SOURCE_GROUP_ID),
            handle_doi_request
        )
    )

    # Edit handler
    ptb_app.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_MESSAGE,
            handle_message_edited
        )
    )

    await ptb_app.initialize()

    # Set webhook
    webhook_url = f"{RENDER_URL}{WEBHOOK_PATH}"
    log.info(f"Setting webhook to: {webhook_url}")
    await ptb_app.bot.set_webhook(webhook_url)

    await ptb_app.start()

    # Initialize Telethon
    if API_ID and API_HASH and TELETHON_SESSION and NEXUS_BOT and CONNECTOR_GROUP:
        try:
            tg = TelegramClient(
                StringSession(TELETHON_SESSION),
                API_ID,
                API_HASH
            )
            await tg.start()
            log.info("✅ Telethon client started")

            # Resolve Nexus bot entity early (CRITICAL)
            nexus_entity = await get_nexus_bot_entity()
            if not nexus_entity:
                log.error("❌ Failed to resolve Nexus bot entity")
                log.error("Bot will work in archive-only mode without Nexus fallback")
                tg = None
            else:
                log.info(f"✅ Nexus bot entity resolved: ID={nexus_entity.id}, Username=@{nexus_entity.username}")
                
                # Start worker tasks only if entity resolution succeeded
                asyncio.create_task(nexus_worker(ptb_app))
                asyncio.create_task(cleanup_old_nexus_state())
                log.info("✅ Nexus worker and cleanup tasks started")

        except Exception as e:
            log.error(f"❌ Telethon initialization failed: {e}", exc_info=True)
            log.info("Bot will work in archive-only mode without Nexus fallback")
            tg = None
    else:
        log.info("⚠️ Nexus fallback not configured (missing required environment variables)")
        missing = []
        if not API_ID: missing.append("API_ID")
        if not API_HASH: missing.append("API_HASH")
        if not TELETHON_SESSION: missing.append("TELETHON_SESSION")
        if not NEXUS_BOT: missing.append("NEXUS_BOT")
        if not CONNECTOR_GROUP: missing.append("CONNECTOR_GROUP")
        log.info(f"Missing variables: {', '.join(missing)}")
        tg = None

    log.info("🚀 Enhanced webhook bot started on Render")
    log.info(f"📊 Loaded {len(DOI_INDEX)} DOIs from index")
    nexus_status = "✅ Enabled" if tg and NEXUS_BOT else "❌ Disabled"
    log.info(f"🔍 Nexus fallback: {nexus_status}")


@app.on_event("shutdown")
async def shutdown():
    """Cleanup on shutdown"""
    if ptb_app:
        await ptb_app.stop()
        await ptb_app.shutdown()
    if tg:
        await tg.disconnect()
    
    nexus_status = "✅ Enabled" if tg and NEXUS_BOT else "❌ Disabled"
    log.info(f"👋 Bot stopped | Nexus fallback: {nexus_status}")
