import asyncio
import logging
import os
import re
import time
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN", "").strip()

DEFAULT_LB_SECONDS = 24 * 60 * 60
MAX_DURATION = 30 * 24 * 60 * 60
MIN_DURATION = 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("pinmanager")

bot = Bot(TOKEN)
dp = Dispatcher()

# In-memory storage: no SQLite or /data directory required.
groups = {}
star_events = []
lb_jobs = {}
chat_locks = {}


def lock_for(chat_id: int) -> asyncio.Lock:
    return chat_locks.setdefault(chat_id, asyncio.Lock())


def default_group():
    return {
        "pin_enabled": 0,
        "pin_duration": 3600,
        "pin_once": 0,
        "active_message_id": None,
        "active_until": None,
        "lb_window": DEFAULT_LB_SECONDS,
        "auto_delete_seconds": 0,
    }


def ensure_group(chat_id: int):
    if chat_id not in groups:
        groups[chat_id] = default_group()


def parse_duration(raw: str) -> int | None:
    """Accept 1m, 1min, 30m, 1h, 1d and combined values such as 1d7h."""
    raw = raw.lower().strip()
    matches = list(re.finditer(
        r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes)",
        raw
    ))
    if not matches:
        return None
    if "".join(m.group(0) for m in matches).replace(" ", "") != raw.replace(" ", ""):
        return None

    total = 0
    for match in matches:
        number = int(match.group(1))
        unit = match.group(2)
        if unit.startswith("d"):
            total += number * 86400
        elif unit.startswith("h"):
            total += number * 3600
        else:
            total += number * 60

    return total if MIN_DURATION <= total <= MAX_DURATION else None


def pretty_duration(seconds: int) -> str:
    parts = []
    for size, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{suffix}")
    return " ".join(parts) or "0m"


async def is_group_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR
        )
    except Exception:
        return False


async def bot_can_pin(chat_id: int) -> bool:
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        return (
            member.status == ChatMemberStatus.CREATOR
            or (
                member.status == ChatMemberStatus.ADMINISTRATOR
                and bool(member.can_pin_messages)
            )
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
    display = " ".join(
        part for part in (user.first_name, user.last_name) if part
    ).strip() or str(user.id)

    # Avoid duplicate records for the same chat/message.
    if any(
        event["chat_id"] == message.chat.id
        and event["message_id"] == message.message_id
        for event in star_events
    ):
        return

    star_events.append({
        "chat_id": message.chat.id,
        "message_id": message.message_id,
        "user_id": user.id,
        "username": user.username,
        "display_name": display,
        "stars": stars,
        "created_at": time.time(),
    })

    cutoff = time.time() - MAX_DURATION
    star_events[:] = [
        event for event in star_events
        if event["created_at"] >= cutoff
    ]


async def leaderboard_text(
    chat_id: int,
    window: int = DEFAULT_LB_SECONDS
) -> str:
    cutoff = time.time() - window
    totals = {}

    for event in star_events:
        if event["chat_id"] != chat_id or event["created_at"] < cutoff:
            continue

        user_id = event["user_id"]
        if user_id not in totals:
            totals[user_id] = {
                "username": event["username"],
                "display_name": event["display_name"],
                "total": 0,
            }
        totals[user_id]["total"] += event["stars"]

    rows = sorted(
        totals.items(),
        key=lambda item: (-item[1]["total"], item[0])
    )[:5]

    title = "⭐ <b>Top Spenders</b> ⭐"
    if not rows:
        return (
            f"{title}\n\n"
            f"No paid-message Stars recorded in the last "
            f"{pretty_duration(window)}."
        )

    lines = [title, ""]
    for index, (user_id, data) in enumerate(rows, 1):
        username = data["username"]
        display = data["display_name"]
        label = f"@{escape(username)}" if username else escape(display)
        crown = " 👑" if index == 1 else ""
        lines.append(f"{index}. {label} — {data['total']}{crown}")

    lines += [
        "",
        f"• Top paid-message Stars senders over the last "
        f"{pretty_duration(window)}."
    ]
    return "\n".join(lines)


async def set_pin_state(
    chat_id: int,
    enabled: bool,
    duration: int | None = None,
    once: bool = False
):
    ensure_group(chat_id)
    state = groups[chat_id]
    state["pin_enabled"] = int(enabled)
    state["pin_once"] = int(once)
    if duration is not None:
        state["pin_duration"] = duration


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
        "Pin and schedule commands are group-admin only. "
        "The bot must be an admin with pin permission."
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
        await message.reply(
            "Invalid duration. Use 1m to 30d, "
            "for example /pin 30m or /pin 1h."
        )
        return

    if not await bot_can_pin(message.chat.id):
        await message.reply(
            "Please make me an admin and enable the permission to pin messages."
        )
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
        await message.reply(
            "Please make me an admin and enable the permission to pin messages."
        )
        return

    await set_pin_state(message.chat.id, True, 3600, once=True)
    await message.answer(
        "One-time auto-pin enabled. "
        "The next regular-user message will be pinned for 1 hour. 📌"
    )


@dp.message(Command("stoppin"))
async def stoppin_command(message: Message):
    if not await admin_only(message):
        return

    chat_id = message.chat.id
    ensure_group(chat_id)
    state = groups[chat_id]
    state["pin_enabled"] = 0
    state["pin_once"] = 0

    active_id = state["active_message_id"]
    state["active_message_id"] = None
    state["active_until"] = None

    if active_id:
        try:
            await bot.unpin_chat_message(chat_id, active_id)
        except TelegramBadRequest:
            pass

    await message.answer("Automatic pinning stopped. 📌")


@dp.message(Command("pinsettings"))
async def pinsettings_command(message: Message):
    if not await admin_only(message):
        return

    ensure_group(message.chat.id)
    state = groups[message.chat.id]
    enabled = state["pin_enabled"]
    duration = state["pin_duration"]
    active_id = state["active_message_id"]
    auto_delete = state["auto_delete_seconds"]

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
            await message.reply(
                "Usage: /leader or /leader 1d7h (maximum 30d)."
            )
            return
        window = parsed

    await message.answer(
        await leaderboard_text(message.chat.id, window),
        parse_mode="HTML"
    )


async def create_job(chat_id: int, mode: str, interval: int):
    lb_jobs[(chat_id, mode)] = {
        "interval_seconds": interval,
        "next_run": time.time() + interval,
        "message_id": None,
    }


@dp.message(Command("lbupdate"))
async def lbupdate_command(message: Message):
    if not await admin_only(message):
        return

    args = (message.text or "").split(maxsplit=1)
    interval = parse_duration(args[1]) if len(args) == 2 else None
    if interval is None:
        await message.reply(
            "Usage: /lbupdate 1h (minimum 1m, maximum 30d)."
        )
        return

    chat_id = message.chat.id
    await create_job(chat_id, "edit", interval)
    await message.answer(
        f"Leaderboard will be refreshed in the same message every "
        f"{pretty_duration(interval)}."
    )

    posted = await message.answer(
        await leaderboard_text(chat_id),
        parse_mode="HTML"
    )
    job = lb_jobs.get((chat_id, "edit"))
    if job:
        job["message_id"] = posted.message_id


@dp.message(Command("autolbsend"))
async def autolbsend_command(message: Message):
    if not await admin_only(message):
        return

    args = (message.text or "").split(maxsplit=1)
    interval = parse_duration(args[1]) if len(args) == 2 else None
    if interval is None:
        await message.reply(
            "Usage: /autolbsend 2h (minimum 1m, maximum 30d)."
        )
        return

    await create_job(message.chat.id, "send", interval)
    await message.answer(
        f"A new leaderboard will be posted every {pretty_duration(interval)}."
    )


@dp.message(Command("autolb"))
async def autolb_command(message: Message):
    if not await admin_only(message):
        return

    key = (message.chat.id, "legacy")
    if key in lb_jobs:
        del lb_jobs[key]
        state = "OFF"
    else:
        lb_jobs[key] = {
            "interval_seconds": DEFAULT_LB_SECONDS,
            "next_run": time.time() + DEFAULT_LB_SECONDS,
            "message_id": None,
        }
        state = "ON"

    await message.answer(f"Legacy 24-hour auto-send: {state}.")


@dp.message(Command("stoplb"))
async def stoplb_command(message: Message):
    if not await admin_only(message):
        return

    chat_id = message.chat.id
    for key in list(lb_jobs):
        if key[0] == chat_id:
            del lb_jobs[key]

    await message.answer("All automatic leaderboard schedules stopped.")


async def handle_regular_message(message: Message):
    if (
        message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP)
        or not message.from_user
        or message.from_user.is_bot
    ):
        return

    await save_star_event(message)
    chat_id = message.chat.id
    ensure_group(chat_id)

    # Admins' messages are intentionally excluded from the pin queue.
    try:
        member = await bot.get_chat_member(chat_id, message.from_user.id)
        if member.status in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR
        ):
            return
    except Exception:
        return

    async with lock_for(chat_id):
        state = groups[chat_id]
        if not state["pin_enabled"] or state["active_message_id"]:
            return

        duration = state["pin_duration"]
        one_time = bool(state["pin_once"])

        try:
            await bot.pin_chat_message(
                chat_id,
                message.message_id,
                disable_notification=True
            )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            log.warning("Pin failed in %s: %s", chat_id, exc)
            await message.answer(
                "I couldn't pin that message. Please check my pin permission."
            )
            return

        state["active_message_id"] = message.message_id
        state["active_until"] = time.time() + duration

        if one_time:
            state["pin_enabled"] = 0
        state["pin_once"] = 0

        await message.answer(
            f"📌 Pinned for {pretty_duration(duration)}."
        )


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def all_group_messages(message: Message):
    if message.text and message.text.startswith("/"):
        return
    await handle_regular_message(message)


async def expiry_worker():
    while True:
        try:
            now = time.time()
            expired = []

            for chat_id, state in list(groups.items()):
                active_id = state["active_message_id"]
                active_until = state["active_until"]
                if (
                    active_id is not None
                    and active_until is not None
                    and active_until <= now
                ):
                    expired.append((chat_id, active_id))

            for chat_id, message_id in expired:
                async with lock_for(chat_id):
                    state = groups.get(chat_id)
                    if not state or state["active_message_id"] != message_id:
                        continue

                    try:
                        await bot.unpin_chat_message(chat_id, message_id)
                    except TelegramBadRequest as exc:
                        log.info(
                            "Unpin skipped for %s/%s: %s",
                            chat_id, message_id, exc
                        )

                    state["active_message_id"] = None
                    state["active_until"] = None

                    if state["pin_enabled"]:
                        await bot.send_message(
                            chat_id,
                            f"Next ad will be pinned for "
                            f"{pretty_duration(state['pin_duration'])}\n"
                            "(ℹ️ Except Admins) 📌"
                        )

            await asyncio.sleep(5)
        except Exception:
            log.exception("Expiry worker error")
            await asyncio.sleep(5)


async def leaderboard_worker():
    while True:
        try:
            now = time.time()
            due = [
                (key, job.copy())
                for key, job in list(lb_jobs.items())
                if job["next_run"] <= now
            ]

            for (chat_id, mode), job in due:
                interval = job["interval_seconds"]
                message_id = job["message_id"]
                body = await leaderboard_text(chat_id)

                try:
                    if mode == "edit" and message_id:
                        await bot.edit_message_text(
                            body,
                            chat_id=chat_id,
                            message_id=message_id,
                            parse_mode="HTML"
                        )
                    else:
                        posted = await bot.send_message(
                            chat_id, body, parse_mode="HTML"
                        )
                        if mode == "edit":
                            message_id = posted.message_id
                except TelegramBadRequest as exc:
                    log.info(
                        "Leaderboard job %s in %s: %s",
                        mode, chat_id, exc
                    )

                current_job = lb_jobs.get((chat_id, mode))
                if current_job:
                    current_job["next_run"] = time.time() + interval
                    current_job["message_id"] = message_id

            await asyncio.sleep(5)
        except Exception:
            log.exception("Leaderboard worker error")
            await asyncio.sleep(5)


async def main():
    if not TOKEN:
        raise RuntimeError("Set BOT_TOKEN in your .env file.")

    asyncio.create_task(expiry_worker())
    asyncio.create_task(leaderboard_worker())

    log.info("PinManager started without SQLite")
    await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types()
    )


if __name__ == "__main__":
    asyncio.run(main())
