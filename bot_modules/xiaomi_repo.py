"""小咪's wallet: her own account, topped up from the owner's when she is short.

Her winnings stay with her. When a bet or a red packet needs more than she
holds, just the shortfall moves from the owner's account to hers first. Every
move goes through change_balance, so the ledger and the daily reconcile see it
like any other transfer, and the owner's total spend on her is the sum of these
rows in the permanent ledger.
"""
import typing

from bot_modules.db import call_with_db_retry, db_cursor
from bot_modules.tx_ops import change_balance, get_locked_user_balance, lock_user_rows

REASON_TOPUP = "小咪資金補充（主人出資）"
REASON_REDPACKET = "小咪紅包"
# Older rows from when her money went back to the owner after each game; still part of his total.
LEGACY_REASONS = ("小咪對局出資", "小咪對局回收", "小咪紅包出資")
SPONSOR_REASONS = (REASON_TOPUP,) + LEGACY_REASONS


def top_up_sync(owner_id: int, bot_id: int, need: int) -> typing.Optional[int]:
    """Make sure 小咪 holds at least ``need``.

    Returns how much moved from the owner (0 if she already had enough), or
    None, moving nothing, when the owner cannot cover the shortfall.
    """
    need = int(need)
    with db_cursor(commit=True) as c:
        lock_user_rows(c, [owner_id, bot_id])
        short = need - get_locked_user_balance(c, bot_id)
        if short <= 0:
            return 0
        if not change_balance(c, owner_id, -short, REASON_TOPUP, require_funds=True):
            return None
        change_balance(c, bot_id, short, REASON_TOPUP, create=True)
        return short


def gift_sync(bot_id: int, receiver_id: int, amount: int, reason: str = REASON_REDPACKET) -> bool:
    """小咪 pays a red packet from her own account, or nothing if she is short."""
    amount = int(amount)
    with db_cursor(commit=True) as c:
        lock_user_rows(c, [bot_id, receiver_id])
        if not change_balance(c, bot_id, -amount, reason, require_funds=True):
            return False
        change_balance(c, receiver_id, amount, reason, create=True)
        return True


def _owner_net_once(owner_id: int) -> int:
    marks = ",".join(["%s"] * len(SPONSOR_REASONS))
    with db_cursor() as c:
        c.execute(f"SELECT COALESCE(SUM(amount),0) FROM casino_logs WHERE user_id=%s AND reason IN ({marks})",
                  (str(owner_id), *SPONSOR_REASONS))
        row = c.fetchone()
    return int((row[0] if row else 0) or 0)


def owner_net_sync(owner_id: int) -> int:
    """The owner's total result from funding 小咪: negative means that much of his money is gone."""
    return call_with_db_retry(_owner_net_once, owner_id)
