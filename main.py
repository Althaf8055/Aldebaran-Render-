import os
import re
import logging
import asyncio
import pandas as pd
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
RENDER_URL = os.environ["RENDER_URL"]  # https://your-render-service.onrender.com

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
    await context.bot._post(
        "setMessageReaction",
        data={"chat_id": chat_id, "message_id": message_id, "reaction": reaction}
    )

async def is_admin(context, chat_id, user_id):
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ["creator", "administrator"]
    except Exception as e:
        log.warning(f"⚠️ Admin check failed: {e}")
        return False

# =============================================
# YOUR HANDLERS (reuse)
# =============================================
async def pdf_reply_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if (not message or not message.document or message.document.mime_type != "application/pdf" or
        not message.reply_to_message or message.chat_id not in SOURCE_GROUP_IDS):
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
        except Exception as e:
            log.error(f"❌ Error sending to {chat_id}: {e}")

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
    except Exception as e:
        log.error(f"❌ Error: {e}")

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
    if not unique_dois:
        return
    doi, archive_message_id = next(((d, DOI_INDEX[d]) for d in unique_dois if d in DOI_INDEX), (None, None))
    if doi is None:
        return
    original_message_id = message.message_id
    try:
        await set_reaction(context, SOURCE_GROUP_ID, original_message_id, "👍")
    except:
        pass
    await asyncio.sleep(10)
    try:
        await context.bot.copy_message(
            chat_id=SOURCE_GROUP_ID,
            from_chat_id=ARCHIVE_GROUP_ID,
            message_id=archive_message_id,
            reply_to_message_id=original_message_id,
            caption="اگر فایلی که دانلود شده براتون مشکل داره به ادمین ها اطلاع بدین."
        )
    except Exception as e:
        log.error(f"❌ Error sending PDF for {doi}: {e}")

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

    ptb_app.add_handler(CommandHandler("react", handle_react_command))
    ptb_app.add_handler(CommandHandler("remove", handle_remove_command))
    ptb_app.add_handler(MessageHandler(filters.Document.PDF, pdf_reply_handler))
    ptb_app.add_handler(MessageHandler(filters.TEXT & ~filters.Regex(r"^/"), handle_doi_request))

    await ptb_app.initialize()
    await ptb_app.bot.set_webhook(RENDER_URL + WEBHOOK_PATH)
    await ptb_app.start()
    log.info("🚀 Webhook bot started on Render")

@app.on_event("shutdown")
async def shutdown():
    await ptb_app.stop()
    await ptb_app.shutdown()

@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    update = Update.de_json(await request.json(), ptb_app.bot)
    await ptb_app.process_update(update)
    return {"ok": True}

@app.get("/")
async def root():
    return {"status": "alive"}
