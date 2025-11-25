#!/usr/bin/env python3
"""
Corrected version with unprocessed.json tracking:
✔ Detect DOI messages
✔ Only process if they have EXACTLY ONE DOI
✔ Find PDF replies TO the DOI message
✔ Forward that PDF
✔ Record errors in unprocessed.json (so they are never retried)
"""

import os
import re
import json
import time
import asyncio
import requests

from telethon import TelegramClient
from telethon.sessions import StringSession
from github_manager import push_processed_json


# -------------------------
# Config
# -------------------------
API_ID = int(os.environ.get("TELETHON_API_ID", "0"))
API_HASH = os.environ.get("TELETHON_API_HASH", "")
SESSION_STR = os.environ.get("TELETHON_STRING_SESSION")
SOURCE_GROUP_IDS = [int(s.strip()) for s in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if s.strip()]
TARGET_GROUP_ID = int(os.environ.get("TARGET_GROUP_ID"))
RATE_SLEEP = float(os.environ.get("RATE_SLEEP", "0"))

if not API_ID or not API_HASH or not SOURCE_GROUP_IDS or not TARGET_GROUP_ID:
    raise SystemExit("Missing required environment variables.")


# -------------------------
# JSON tracking files
# -------------------------
PROCESSED_FILE = "processed.json"
UNPROCESSED_FILE = "unprocessed.json"


def load_processed():
    if not os.path.exists(PROCESSED_FILE):
        return set()
    try:
        with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
            return set(tuple(x) for x in json.load(f))
    except:
        return set()


def save_processed(processed):
    data = [list(x) for x in processed]

    with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    try:
        push_processed_json(data)
    except Exception as e:
        print("GitHub sync error:", e)


# -------------------------
# New: unprocessed error tracking
# -------------------------
def load_unprocessed():
    if not os.path.exists(UNPROCESSED_FILE):
        return set()
    try:
        with open(UNPROCESSED_FILE, "r", encoding="utf-8") as f:
            return set(tuple(x) for x in json.load(f))
    except:
        return set()


def save_unprocessed(unprocessed):
    data = [list(x) for x in unprocessed]

    with open(UNPROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# -------------------------
# DOI regex
# -------------------------
DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b", re.IGNORECASE)


# -------------------------
# Crossref fetch
# -------------------------
def fetch_crossref_caption(doi: str, max_authors=12) -> str:
    url = "https://api.crossref.org/works/" + requests.utils.requote_uri(doi)
    try:
        r = requests.get(url, headers={"User-Agent": "telethon-bot"}, timeout=15)
        r.raise_for_status()
        data = r.json().get("message", {})
    except Exception:
        return f"🔗 DOI: [{doi}](https://doi.org/{doi})"

    title = data.get("title", [""])[0]

    authors = []
    for a in data.get("author", [])[:max_authors]:
        given = a.get("given", "")
        family = a.get("family", "")
        name = f"{given} {family}".strip()
        if not name:
            name = a.get("name")
        if name:
            authors.append(name)
    authors_str = ", ".join(authors)

    journal = data.get("container-title", [""])[0]

    pub_date = ""
    try:
        dp = data["published-print"]["date-parts"][0]
    except:
        try:
            dp = data["published-online"]["date-parts"][0]
        except:
            dp = []

    if dp:
        if len(dp) == 3:
            pub_date = f"{dp[0]}-{dp[1]}-{dp[2]}"
        elif len(dp) == 2:
            pub_date = f"{dp[0]}-{dp[1]}"
        elif len(dp) == 1:
            pub_date = str(dp[0])

    caption = f"**{title}**\n"

    if authors_str:
        caption += f"📝 **Authors**: {authors_str}\n"

    if pub_date:
        caption += f"📅 **Published**: {pub_date}\n"

    if journal:
        caption += f"📚 **Journal**: {journal}\n"

    caption += f"🔗 **DOI**: [{doi}](https://doi.org/{doi})"

    if len(caption) > 900:
        caption = caption[:897] + "..."

    return caption


# -------------------------
# Telethon client
# -------------------------
if SESSION_STR:
    client = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
else:
    client = TelegramClient("session", API_ID, API_HASH)


# -------------------------
# Main logic
# -------------------------
async def process_all():
    await client.start()
    me = await client.get_me()
    print(f"Logged in as: {me.username or me.first_name} (id={me.id})")

    processed = load_processed()
    unprocessed = load_unprocessed()

    print(f"Loaded {len(processed)} processed entries")
    print(f"Loaded {len(unprocessed)} unprocessed error entries")

    for src in SOURCE_GROUP_IDS:
        print(f"\n=== Scanning source: {src} ===")

        async for msg in client.iter_messages(src, limit=None):
        
            # create key BEFORE the try
            key = (str(src), msg.id)
        
            try:
                if not msg or not msg.message:
                    continue
        
                if key in processed or key in unprocessed:
                    continue


                matches = DOI_REGEX.findall(msg.message)
                if len(matches) != 1:
                    continue

                doi = matches[0]

                pdf_reply = None
                async for reply in client.iter_messages(src, reply_to=msg.id):
                    if reply and reply.document:
                        if "pdf" in (reply.document.mime_type or "").lower():
                            pdf_reply = reply
                            break

                if not pdf_reply:
                    continue

                caption = fetch_crossref_caption(doi)

                await client.send_file(
                    TARGET_GROUP_ID,
                    pdf_reply.document,
                    caption=caption,
                    force_document=True,
                    parse_mode="markdown"
                )

                processed.add(key)
                save_processed(processed)

                time.sleep(RATE_SLEEP)

            except Exception as e:
                print(f"Error processing msg {key}: {e}")
                unprocessed.add(key)
                save_unprocessed(unprocessed)
            
                # NEW — Upload unprocessed.json to GitHub
                from github_manager import push_unprocessed_json
                push_unprocessed_json([list(x) for x in unprocessed])
            
                continue



    print("Done. Closing client.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(process_all())
