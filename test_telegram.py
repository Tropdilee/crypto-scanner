"""
Checks whether your Telegram settings are correct, without starting the scanner.

Usage:
  ./venv/bin/python test_telegram.py

Finds your chat id if it is still missing, and otherwise sends a test message.
Your token is never printed.
"""
import os
import sys

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    print("python-dotenv is missing. Run install.py first (python3 install.py; Windows: py install.py).")
    sys.exit(1)

# Reads encrypted or plain credentials, the same way the scanner does.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from secrets_store import load_credentials
    from telegram_commands import hide_token
    TOKEN, CHAT_ID = (v.strip() for v in load_credentials())
except Exception as e:
    print(f"Could not read the Telegram credentials: {e}")
    sys.exit(1)
API = f"https://api.telegram.org/bot{TOKEN}"


def fail(msg, *hints):
    print(f"\n  FAILED: {msg}")
    for h in hints:
        print(f"     {h}")
    sys.exit(1)


def main():
    print("Telegram check\n")

    if not TOKEN:
        fail("no Telegram bot token in .env",
             "Create a bot via @BotFather in Telegram (/newbot).",
             "Then put the token in .env, without quotes.")
    print(f"  token found ({len(TOKEN)} characters, not shown)")

    # 1. Is the token valid?
    try:
        r = requests.get(f"{API}/getMe", timeout=15)
    except requests.RequestException as e:
        fail(f"cannot reach Telegram: {hide_token(e)}", "Check your internet connection.")

    if r.status_code == 401:
        fail("Telegram rejects the token (401 Unauthorized)",
             "The token is wrong or has been revoked.",
             "Ask @BotFather for a new one with /token.")
    if r.status_code == 404:
        fail("Telegram does not recognise this token (404)",
             "The token has the wrong shape. A real one looks like",
             "<digits>:<long-string-from-BotFather> - digits, a colon,",
             "then a long string. Copy it again from @BotFather.")
    if not r.ok:
        fail(f"getMe returned HTTP {r.status_code}: {r.text[:200]}")

    bot = r.json()["result"]
    print(f"  token is valid, bot: @{bot.get('username')}")

    # 2. Work out the chat id
    chat_id = CHAT_ID
    if not chat_id:
        print("\n  TELEGRAM_CHAT_ID is still empty; looking it up...")
        r = requests.get(f"{API}/getUpdates", timeout=15)
        try:
            payload = r.json()
        except ValueError:
            payload = {}

        # Do not treat an API error as "no messages yet": a webhook, for example,
        # makes getUpdates fail outright and that needs a different fix.
        if not payload.get("ok", False):
            description = payload.get("description", f"HTTP {r.status_code}")
            hints = [f"Telegram said: {description}"]
            if "webhook" in description.lower():
                hints += [
                    "A webhook is active on this bot, which blocks getUpdates.",
                    "Remove it with this URL in your browser (keep the token private):",
                    f"  https://api.telegram.org/bot<YOUR_TOKEN>/deleteWebhook",
                    "then run this script again.",
                ]
            fail("cannot read updates", *hints)

        updates = payload.get("result", [])
        chats = {}
        for u in updates:
            msg = u.get("message") or u.get("channel_post") or {}
            chat = msg.get("chat")
            if chat:
                name = chat.get("username") or chat.get("title") or chat.get("first_name", "?")
                chats[chat["id"]] = f"{name} ({chat.get('type')})"
        if not chats:
            fail("no chats found",
                 f"Open Telegram, search for @{bot.get('username')}, and send it a message",
                 "yourself - /start is enough. A bot cannot start the conversation,",
                 "so until you message it there is no chat id to find.",
                 "Then run this script again.",
                 "",
                 "Or ask @userinfobot in Telegram: it answers with your chat id.",
                 "",
                 "Already messaged it days ago? Telegram only keeps about 24 hours of",
                 "updates, so just send it another message.")
        print("\n  Chats found:")
        for cid, name in chats.items():
            print(f"     TELEGRAM_CHAT_ID={cid}    <- {name}")
        print("\n  Put the right line in .env and run this script again.")
        sys.exit(0)

    # 3. Send a test message
    print(f"  chat id: {chat_id}")
    r = requests.post(f"{API}/sendMessage", timeout=15,
                      json={"chat_id": chat_id, "text": "Test message from your crypto scanner. Everything works."})
    if r.status_code == 400:
        fail(f"Telegram rejects the chat: {r.json().get('description')}",
             "Usually TELEGRAM_CHAT_ID is wrong, or you have never sent the bot",
             "a message yourself. Clear TELEGRAM_CHAT_ID and run this script",
             "again to look up the right number.")
    if not r.ok:
        fail(f"sendMessage returned HTTP {r.status_code}: {r.text[:200]}")

    print("\n  SUCCESS. Check Telegram, the test message is there.")
    print("  Now restart the scanner so it picks up the new .env.")


if __name__ == "__main__":
    main()
