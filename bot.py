import asyncio
import logging
import os
import re
import time
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN in your environment or .env file.")

DEFAULT_LB_SECONDS = 86400
MAX_DURATION = 30 * 86400
MIN_DURATION = 60
ADMIN_CACHE_SECONDS = 60
WORKER_INTERVAL = 2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pinmanager")

bot = Bot(TOKEN)
dp = Dispatcher()

# In-memory only: settings, Stars history and schedules reset after a restart.
groups = {}
star_events = []
seen_star_events = set()
lb_jobs = {}
chat_locks = {}
admin_cache = {}
background_tasks = set()
bot_id = None


def lock_for(chat_id: int) -> asyncio.Lock:
    return chat_locks.setdefault(chat_id, asyncio.Lock())


def ensure_group(chat_id: int):
    if chat_id not in groups:
        groups[chat_id] = {
            "pin_enabled": 0,
            "pin_duration": 3600,
            "pin_once": 0,
            "active_message_id": None,
            "active_until": None,
            "lb_window": DEFAULT_LB_SECONDS,
            "auto_delete_seconds": 0,
        }
    return groups[chat_id]


def parse_duration(raw: str):
    raw = raw.lower().strip()
    matches = list(re.finditer(
        r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m)", raw
    ))
    if not matches:
        return None
    if "".join(m.group(0) for m in matches).replace(" ", "") != raw.replace(" ", ""):
        return None
    total = 0
    for match in matches:
        n, unit = int(match.group(1)), match.group(2)
        total += n * (86400 if unit.startswith("d") else 3600 if unit.startswith("h") else 60)
    return total if MIN_DURATION <= total <= MAX_DURATION else None


def pretty_duration(seconds: int) -> str:
    parts = []
    for size, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{suffix}")
    return " ".join(parts) or "0m"


def spawn(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)

    def finished(done):
        background_tasks.discard(done)
        if not done.cancelled():
            error = done.exception()
            if error:
                log.error(
                    "Background task failed",
                    exc_info=(type(error), error, error.__traceback__),
                )
    task.add_done_callback(finished)
    return task


async def is_group_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError) as exc:
        log.warning("Admin check failed in %s: %s", message.chat.id, exc)
        return False


async def is_user_admin_cached(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    now = time.monotonic()
    cached = admin_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]

    member = await bot.get_chat_member(chat_id, user_id)
    result = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    admin_cache[key] = (now + ADMIN_CACHE_SECONDS, result)

    if len(admin_cache) > 5000:
        for old_key, value in list(admin_cache.items()):
            if value[0] <= now:
                admin_cache.pop(old_key, None)
    return result


async def bot_can_pin(chat_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, bot_id)
        return member.status == ChatMemberStatus.CREATOR or (
            member.status == ChatMemberStatus.ADMINISTRATOR
            and bool(member.can_pin_messages)
        )
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError) as exc:
        log.warning("Bot permission check failed in %s: %s", chat_id, exc)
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
    key = (message.chat.id, message.message_id)
    if key in seen_star_events:
        return
    seen_star_events.add(key)

    user = message.from_user
    display = " ".join(x for x in (user.first_name, user.last_name) if x).strip() or str(user.id)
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
    if len(star_events) > 10000 or (star_events and star_events[0]["created_at"] < cutoff):
        star_events[:] = [e for e in star_events if e["created_at"] >= cutoff]
        seen_star_events.intersection_update((e["chat_id"], e["message_id"]) for e in star_events)


async def leaderboard_text(chat_id: int, window: int = DEFAULT_LB_SECONDS) -> str:
    cutoff = time.time() - window
    totals = {}
    for event in star_events:
        if event["chat_id"] != chat_id or event["created_at"] < cutoff:
            continue
        uid = event["user_id"]
        if uid not in totals:
            totals[uid] = {
                "username": event["username"],
                "display_name": event["display_name"],
                "total": 0,
            }
        totals[uid]["total"] += event["stars"]

    rows = sorted(totals.items(), key=lambda item: (-item[1]["total"], item[0]))[:5]
    title = "⭐ <b>Top Spenders</b> ⭐"
    if not rows:
        return f"{title}\n\nNo paid-message Stars recorded in the last {pretty_duration(window)}."

    lines = [title, ""]
    for rank, (_, data) in enumerate(rows, 1):
        label = f"@{escape(data['username'])}" if data["username"] else escape(data["display_name"])
        lines.append(f"{rank}. {label} — {data['total']}{' 👑' if rank == 1 else ''}")
    lines.extend(["", f"• Top paid-message Stars senders over the last {pretty_duration(window)}."])
    return "\n".join(lines)


async def set_pin_state(chat_id: int, enabled: bool, duration=None, once=False):
    state = ensure_group(chat_id)
    state["pin_enabled"] = int(enabled)
    state["pin_once"] = int(once)
    if duration is not None:
        state["pin_duration"] = duration


async def expire_pin_if_due(chat_id: int):
    state = groups.get(chat_id)
    if not state:
        return
    message_id, until = state["active_message_id"], state["active_until"]
    if message_id is None or until is None or until > time.time():
        return
    try:
        await bot.unpin_chat_message(chat_id, message_id)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        log.info("Unpin skipped for %s/%s: %s", chat_id, message_id, exc)
    state["active_message_id"] = None
    state["active_until"] = None


async def pin_candidate(message: Message):
    chat_id, user = message.chat.id, message.from_user
    if not user or user.is_bot:
        return
    if not groups.get(chat_id, {}).get("pin_enabled"):
        return

    try:
        if await is_user_admin_cached(chat_id, user.id):
            return
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError) as exc:
        log.warning("Member lookup failed in %s: %s", chat_id, exc)
        return

    async with lock_for(chat_id):
        state = ensure_group(chat_id)
        if not state["pin_enabled"]:
            return
        await expire_pin_if_due(chat_id)
        if state["active_message_id"] is not None:
            return

        duration = state["pin_duration"]
        one_time = bool(state["pin_once"])
        try:
            await bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message.message_id,
                disable_notification=True,
            )
        except TelegramRetryAfter as exc:
            log.warning("Pin rate-limited in %s: %s", chat_id, exc)
            return
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError) as exc:
            log.warning("Pin failed in %s for message %s: %s", chat_id, message.message_id, exc)
            return

        state["active_message_id"] = message.message_id
        state["active_until"] = time.time() + duration
        if one_time:
            state["pin_enabled"] = 0
        state["pin_once"] = 0
        log.info("Pinned message %s in %s for %s", message.message_id, chat_id, pretty_duration(duration))


@dp.message(Command("start", "help"))
async def help_command(message: Message):
    await message.answer(
        "<b>PinManager commands</b>\n\n"
        "<b>Automatic pin</b>\n"
        "/pin 1h — pin the next regular-user message for this duration, then wait for the next\n"
        "/autopin — pin one next regular-user message for 1 hour\n"
        "/stoppin — stop pinning and unpin the active message\n"
        "/pinsettings — show this group's pin settings\n\n"
        "<b>Stars leaderboard</b>\n"
        "/leader [24h] or /lb [24h] — show top 5\n"
        "/lbupdate 1h — edit one leaderboard post every hour\n"
        "/autolbsend 2h — send a new leaderboard every 2 hours\n"
        "/autolb — toggle 24-hour auto-send\n"
        "/stoplb — stop leaderboard schedules\n\n"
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
        await message.reply("Invalid duration. Use 1m to 30d, e.g. /pin 30m or /pin 1h.")
        return
    if not await bot_can_pin(message.chat.id):
        await message.reply("Make me an admin and enable the permission to pin messages.")
        return
    async with lock_for(message.chat.id):
        await set_pin_state(message.chat.id, True, seconds, once=False)
    await message.answer(
        f"Automatic pin enabled for {pretty_duration(seconds)} per message.\n"
        "I'll pin the next regular member's message after the current pin expires."
    )


@dp.message(Command("autopin"))
async def autopin_command(message: Message):
    if not await admin_only(message):
        return
    if not await bot_can_pin(message.chat.id):
        await message.reply("Make me an admin and enable the permission to pin messages.")
        return
    async with lock_for(message.chat.id):
        await set_pin_state(message.chat.id, True, 3600, once=True)
    await message.answer("One-time auto-pin enabled. The next regular member's message will be pinned for 1 hour.")


@dp.message(Command("stoppin"))
async def stoppin_command(message: Message):
    if not await admin_only(message):
        return
    chat_id = message.chat.id
    async with lock_for(chat_id):
        state = ensure_group(chat_id)
        state["pin_enabled"] = state["pin_once"] = 0
        active_id = state["active_message_id"]
        state["active_message_id"] = state["active_until"] = None
        if active_id:
            try:
                await bot.unpin_chat_message(chat_id, active_id)
            except (TelegramBadRequest, TelegramForbiddenError) as exc:
                log.info("Could not unpin %s in %s: %s", active_id, chat_id, exc)
    await message.answer("Automatic pinning stopped.")


@dp.message(Command("pinsettings"))
async def pinsettings_command(message: Message):
    if not await admin_only(message):
        return
    state = ensure_group(message.chat.id)
    await message.answer(
        "<b>Pin settings</b>\n"
        f"Status: {'ON' if state['pin_enabled'] else 'OFF'}\n"
        f"Pin duration: {pretty_duration(state['pin_duration'])}\n"
        f"Active pinned message: {'yes' if state['active_message_id'] else 'no'}\n"
        f"Auto-delete: {'off' if not state['auto_delete_seconds'] else pretty_duration(state['auto_delete_seconds'])}\n\n"
        "Use /pin 1h to start or /stoppin to stop."
    )


@dp.message(Command("leader", "lb", "leaderboard"))
async def leader_command(message: Message):
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply("Use this command in a group.")
        return
    args = (message.text or "").split(maxsplit=1)
    window = DEFAULT_LB_SECONDS
    if len(args) == 2:
        window = parse_duration(args[1])
        if window is None:
            await message.reply("Usage: /leader or /leader 1d7h (maximum 30d).")
            return
    await message.answer(await leaderboard_text(message.chat.id, window), parse_mode="HTML")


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
        await message.reply("Usage: /lbupdate 1h (minimum 1m, maximum 30d).")
        return
    chat_id = message.chat.id
    await create_job(chat_id, "edit", interval)
    posted = await message.answer(await leaderboard_text(chat_id), parse_mode="HTML")
    lb_jobs[(chat_id, "edit")]["message_id"] = posted.message_id
    await message.answer(f"Leaderboard will be edited every {pretty_duration(interval)}.")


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


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def all_group_messages(message: Message):
    if message.text and message.text.startswith("/"):
        return
    if message.paid_star_count:
        spawn(save_star_event(message))
    if not groups.get(message.chat.id, {}).get("pin_enabled"):
        return
    if not message.from_user or message.from_user.is_bot:
        return
    # Fast return from the update handler; member lookup/pinning happen separately.
    spawn(pin_candidate(message))


async def expiry_worker():
    while True:
        try:
            now = time.time()
            due = [
                (chat_id, state["active_message_id"])
                for chat_id, state in list(groups.items())
                if state["active_message_id"] is not None
                and state["active_until"] is not None
                and state["active_until"] <= now
            ]
            for chat_id, message_id in due:
                async with lock_for(chat_id):
                    state = groups.get(chat_id)
                    if not state or state["active_message_id"] != message_id:
                        continue
                    try:
                        await bot.unpin_chat_message(chat_id, message_id)
                    except (TelegramBadRequest, TelegramForbiddenError) as exc:
                        log.info("Unpin skipped for %s/%s: %s", chat_id, message_id, exc)
                    state["active_message_id"] = state["active_until"] = None
                    log.info("Pin expired in chat %s", chat_id)
            await asyncio.sleep(WORKER_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Expiry worker error")
            await asyncio.sleep(WORKER_INTERVAL)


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
                interval, message_id = job["interval_seconds"], job["message_id"]
                body = await leaderboard_text(chat_id)
                try:
                    if mode == "edit" and message_id:
                        await bot.edit_message_text(
                            body, chat_id=chat_id, message_id=message_id, parse_mode="HTML"
                        )
                    else:
                        posted = await bot.send_message(chat_id, body, parse_mode="HTML")
                        if mode == "edit":
                            message_id = posted.message_id
                except TelegramRetryAfter as exc:
                    log.warning("Leaderboard rate limited in %s: %s", chat_id, exc)
                except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError) as exc:
                    log.warning("Leaderboard job %s in %s failed: %s", mode, chat_id, exc)
                current = lb_jobs.get((chat_id, mode))
                if current:
                    current["next_run"] = time.time() + interval
                    current["message_id"] = message_id
            await asyncio.sleep(WORKER_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Leaderboard worker error")
            await asyncio.sleep(WORKER_INTERVAL)


async def main():
    global bot_id
    me = await bot.get_me()
    bot_id = me.id
    log.info("PinManager started as @%s (id=%s)", me.username, me.id)

    workers = [
        asyncio.create_task(expiry_worker()),
        asyncio.create_task(leaderboard_worker()),
    ]
    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_as_tasks=True,
            tasks_concurrency_limit=100,
        )
    finally:
        for task in workers:
            task.cancel()
        pending = list(background_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*workers, *pending, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
