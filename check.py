from telethon import TelegramClient
from telethon.sessions import StringSession
import os

API_ID = int(os.environ["TELETHON_API_ID"])
API_HASH = os.environ["TELETHON_API_HASH"]
SESSION = os.environ["TELETHON_STRING_SESSION"]

print("API_ID:", API_ID)
print("API_HASH:", API_HASH)
print("SESSION length:", len(SESSION) if SESSION else "None")

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)

async def main():
    print("Starting client...")
    await client.start()
    print("Client started.")

    print("Dialogs:")
    async for d in client.iter_dialogs():
        print(d.id, d.name)

with client:
    client.loop.run_until_complete(main())
