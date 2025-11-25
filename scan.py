#!/usr/bin/env python3
"""
Corrected version:
✔ Detect DOI messages
✔ Only process if they have EXACTLY ONE DOI
✔ Find PDF replies TO the DOI message (correct direction)
✔ Forward that PDF
"""

import os
import re
import json
import time
import asyncio
import requests
import base64

from telethon import TelegramClient
from telethon.sessions import StringSession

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
        if r.status_code == 200:
            sha = r.json().get("sha")
        else:
            sha = None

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
SOURCE_GROUP_IDS = [int(s.strip()) for s in os.environ.get("SOURCE_GROUP_IDS", "").split(",") if s.strip()]
TARGET_GROUP_ID = int(os.environ.get("TARGET_GROUP_ID"))
RATE_SLEEP = float(os.environ.get("RATE_SLEEP", "0"))

if not API_ID or not API_HASH or not SOURCE_GROUP_IDS or not TARGET_GROUP_ID:
    raise SystemExit("Missing required environment variables.")

# -------------------------
# Processed tracking
# -------------------------
PROCESSED_FILE = "processed.json"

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

    # ALSO push to GitHub
    try:
        github.update_file(PROCESSED_FILE, data)
    except Exception as e:
        print("⚠️ GitHub update failed:", e)

# -------------------------
# DOI regex
# -------------------------
DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b", re.IGNORECASE)

# -------------------------
# Crossref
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
        name = f"{given} {family}".strip() or a.get("name", "")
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
        pub_date = "-".join(str(x) for x in dp)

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
client = TelegramClient(
    StringSession(SESSION_STR) if SESSION_STR else "session",
    API_ID, API_HASH
)

# -------------------------
# Main logic
# -------------------------
async def process_all():
    await client.start()
    me = await client.get_me()
    print(f"Logged in as: {me.username or me.first_name} (id={me.id})")

    processed = load_processed()
    print(f"Loaded {len(processed)} processed entries")

    for src in SOURCE_GROUP_IDS:
        print(f"\n=== Scanning source: {src} ===")

        async for msg in client.iter_messages(src, limit=None):
            try:
                if not msg or not msg.message:
                    continue

                matches = DOI_REGEX.findall(msg.message)
                if len(matches) != 1:
                    continue

                doi = matches[0]
                key = (str(src), msg.id)

                if key in processed:
                    continue

                # Find replies TO the DOI message
                pdf_reply = None
                async for reply in client.iter_messages(src, reply_to=msg.id):
                    if reply and reply.document:
                        if "pdf" in (reply.document.mime_type or "").lower():
                            pdf_reply = reply
                            break

                if not pdf_reply:
                    continue

                print(f"DOI {doi} → Found PDF reply (msg {pdf_reply.id})")

                caption = fetch_crossref_caption(doi)

                await client.send_file(
                    TARGET_GROUP_ID,
                    pdf_reply.document,
                    caption=caption,
                    force_document=True,
                    parse_mode="markdown"
                )

                print(f"Forwarded PDF for DOI {doi}")

                processed.add(key)
                save_processed(processed)     # <-- GitHub sync here
                time.sleep(RATE_SLEEP)

            except Exception as e:
                print(f"Error processing msg {msg.id}: {e}")
                continue

    print("Done. Closing client.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(process_all())
