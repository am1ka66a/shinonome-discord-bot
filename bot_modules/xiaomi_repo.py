"""小咪's wallet: she plays with the owner's money.

Before 小咪 stakes anything, the shortfall moves from the owner's account to
hers; once she has no game running, everything she holds moves back. Both
moves go through change_balance, so the ledger and the daily reconcile see
them like any other transfer. The owner's realized result is the sum of these
rows in the permanent ledger.
"""
import typing

from bot_modules.db import call_with_db_retry, db_cursor
from bot_modules.tx_ops import change_balance, get_locked_user_balance, lock_user_rows

REASON_FUND = "小咪對局出資"
REASON_RETURN = "小咪對局回收"
REASON_REDPACKET = "小咪紅包出資"
SPONSOR_REASONS = (REASON_FUND, REASON_RETURN, REASON_REDPACKET)


def top_up_sync(owner_id: int, bot_id: int, need: int) -> bool:
    """Make sure 小咪 holds at least ``need``; False, moving nothing, if the owner is short."""
    need = int(need)
    with db_cursor(commit=True) as c:
        lock_user_rows(c, [owner_id, bot_id])
        short = need - get_locked_user_balance(c, bot_id)
        if short <= 0:
            return True
        if not change_balance(c, owner_id, -short, REASON_FUND, require_funds=True):
            return False
        change_balance(c, bot_id, short, REASON_FUND, create=True)
        return True


def sweep_sync(owner_id: int, bot_id: int) -> int:
    """Move everything 小咪 holds back to the owner; returns the amount moved."""
    with db_cursor(commit=True) as c:
        lock_user_rows(c, [owner_id, bot_id])
        held = get_locked_user_balance(c, bot_id)
        if held <= 0:
            return 0
        change_balance(c, bot_id, -held, REASON_RETURN)
        change_balance(c, owner_id, held, REASON_RETURN, create=True)
        return held


def pay_from_owner_sync(owner_id: int, receiver_id: int, amount: int, reason: str) -> bool:
    """A gift 小咪 hands out (red packet): owner pays, receiver gets it, in one transaction."""
    amount = int(amount)
    with db_cursor(commit=True) as c:
        lock_user_rows(c, [owner_id, receiver_id])
        if not change_balance(c, owner_id, -amount, REASON_REDPACKET, require_funds=True):
            return False
        change_balance(c, receiver_id, amount, reason, create=True)
        return True


def _owner_net_once(owner_id: int, bot_id: int) -> int:
    marks = ",".join(["%s"] * len(SPONSOR_REASONS))
    with db_cursor() as c:
        c.execute(f"SELECT COALESCE(SUM(amount),0) FROM casino_logs WHERE user_id=%s AND reason IN ({marks})",
                  (str(owner_id), *SPONSOR_REASONS))
        row = c.fetchone()
        c.execute("SELECT COALESCE(balance,0) FROM users WHERE user_id=%s", (str(bot_id),))
        held = c.fetchone()
    # Money 小咪 is holding for a running game is still the owner's.
    return int((row[0] if row else 0) or 0) + int((held[0] if held else 0) or 0)


def owner_net_sync(owner_id: int, bot_id: int) -> int:
    """The owner's result from 小咪: negative means she has lost that much of his money."""
    return call_with_db_retry(_owner_net_once, owner_id, bot_id)
