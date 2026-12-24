import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "pinmanager.sqlite3")
DEFAULT_LB_SECONDS = 24 * 60 * 60
MAX_DURATION = 30 * 24 * 60 * 60
MIN_DURATION = 60

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pinmanager")

bot = Bot(TOKEN)
dp = Dispatcher()
chat_locks: dict[int, asyncio.Lock] = {}


def lock_for(chat_id: int) -> asyncio.Lock:
    return chat_locks.setdefault(chat_id, asyncio.Lock())


def parse_duration(raw: str) -> int | None:
    """Accept 1m, 1min, 30m, 1h, 1d, and combined values such as 1d7h."""
    raw = raw.lower().strip()
    matches = list(re.finditer(r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes)", raw))
    if not matches:
        return None
    if "".join(m.group(0) for m in matches).replace(" ", "") != raw.replace(" ", ""):
        return None
    total = 0
    for m in matches:
        n = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("d"):
            total += n * 86400
        elif unit.startswith("h"):
            total += n * 3600
        else:
            total += n * 60
    return total if MIN_DURATION <= total <= MAX_DURATION else None


def pretty_duration(seconds: int) -> str:
    parts = []
    for size, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{suffix}")
    return " ".join(parts) or "0m"


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS groups (
            chat_id INTEGER PRIMARY KEY,
            pin_enabled INTEGER NOT NULL DEFAULT 0,
            pin_duration INTEGER NOT NULL DEFAULT 3600,
            pin_once INTEGER NOT NULL DEFAULT 0,
            active_message_id INTEGER,
            active_until REAL,
            lb_window INTEGER NOT NULL DEFAULT 86400,
            auto_delete_seconds INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS star_events (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT NOT NULL,
            stars INTEGER NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY(chat_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_star_events_time ON star_events(chat_id, created_at);
        CREATE TABLE IF NOT EXISTS lb_jobs (
            chat_id INTEGER NOT NULL,
            mode TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            next_run REAL NOT NULL,
            message_id INTEGER,
            PRIMARY KEY(chat_id, mode)
        );
        """)
        # Safe migration for databases created by an earlier version.
        cur = await db.execute("PRAGMA table_info(groups)")
        columns = {row[1] for row in await cur.fetchall()}
        if "pin_once" not in columns:
            await db.execute("ALTER TABLE groups ADD COLUMN pin_once INTEGER NOT NULL DEFAULT 0")
        await db.commit()


async def ensure_group(chat_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO groups(chat_id) VALUES(?)", (chat_id,))
        await db.commit()


async def is_group_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    except Exception:
        return False


async def bot_can_pin(chat_id: int) -> bool:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        return (
            member.status == ChatMemberStatus.CREATOR
            or (member.status == ChatMemberStatus.ADMINISTRATOR and bool(member.can_pin_messages))
        )
    except Exception:
        return False


async def admin_only(message: Message) -> bool:
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply("Use this command in a group.")
        return False
    if not await is_group_admin(message):
        await message.reply("This command is for group admins only.")
        return False
    return True


async def save_star_event(message: Message):
    stars = message.paid_star_count or 0
    if stars <= 0 or not message.from_user:
        return
    user = message.from_user
    display = " ".join(x for x in [user.first_name, user.last_name] if x).strip() or str(user.id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT OR IGNORE INTO star_events
            (chat_id, message_id, user_id, username, display_name, stars, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (message.chat.id, message.message_id, user.id, user.username, display, stars, time.time()))
        await db.commit()


async def leaderboard_text(chat_id: int, window: int = DEFAULT_LB_SECONDS) -> str:
    cutoff = time.time() - window
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            SELECT user_id, username, display_name, SUM(stars) AS total
            FROM star_events
            WHERE chat_id = ? AND created_at >= ?
            GROUP BY user_id
            ORDER BY total DESC, user_id ASC
            LIMIT 5
        """, (chat_id, cutoff))
        rows = await cur.fetchall()

    title = f"⭐ <b>Top Spenders</b> ⭐"
    if not rows:
        return f"{title}\n\nNo paid-message Stars recorded in the last {pretty_duration(window)}."
    lines = [title, ""]
    for index, (user_id, username, display, total) in enumerate(rows, 1):
        label = f"@{username}" if username else display
        crown = " 👑" if index == 1 else ""
        lines.append(f"{index}. {label} — {total}{crown}")
    lines += ["", f"• Top paid-message Stars senders over the last {pretty_duration(window)}."]
    return "\n".join(lines)


async def set_pin_state(chat_id: int, enabled: bool, duration: int | None = None, once: bool = False):
    await ensure_group(chat_id)
    async with aiosqlite.connect(DB_PATH) as db:
        if duration is None:
            await db.execute(
                "UPDATE groups SET pin_enabled=?, pin_once=? WHERE chat_id=?",
                (int(enabled), int(once), chat_id),
            )
        else:
            await db.execute(
                "UPDATE groups SET pin_enabled=?, pin_duration=?, pin_once=? WHERE chat_id=?",
                (int(enabled), duration, int(once), chat_id),
            )
        await db.commit()


@dp.message(Command("start", "help"))
async def help_command(message: Message):
    await message.answer(
        "<b>PinManager commands</b>\n\n"
        "<b>Automatic pin</b>\n"
        "/pin 1h — pin each next regular-user message for this duration, continuously\n"
        "/autopin — enable one-time pin for 1 hour\n"
        "/stoppin — stop pinning and unpin the active message\n"
        "/pinsettings — show this group's pin settings\n\n"
        "<b>Stars leaderboard</b>\n"
        "/leader [24h] or /lb [24h] — show top 5\n"
        "/lbupdate 1h — edit one leaderboard post every hour\n"
        "/autolbsend 2h — send a new leaderboard every 2 hours\n"
        "/autolb — toggle 24-hour auto-send\n"
        "/stoplb — stop leaderboard schedules\n\n"
        "Pin and schedule commands are group-admin only. The bot must be an admin with pin permission."
    )


@dp.message(Command("pin"))
async def pin_command(message: Message):
    if not await admin_only(message):
        return
    args = (message.text or "").split(maxsplit=1)
    if len(args) != 2:
        await message.reply("Usage: /pin 1m to 30d (example: /pin 1h)")
        return
    seconds = parse_duration(args[1])
    if seconds is None:
        await message.reply("Invalid duration. Use 1m to 30d, for example /pin 30m or /pin 1h.")
        return
    if not await bot_can_pin(message.chat.id):
        await message.reply("Please make me an admin and enable the permission to pin messages.")
        return
    await set_pin_state(message.chat.id, True, seconds, once=False)
    await message.answer(
        f"Next ad will be pinned for {pretty_duration(seconds)}\n"
        "(ℹ️ Except Admins) 📌"
    )


@dp.message(Command("autopin"))
async def autopin_command(message: Message):
    if not await admin_only(message):
        return
    if not await bot_can_pin(message.chat.id):
        await message.reply("Please make me an admin and enable the permission to pin messages.")
        return
    await set_pin_state(message.chat.id, True, 3600, once=True)
    await message.answer("One-time auto-pin enabled. The next regular-user message will be pinned for 1 hour. 📌")


@dp.message(Command("stoppin"))
async def stoppin_command(message: Message):
    if not await admin_only(message):
        return
    await set_pin_state(message.chat.id, False)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT active_message_id FROM groups WHERE chat_id=?", (message.chat.id,))
        row = await cur.fetchone()
        await db.execute(
            "UPDATE groups SET active_message_id=NULL, active_until=NULL WHERE chat_id=?",
            (message.chat.id,),
        )
        await db.commit()
    if row and row[0]:
        try:
            await bot.unpin_chat_message(message.chat.id, row[0])
        except TelegramBadRequest:
            pass
    await message.answer("Automatic pinning stopped. 📌")


@dp.message(Command("pinsettings"))
async def pinsettings_command(message: Message):
    if not await admin_only(message):
        return
    await ensure_group(message.chat.id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT pin_enabled, pin_duration, active_message_id, auto_delete_seconds, pin_once FROM groups WHERE chat_id=?",
            (message.chat.id,),
        )
        enabled, duration, active_id, auto_delete, once = await cur.fetchone()
    await message.answer(
        "<b>Pin settings</b>\n"
        f"Status: {'ON' if enabled else 'OFF'}\n"
        f"Pin duration: {pretty_duration(duration)}\n"
        f"Active pinned message: {'yes' if active_id else 'no'}\n"
        f"Auto-delete: {'off' if not auto_delete else pretty_duration(auto_delete)}\n\n"
        "Use /pin 1h to start continuous pinning or /stoppin to stop."
    )


@dp.message(Command("leader", "lb", "leaderboard"))
async def leader_command(message: Message):
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply("Use this command in a group.")
        return
    args = (message.text or "").split(maxsplit=1)
    window = DEFAULT_LB_SECONDS
    if len(args) == 2:
        parsed = parse_duration(args[1])
        if parsed is None:
            await message.reply("Usage: /leader or /leader 1d7h (maximum 30d).")
            return
        window = parsed
    await message.answer(await leaderboard_text(message.chat.id, window), parse_mode="HTML")


async def create_job(chat_id: int, mode: str, interval: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO lb_jobs(chat_id, mode, interval_seconds, next_run, message_id)
               VALUES(?, ?, ?, ?, NULL)
               ON CONFLICT(chat_id, mode) DO UPDATE SET
               interval_seconds=excluded.interval_seconds, next_run=excluded.next_run, message_id=NULL""",
            (chat_id, mode, interval, time.time() + interval),
        )
        await db.commit()


@dp.message(Command("lbupdate"))
async def lbupdate_command(message: Message):
    if not await admin_only(message):
        return
    args = (message.text or "").split(maxsplit=1)
    interval = parse_duration(args[1]) if len(args) == 2 else None
    if interval is None:
        await message.reply("Usage: /lbupdate 1h (minimum 1m, maximum 30d).")
        return
    await create_job(message.chat.id, "edit", interval)
    await message.answer(f"Leaderboard will be refreshed in the same message every {pretty_duration(interval)}.")
    posted = await message.answer(await leaderboard_text(message.chat.id), parse_mode="HTML")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE lb_jobs SET message_id=? WHERE chat_id=? AND mode='edit'",
                         (posted.message_id, message.chat.id))
        await db.commit()


@dp.message(Command("autolbsend"))
async def autolbsend_command(message: Message):
    if not await admin_only(message):
        return
    args = (message.text or "").split(maxsplit=1)
    interval = parse_duration(args[1]) if len(args) == 2 else None
    if interval is None:
        await message.reply("Usage: /autolbsend 2h (minimum 1m, maximum 30d).")
        return
    await create_job(message.chat.id, "send", interval)
    await message.answer(f"A new leaderboard will be posted every {pretty_duration(interval)}.")


@dp.message(Command("autolb"))
async def autolb_command(message: Message):
    if not await admin_only(message):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM lb_jobs WHERE chat_id=? AND mode='legacy'", (message.chat.id,))
        exists = await cur.fetchone()
        if exists:
            await db.execute("DELETE FROM lb_jobs WHERE chat_id=? AND mode='legacy'", (message.chat.id,))
            state = "OFF"
        else:
            await db.execute(
                "INSERT INTO lb_jobs(chat_id, mode, interval_seconds, next_run) VALUES(?, 'legacy', ?, ?)",
                (message.chat.id, DEFAULT_LB_SECONDS, time.time() + DEFAULT_LB_SECONDS),
            )
            state = "ON"
        await db.commit()
    await message.answer(f"Legacy 24-hour auto-send: {state}.")


@dp.message(Command("stoplb"))
async def stoplb_command(message: Message):
    if not await admin_only(message):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM lb_jobs WHERE chat_id=?", (message.chat.id,))
        await db.commit()
    await message.answer("All automatic leaderboard schedules stopped.")


async def handle_regular_message(message: Message):
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP) or not message.from_user:
        return
    if message.from_user.is_bot:
        return

    await save_star_event(message)
    await ensure_group(message.chat.id)

    # Admins' messages are intentionally excluded from the pin queue.
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            return
    except Exception:
        return

    async with lock_for(message.chat.id):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT pin_enabled, pin_duration, active_message_id, pin_once FROM groups WHERE chat_id=?",
                (message.chat.id,),
            )
            row = await cur.fetchone()
        if not row or not row[0] or row[2]:
            return
        duration = row[1]
        one_time = bool(row[3])
        try:
            await bot.pin_chat_message(message.chat.id, message.message_id, disable_notification=True)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            log.warning("Pin failed in %s: %s", message.chat.id, exc)
            await message.answer("I couldn't pin that message. Please check my pin permission.")
            return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE groups SET active_message_id=?, active_until=?, "
                "pin_enabled=CASE WHEN pin_once=1 THEN 0 ELSE pin_enabled END, "
                "pin_once=0 WHERE chat_id=?",
                (message.message_id, time.time() + duration, message.chat.id),
            )
            await db.commit()

        # /autopin disables the queue after this first eligible message.
        await message.answer(f"📌 Pinned for {pretty_duration(duration)}.")


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def all_group_messages(message: Message):
    if message.text and message.text.startswith("/"):
        return
    await handle_regular_message(message)


async def expiry_worker():
    while True:
        try:
            now = time.time()
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute(
                    "SELECT chat_id, active_message_id FROM groups "
                    "WHERE active_message_id IS NOT NULL AND active_until <= ?", (now,)
                )
                expired = await cur.fetchall()
            for chat_id, message_id in expired:
                async with lock_for(chat_id):
                    try:
                        await bot.unpin_chat_message(chat_id, message_id)
                    except TelegramBadRequest as exc:
                        log.info("Unpin skipped for %s/%s: %s", chat_id, message_id, exc)
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute(
                            "UPDATE groups SET active_message_id=NULL, active_until=NULL WHERE chat_id=? AND active_message_id=?",
                            (chat_id, message_id),
                        )
                        await db.commit()
                    async with aiosqlite.connect(DB_PATH) as db:
                        cur = await db.execute("SELECT pin_enabled, pin_duration FROM groups WHERE chat_id=?", (chat_id,))
                        state = await cur.fetchone()
                    if state and state[0]:
                        await bot.send_message(
                            chat_id,
                            f"Next ad will be pinned for {pretty_duration(state[1])}\n(ℹ️ Except Admins) 📌"
                        )
            await asyncio.sleep(5)
        except Exception:
            log.exception("Expiry worker error")
            await asyncio.sleep(5)


async def leaderboard_worker():
    while True:
        try:
            now = time.time()
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT chat_id, mode, interval_seconds, next_run, message_id FROM lb_jobs WHERE next_run <= ?", (now,))
                due = await cur.fetchall()
            for chat_id, mode, interval, next_run, message_id in due:
                body = await leaderboard_text(chat_id)
                try:
                    if mode == "edit" and message_id:
                        await bot.edit_message_text(body, chat_id=chat_id, message_id=message_id, parse_mode="HTML")
                    else:
                        posted = await bot.send_message(chat_id, body, parse_mode="HTML")
                        if mode == "edit":
                            message_id = posted.message_id
                except TelegramBadRequest as exc:
                    log.info("Leaderboard job %s in %s: %s", mode, chat_id, exc)
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute(
                        "UPDATE lb_jobs SET next_run=?, message_id=? WHERE chat_id=? AND mode=?",
                        (time.time() + interval, message_id, chat_id, mode),
                    )
                    await db.commit()
            await asyncio.sleep(5)
        except Exception:
            log.exception("Leaderboard worker error")
            await asyncio.sleep(5)


async def main():
    if not TOKEN:
        raise RuntimeError("Set BOT_TOKEN in your .env file.")
    await init_db()
    asyncio.create_task(expiry_worker())
    asyncio.create_task(leaderboard_worker())
    log.info("PinManager started")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
