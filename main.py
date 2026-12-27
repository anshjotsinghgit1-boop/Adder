from __future__ import annotations

import asyncio
import io
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import qrcode
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, Message
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
FERNET_KEY = os.getenv("FERNET_KEY", "").strip()
DB_PATH = Path(os.getenv("DATABASE_PATH", "data/adder.sqlite3"))
SESSIONS_DIR = Path(os.getenv("SESSIONS_DIR", "data/sessions"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("adder")

if not all((BOT_TOKEN, OWNER_ID, API_ID, API_HASH, FERNET_KEY)):
    raise RuntimeError(
        "Set BOT_TOKEN, OWNER_ID, API_ID, API_HASH and FERNET_KEY in .env"
    )

try:
    cipher = Fernet(FERNET_KEY.encode())
except (ValueError, TypeError) as exc:
    raise RuntimeError("FERNET_KEY is invalid. Generate a Fernet key.") from exc

DB_PATH.parent.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
# QR login and any 2FA prompt must only ever appear in the owner's private chat.
dp.message.filter(F.chat.type == "private")
clients: dict[int, TelegramClient] = {}
pending_logins: dict[int, TelegramClient] = {}
monitoring_enabled = True


class LoginFlow(StatesGroup):
    waiting_for_2fa = State()


async def db() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(DB_PATH)
    conn.row_factory = aiosqlite.Row
    return conn


async def init_db() -> None:
    async with await db() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                first_name TEXT NOT NULL,
                session_enc TEXT NOT NULL,
                added_at TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                chat_id INTEGER,
                actor_id INTEGER,
                event_type TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        await conn.commit()


async def setting(key: str, default: str) -> str:
    async with await db() as conn:
        cur = await conn.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default


async def set_setting(key: str, value: str) -> None:
    async with await db() as conn:
        await conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await conn.commit()


async def save_account(user: Any, session_string: str) -> int:
    encrypted = cipher.encrypt(session_string.encode()).decode()
    async with await db() as conn:
        await conn.execute(
            """INSERT INTO accounts(telegram_id,username,first_name,session_enc,added_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
               username=excluded.username, first_name=excluded.first_name,
               session_enc=excluded.session_enc""",
            (
                user.id,
                user.username or "",
                user.first_name or "Telegram user",
                encrypted,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await conn.commit()
        cur = await conn.execute(
            "SELECT id FROM accounts WHERE telegram_id=?", (user.id,)
        )
        row = await cur.fetchone()
        return int(row["id"])


async def account_rows():
    async with await db() as conn:
        cur = await conn.execute(
            "SELECT id,telegram_id,username,first_name,added_at FROM accounts ORDER BY id"
        )
        return await cur.fetchall()


async def log_event(account_id: int, chat_id: int, actor_id: int, kind: str, details: str):
    async with await db() as conn:
        await conn.execute(
            """INSERT INTO events(account_id,chat_id,actor_id,event_type,details,created_at)
               VALUES(?,?,?,?,?,?)""",
            (
                account_id, chat_id, actor_id, kind, details[:500],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await conn.commit()


async def notify_owner(text: str) -> None:
    try:
        await bot.send_message(OWNER_ID, text)
    except Exception:
        log.exception("Could not notify owner")


def attach_monitor(client: TelegramClient, account_id: int) -> None:
    @client.on(events.ChatAction)
    async def membership_change(event):
        if not monitoring_enabled or not event.is_group:
            return
        try:
            if event.user_joined or event.user_added:
                kind = "member_joined"
                details = "A member joined or was added."
            elif event.user_left:
                kind = "member_left"
                details = "A member left."
            elif event.user_kicked:
                kind = "member_removed"
                details = "A member was removed or banned."
            elif event.new_title:
                kind = "group_title_changed"
                details = f"Group title changed to: {event.new_title}"
            elif event.new_photo:
                kind = "group_photo_changed"
                details = "Group photo changed."
            else:
                return

            actor_id = int(event.user_id or 0)
            await log_event(account_id, int(event.chat_id or 0), actor_id, kind, details)
            await notify_owner(
                "📡 <b>Group activity</b>\n"
                f"Account ID: <code>{account_id}</code>\n"
                f"Group ID: <code>{event.chat_id}</code>\n"
                f"Event: <b>{kind}</b>\n{details}"
            )
        except Exception:
            log.exception("Membership event handler failed")


async def load_saved_accounts() -> None:
    rows = await account_rows()
    async with await db() as conn:
        cur = await conn.execute(
            "SELECT id,telegram_id,session_enc FROM accounts ORDER BY id"
        )
        stored = await cur.fetchall()

    for row in stored:
        try:
            session_string = cipher.decrypt(row["session_enc"].encode()).decode()
            client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                log.warning("Stored account %s is no longer authorized", row["id"])
                await client.disconnect()
                continue
            clients[int(row["id"])] = client
            attach_monitor(client, int(row["id"]))
            log.info("Connected saved Telegram account %s", row["telegram_id"])
        except (InvalidToken, Exception):
            log.exception("Could not restore account row %s", row["id"])


async def reconnect_loop() -> None:
    while True:
        await asyncio.sleep(20)
        for account_id, client in list(clients.items()):
            try:
                if not client.is_connected():
                    await client.connect()
                    if not await client.is_user_authorized():
                        log.warning("Account %s needs a fresh QR login", account_id)
            except Exception:
                log.exception("Reconnect failed for account %s", account_id)


def qr_image(url: str) -> BufferedInputFile:
    image = qrcode.make(url)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return BufferedInputFile(stream.getvalue(), filename="adder-login-qr.png")


@dp.message(CommandStart(), F.from_user.id == OWNER_ID)
async def start(message: Message):
    rows = await account_rows()
    groups = await count_groups()
    mode = "ON" if monitoring_enabled else "OFF"
    await message.answer(
        "🧩 <b>ADDER CONTROL PANEL</b>\n\n"
        f"👤 Connected accounts: <b>{len(rows)}</b>\n"
        f"👥 Visible groups: <b>{groups}</b>\n"
        f"📡 Monitoring: <b>{mode}</b>\n\n"
        "<b>Commands</b>\n"
        "/login — connect account with QR\n"
        "/accounts — connected accounts\n"
        "/groups — list groups\n"
        "/count — account count\n"
        "/status — system status\n"
        "/on or /off — monitoring toggle\n"
        "/logout ID — revoke and remove account session",
        parse_mode="HTML",
    )


@dp.message(Command("login"), F.from_user.id == OWNER_ID)
async def login(message: Message, state: FSMContext):
    if pending_logins:
        await message.answer("A QR login is already in progress. Finish it first.")
        return

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    try:
        await client.connect()
        qr = await client.qr_login()
        pending_logins[OWNER_ID] = client
        await message.answer_photo(
            photo=qr_image(qr.url),
            caption=(
                "Scan this QR from Telegram → Settings → Devices → Link Desktop Device.\n"
                "Keep this private. QR login expires shortly."
            ),
        )
        try:
            user = await qr.wait(timeout=120)
        except SessionPasswordNeededError:
            await state.set_state(LoginFlow.waiting_for_2fa)
            await message.answer(
                "QR scanned. This account has two-step verification enabled. "
                "Send its 2FA password here; the message will be deleted after processing."
            )
            return

        account_id = await save_account(user, client.session.save())
        clients[account_id] = client
        attach_monitor(client, account_id)
        pending_logins.pop(OWNER_ID, None)
        await state.clear()
        await message.answer(
            f"✅ Account connected.\nAccount ID: <code>{account_id}</code>\n"
            f"Name: {user.first_name}\nTelegram ID: <code>{user.id}</code>",
            parse_mode="HTML",
        )
    except asyncio.TimeoutError:
        await message.answer("QR login expired. Run /login to generate a fresh QR.")
        pending_logins.pop(OWNER_ID, None)
        await client.disconnect()
    except Exception as exc:
        log.exception("QR login failed")
        pending_logins.pop(OWNER_ID, None)
        await client.disconnect()
        await message.answer(f"Login failed: {type(exc).__name__}. Try /login again.")


@dp.message(LoginFlow.waiting_for_2fa, F.from_user.id == OWNER_ID)
async def finish_2fa(message: Message, state: FSMContext):
    client = pending_logins.get(OWNER_ID)
    password = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not client or not password:
        await state.clear()
        await message.answer("Login expired. Run /login again.")
        return
    try:
        await client.sign_in(password=password)
        user = await client.get_me()
        account_id = await save_account(user, client.session.save())
        clients[account_id] = client
        attach_monitor(client, account_id)
        pending_logins.pop(OWNER_ID, None)
        await state.clear()
        await message.answer(
            f"✅ 2FA verified. Account connected as {user.first_name}. "
            f"Account ID: <code>{account_id}</code>",
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("2FA login failed")
        pending_logins.pop(OWNER_ID, None)
        await client.disconnect()
        await state.clear()
        await message.answer(f"2FA login failed: {type(exc).__name__}. Run /login again.")


@dp.message(Command("accounts"), F.from_user.id == OWNER_ID)
async def accounts(message: Message):
    rows = await account_rows()
    if not rows:
        await message.answer("No accounts connected. Use /login.")
        return
    lines = ["<b>Connected accounts</b>"]
    for row in rows:
        status = "🟢 online" if int(row["id"]) in clients and clients[int(row["id"])].is_connected() else "🔴 offline"
        username = f" (@{row['username']})" if row["username"] else ""
        lines.append(
            f"\n<b>ID {row['id']}</b> — {row['first_name']}{username}\n"
            f"Telegram ID: <code>{row['telegram_id']}</code> · {status}"
        )
    await message.answer("\n".join(lines), parse_mode="HTML")


async def collect_groups() -> list[str]:
    found: dict[int, str] = {}
    for account_id, client in list(clients.items()):
        if not client.is_connected():
            continue
        try:
            async for dialog in client.iter_dialogs(limit=300):
                entity = dialog.entity
                if getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False) is False and getattr(entity, "id", None):
                    if getattr(entity, "title", None):
                        found[int(entity.id)] = f"{entity.title} (chat {entity.id}; account {account_id})"
        except Exception:
            log.exception("Could not list groups for account %s", account_id)
    return list(found.values())


async def count_groups() -> int:
    return len(await collect_groups())


@dp.message(Command("groups"), F.from_user.id == OWNER_ID)
async def groups(message: Message):
    items = await collect_groups()
    if not items:
        await message.answer("No groups found, or no connected account is online.")
        return
    await message.answer(
        "<b>Groups visible to connected accounts</b>\n\n" +
        "\n".join(f"• {item}" for item in items[:80]),
        parse_mode="HTML",
    )


@dp.message(Command("count"), F.from_user.id == OWNER_ID)
async def count(message: Message):
    rows = await account_rows()
    await message.answer(f"Connected accounts: <b>{len(rows)}</b>", parse_mode="HTML")


@dp.message(Command("status"), F.from_user.id == OWNER_ID)
async def status(message: Message):
    rows = await account_rows()
    online = sum(1 for c in clients.values() if c.is_connected())
    await message.answer(
        "🧩 <b>ADDER STATUS</b>\n"
        f"Saved accounts: {len(rows)}\n"
        f"Online accounts: {online}\n"
        f"Monitored groups (visible): {await count_groups()}\n"
        f"Monitoring: {'ON' if monitoring_enabled else 'OFF'}\n"
        f"Pending QR login: {'yes' if pending_logins else 'no'}",
        parse_mode="HTML",
    )


@dp.message(Command("on"), F.from_user.id == OWNER_ID)
async def turn_on(message: Message):
    global monitoring_enabled
    monitoring_enabled = True
    await set_setting("monitoring", "1")
    await message.answer("🟢 Monitoring is ON.")


@dp.message(Command("off"), F.from_user.id == OWNER_ID)
async def turn_off(message: Message):
    global monitoring_enabled
    monitoring_enabled = False
    await set_setting("monitoring", "0")
    await message.answer("⚪ Monitoring is OFF.")


@dp.message(Command("logout"), F.from_user.id == OWNER_ID)
async def logout(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Usage: /logout ACCOUNT_ID")
        return
    account_id = int(parts[1])
    client = clients.pop(account_id, None)
    if client:
        try:
            await client.log_out()
        except Exception:
            await client.disconnect()
    async with await db() as conn:
        await conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        await conn.commit()
    await message.answer(f"Account {account_id} removed from Adder.")


@dp.message(F.from_user.id != OWNER_ID)
async def deny_non_owner(message: Message):
    await message.answer("This control bot is private.")


async def main():
    global monitoring_enabled
    await init_db()
    monitoring_enabled = await setting("monitoring", "1") == "1"
    await load_saved_accounts()
    reconnect_task = asyncio.create_task(reconnect_loop())
    try:
        log.info("Adder control bot starting")
        await dp.start_polling(bot)
    finally:
        reconnect_task.cancel()
        for client in list(clients.values()) + list(pending_logins.values()):
            try:
                await client.disconnect()
            except Exception:
                pass
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
