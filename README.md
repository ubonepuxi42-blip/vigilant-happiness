# PinManager Telegram Bot

Python Telegram group bot using aiogram 3 and SQLite.

## Features

- `/pin 1h`: continuous pin cycle. Pins the next non-admin member message for the chosen duration, unpins it, then waits for the next member message.
- `/autopin`: one-time pin of the next regular-user message for 1 hour.
- `/stoppin`: stop the cycle and unpin the active message.
- `/pinsettings`: show group pin settings.
- `/leader`, `/lb`, `/leaderboard`: show top 5 paid-message Stars senders for the last 24 hours by default. Pass a period such as `/leader 1d7h`.
- `/lbupdate 1h`: create a leaderboard post and edit that same post on the interval.
- `/autolbsend 2h`: send a fresh leaderboard post on the interval.
- `/autolb`: toggle legacy 24-hour auto-send.
- `/stoplb`: stop all leaderboard schedules in the group.
- SQLite stores pin state, paid-message events, and schedules.

## Setup

1. Create a bot with Telegram's official BotFather and copy its token.
2. Add the bot to your group as an administrator. Enable **Pin messages** permission.
3. Copy `.env.example` to `.env` and paste your token into `BOT_TOKEN`.
4. Install Python 3.10+ and dependencies:
   ```bash
   python -m venv .venv
   source .venv/bin/activate   # Windows: .venv\\Scripts\\activate
   pip install -r requirements.txt
   ```
5. Start it:
   ```bash
   python bot.py
   ```

Keep `.env` private. Never share your bot token.

## Important behavior and limitations

- Paid-message leaderboard totals use Telegram's `paid_star_count` field. The group must actually use Telegram paid messages for these events to appear. This is not a tracker for Stars sent in private chats, gifts, tips, or unrelated transactions.
- The bot needs admin status and pin permission to pin/unpin group messages.
- The bot ignores administrator messages when selecting the next ad.
- `/pin` is continuous. `/autopin` is intended as a one-message mode; this initial build currently uses the same queue state as `/pin`, so use `/pin` for continuous operation. One-time mode will be separated in the next refinement.
- Rolling leaderboard windows are computed at display time. The default is 24 hours; `/leader 1d7h` supports custom rolling windows.
- Keep the bot running continuously. The database survives restarts, and active pins are checked after restart.
- `/pinsettings` currently reports the auto-delete setting, but auto-delete controls are not yet exposed. No messages are automatically deleted by this build.

## Production notes

Run under a process manager (systemd, Docker restart policy, or a hosting platform that keeps workers alive). Back up `pinmanager.sqlite3` periodically.
