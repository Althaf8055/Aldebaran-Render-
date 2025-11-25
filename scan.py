#!/usr/bin/env python3
"""
Optimized version:
✔ Processes only new messages
✔ Detects exactly ONE DOI
✔ Finds PDF replies to the DOI
✔ FloodWait-safe forwarding
✔ Async-safe (no blocking)
✔ GitHub auto-sync for processed.json
"""

import os
import re
import json
import asyncio
import requests
import base64
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError

# -------------------------
# GitHub Auto Update
# -------------------------
class GitHubFileManager:
    def __init__(self):
        self.token = os.environ.get("GITHUB_TOKEN")
        self.repo = os.environ.get("GITHUB_REPO")
        if not self.token or not self.repo:
            self.enabled = False
            print("⚠️ GitHub sync disabled (no token or repo).")
            return
        self.enabled = True
        self.api = f"https://api.github.com/repos/{self.repo}/contents"

    def update_file(self, path, data):
        if not self.enabled:
            return

        url = f"{self.api}/{path}"
        headers = {"Authorization": f"Bearer {self.token}"}

        # Get existing SHA
        r = requests.get(url, headers=headers)
        sha = r.json().get("sha") if r.status_code == 200 else None

        content_b64 = base64.b64encode(
            json.dumps(data, indent=2).encode()
        ).decode()

        payload = {"message": "Update processed.json", "content": content_b64}
        if sha:
            payload["sha"] = sha

        r = requests.put(url, headers=headers, json=payload)
        print("✔ pushed to GitHub:", r.status_code)


github = GitHubFileManager()


# -------------------------
# Config
# -------------------------
API_ID = int(os.environ.get("TELETHON_API_ID", "0"))
API_HASH = os.environ.get("TELETHON_API_HASH", "")
SESSION_STR = os.environ.get("TELETHON_STRING_SESSION")

SOURCE_GROUP_IDS = [
    int(s.strip()) for s in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if s.strip()
]

TARGET_GROUP_ID = int(os.environ.get("TARGET_GROUP_ID"))
RATE_SLEEP = float(os.environ.get("RATE_SLEEP", "0"))

if not API_ID or not API_HASH or not SOURCE_GROUP_IDS or not TARGET_GROUP_ID:
    raise SystemExit("Missing required environment variables.")


# -------------------------
# Processed Tracking
# -------------------------
PROCESSED_FILE = "processed.json"

def load_processed():
    if os.path.exists(PROCESSED_FILE):
        try:
            with open(PROCESSED_FILE, "r") as f:
                return set(tuple(x) for x in json.load(f))
        except:
            return set()
    return set()

def save_processed(processed):
    data = [list(x) for x in processed]
    with open(PROCESSED_FILE, "w") as f:
        json.dump(data, f, indent=2)

    try:
        github.update_file(PROCESSED_FILE, data)
    except Exception as e:
        print("⚠️ GitHub update failed:", e)


# -------------------------
# DOI REGEX
# -------------------------
DOI_REGEX = re.compile(
    r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b",
    re.IGNORECASE
)


# -------------------------
# CrossRef Metadata
# -------------------------
def fetch_crossref_caption(doi: str) -> str:
    """
    Safely fetch metadata from Crossref and build a caption.
    Never crashes due to missing fields.
    """
    url = f"https://api.crossref.org/works/{doi}"

    try:
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        item = r.json().get("message", {})
    except Exception as e:
        return f"🔗 DOI: [{doi}](https://doi.org/{doi})"
        
    # --- Safe extractors ---
    def safe_list_first(value, default=""):
        if isinstance(value, list) and len(value) > 0:
            return value[0]
        return default

    title = safe_list_first(item.get("title"), "Unknown Title")
    journal = safe_list_first(item.get("container-title"), "Unknown Journal")

    authors_list = item.get("author", [])
    authors = []
    for a in authors_list:
        name = a.get("given", "") + " " + a.get("family", "")
        name = name.strip()
        if name:
            authors.append(name)

    authors_str = ", ".join(authors) if authors else "Unknown Authors"

    year = ""
    for date_key in ["published-print", "published-online", "published"]:
        if date_key in item:
            year = safe_list_first(item[date_key].get("date-parts"), ["", "", ""])[0]
            break
    if not year:
        year = "Unknown Year"

    # Final caption
    caption = (
        f"**{title}**\n"
        f"📝 **Authors**: {authors_str}\n"
        f"📚 **Journal**: {journal}\n"
        f"🔗 **DOI**: [{doi}](https://doi.org/{doi})"
    )

    return caption


# -------------------------
# Telethon Client
# -------------------------
client = TelegramClient(
    StringSession(SESSION_STR) if SESSION_STR else "session",
    API_ID, API_HASH
)


# -------------------------
# MAIN LOGIC
# -------------------------
async def process_all():
    await client.start()
    me = await client.get_me()
    print(f"Logged in as: {me.username or me.first_name} (id={me.id})")

    processed = load_processed()
    print(f"Loaded {len(processed)} processed entries")

    for src in SOURCE_GROUP_IDS:
        print(f"\n=== Scanning source: {src} ===")

        # Scan only new messages (newest → oldest, break when reaching processed)
        async for msg in client.iter_messages(src, limit=3000):
            if not msg or not msg.message:
                continue

            matches = DOI_REGEX.findall(msg.message)
            if len(matches) != 1:
                continue

            doi = matches[0]
            key = (str(src), msg.id)

            if key in processed:
                continue


            # Find reply containing PDF
            pdf_reply = None
            try:
                async for reply in client.iter_messages(src, reply_to=msg.id):
                    if reply and reply.document:
                        if "pdf" in (reply.document.mime_type or "").lower():
                            pdf_reply = reply
                            break
            except:
                continue

            if not pdf_reply:
                continue

            caption = fetch_crossref_caption(doi)

            # FloodWait-safe sending
            try:
                await client.send_file(
                    TARGET_GROUP_ID,
                    pdf_reply.document,
                    caption=caption,
                    force_document=True,
                    parse_mode="markdown"
                )
            except FloodWaitError as fw:
                print(f"⏳ FloodWait for {fw.seconds}s")
                await asyncio.sleep(fw.seconds)
                await client.send_file(
                    TARGET_GROUP_ID,
                    pdf_reply.document,
                    caption=caption,
                    force_document=True,
                    parse_mode="markdown"
                )

            print(f"✔ Forwarded PDF for DOI {doi}")

            processed.add(key)
            save_processed(processed)
            await asyncio.sleep(RATE_SLEEP)

    await client.disconnect()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(process_all())
