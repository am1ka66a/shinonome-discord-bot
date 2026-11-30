"""Today's AI chat count and red packet winners, kept in bot_settings so a deploy does not reset them.

Each value carries its Taiwan day; a value from an earlier day counts as nothing. Writes merge with
what is stored (the larger count, the union of winners), so two writers can never lower them.
"""
import json
import typing

from bot_modules.db import db_cursor

AI_KEY = "xiaomi_ai_daily"
REDPACKET_KEY = "xiaomi_redpacket_daily"


def _read(c, key: str, lock: bool = False) -> typing.Optional[dict]:
    c.execute("SELECT value_json FROM bot_settings WHERE setting_key=%s" + (" FOR UPDATE" if lock else ""), (key,))
    row = c.fetchone()
    if not row:
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _merge(key: str, day: str, update) -> None:
    with db_cursor(commit=True) as c:
        stored = _read(c, key, lock=True)
        current = stored if stored and stored.get("day") == day else {"day": day}
        value = update(dict(current))
        if stored is None:
            c.execute("INSERT INTO bot_settings (setting_key, value_json) VALUES (%s,%s)", (key, json.dumps(value)))
        else:
            c.execute("UPDATE bot_settings SET value_json=%s WHERE setting_key=%s", (json.dumps(value), key))


def load_ai_used_sync(day: str) -> int:
    with db_cursor() as c:
        value = _read(c, AI_KEY)
    return int(value.get("used", 0)) if value and value.get("day") == day else 0


def save_ai_used_sync(day: str, used: int) -> None:
    def update(value):
        value["used"] = max(int(value.get("used", 0)), int(used))
        return value
    _merge(AI_KEY, day, update)


def load_redpacket_winners_sync(day: str) -> typing.Set[int]:
    with db_cursor() as c:
        value = _read(c, REDPACKET_KEY)
    if not value or value.get("day") != day:
        return set()
    return {int(uid) for uid in value.get("won", [])}


def add_redpacket_winner_sync(day: str, user_id: int) -> None:
    def update(value):
        value["won"] = sorted({*map(int, value.get("won", [])), int(user_id)})
        return value
    _merge(REDPACKET_KEY, day, update)
