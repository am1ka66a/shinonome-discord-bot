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


def _transfer_to_patterns(receiver_id) -> typing.Tuple[str, str]:
    # Matches /transfer's out reason "轉帳給 <id>" with or without a note, but not a longer id.
    return f"轉帳給 {receiver_id}", f"轉帳給 {receiver_id}（%"


def _owner_net_once(owner_id: int, bot_id: typing.Optional[int]) -> int:
    marks = ",".join(["%s"] * len(SPONSOR_REASONS))
    sql = f"SELECT COALESCE(SUM(amount),0) FROM casino_logs WHERE user_id=%s AND (reason IN ({marks})"
    params = [str(owner_id), *SPONSOR_REASONS]
    if bot_id is not None:  # money the owner sent her with /transfer counts too
        exact, with_note = _transfer_to_patterns(bot_id)
        sql += " OR reason=%s OR reason LIKE %s"
        params += [exact, with_note]
    with db_cursor() as c:
        c.execute(sql + ")", tuple(params))
        row = c.fetchone()
    return int((row[0] if row else 0) or 0)


def owner_net_sync(owner_id: int, bot_id: typing.Optional[int] = None) -> int:
    """The owner's total result from funding 小咪: negative means that much of his money is gone."""
    return call_with_db_retry(_owner_net_once, owner_id, bot_id)


def _summary_once(owner_id: int, bot_id: int) -> typing.Dict[str, int]:
    with db_cursor() as c:
        c.execute("SELECT COALESCE(balance,0) FROM users WHERE user_id=%s", (str(bot_id),))
        row = c.fetchone()
        balance = int((row[0] if row else 0) or 0)
        c.execute("SELECT COALESCE(SUM(amount),0), COUNT(*) FROM casino_logs "
                  "WHERE user_id=%s AND reason LIKE %s AND reason NOT LIKE %s",
                  (str(bot_id), "收到 % 的轉帳%", f"收到 {owner_id} 的轉帳%"))
        gifts, gift_count = c.fetchone() or (0, 0)
        c.execute("SELECT COALESCE(SUM(amount),0), COUNT(*) FROM casino_logs WHERE user_id=%s AND reason=%s",
                  (str(bot_id), REASON_REDPACKET))
        packets, packet_count = c.fetchone() or (0, 0)
    return {"balance": balance, "gifts": int(gifts or 0), "gift_count": int(gift_count or 0),
            "redpackets": -int(packets or 0), "redpacket_count": int(packet_count or 0)}


def summary_sync(owner_id: int, bot_id: int) -> typing.Dict[str, int]:
    """小咪's wallet at a glance: balance, owner's total, members' gifts, red packets given."""
    summary = call_with_db_retry(_summary_once, owner_id, bot_id)
    summary["owner_given"] = -owner_net_sync(owner_id, bot_id)
    return summary
