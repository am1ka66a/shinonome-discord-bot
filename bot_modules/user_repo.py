import collections
import datetime
import threading

from bot_modules import config, db as _db
from bot_modules.db import call_with_db_retry, db_cursor
from bot_modules.tx_ops import change_balance

_ENSURED_MAX = 10_000
_ensured_lock = threading.Lock()
_ensured_conn_id = None
_ensured_exists: "collections.OrderedDict[str, None]" = collections.OrderedDict()
_ensured_granted: "collections.OrderedDict[str, None]" = collections.OrderedDict()

_casino_stats_lock = threading.Lock()
_casino_stats_state = {
    "conn_id": None,
    "stable_id": 0,
    "stable_issued": 0,
    "stable_recovered": 0,
}


def clear_user_exists_cache() -> None:
    with _ensured_lock:
        _ensured_exists.clear()
        _ensured_granted.clear()


def reset_casino_stats_cache() -> None:
    with _casino_stats_lock:
        _casino_stats_state.update(conn_id=None, stable_id=0, stable_issued=0, stable_recovered=0)


def _remember_ensured(store: "collections.OrderedDict[str, None]", uid: str) -> None:
    store[uid] = None
    store.move_to_end(uid)
    while len(store) > _ENSURED_MAX:
        store.popitem(last=False)


def _fetch_all_blacklisted_ids_once():
    with db_cursor() as c:
        c.execute("SELECT user_id FROM blacklist")
        return frozenset(str(row[0]) for row in (c.fetchall() or ()) if row and row[0] is not None)


def fetch_all_blacklisted_ids():
    """Return all blacklisted user IDs as a frozenset (read-only, retried on transient DB errors)."""
    return call_with_db_retry(_fetch_all_blacklisted_ids_once)


def is_blacklisted(user_id):
    with db_cursor() as c:
        c.execute("SELECT 1 FROM blacklist WHERE user_id=%s", (str(user_id),))
        res = c.fetchone()
    return res is not None


def get_user_stats(user_id):
    with db_cursor() as c:
        c.execute(
            "SELECT balance, total_games, wins, total_profit FROM users WHERE user_id=%s",
            (str(user_id),),
        )
        return c.fetchone()


def fetch_record_rows(user_id, limit: int = 50):
    with db_cursor() as c:
        c.execute(
            "SELECT amount, reason, created_at FROM logs WHERE user_id=%s ORDER BY created_at DESC LIMIT %s",
            (str(user_id), int(limit)),
        )
        return c.fetchall()


def _fetch_casino_stats_rows_once():
    conn_id = id(_db.get_db_connection)
    cutoff = config.now_tw_naive() - datetime.timedelta(seconds=60)
    with db_cursor() as c:
        # O(1) 主鍵查詢最大值；搭配 60 秒穩定水位只增量掃描新列，避免永久總帳每次全表掃描。
        c.execute("SELECT COALESCE(MAX(id), 0) FROM casino_logs")
        cur_max = int((c.fetchone() or [0])[0] or 0)
        with _casino_stats_lock:
            if _casino_stats_state["conn_id"] != conn_id or cur_max < _casino_stats_state["stable_id"]:
                _casino_stats_state.update(conn_id=conn_id, stable_id=0, stable_issued=0, stable_recovered=0)
            old_stable = _casino_stats_state["stable_id"]
            stable_issued = _casino_stats_state["stable_issued"]
            stable_recovered = _casino_stats_state["stable_recovered"]

        c.execute(
            "SELECT COALESCE(MAX(id), 0) FROM casino_logs WHERE id > %s AND created_at < %s",
            (old_stable, cutoff),
        )
        new_stable = int((c.fetchone() or [0])[0] or 0)
        if new_stable > old_stable:
            c.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN amount < 0 THEN -amount ELSE 0 END), 0) "
                "FROM casino_logs WHERE id > %s AND id <= %s",
                (old_stable, new_stable),
            )
            delta_row = c.fetchone()
            delta_issued = int((delta_row[0] if delta_row else 0) or 0)
            delta_recovered = int((delta_row[1] if delta_row else 0) or 0)
            with _casino_stats_lock:
                if _casino_stats_state["conn_id"] == conn_id and _casino_stats_state["stable_id"] == old_stable:
                    _casino_stats_state["stable_id"] = new_stable
                    _casino_stats_state["stable_issued"] += delta_issued
                    _casino_stats_state["stable_recovered"] += delta_recovered
                stable_id = _casino_stats_state["stable_id"]
                stable_issued = _casino_stats_state["stable_issued"]
                stable_recovered = _casino_stats_state["stable_recovered"]
        else:
            stable_id = old_stable

        if cur_max > stable_id:
            c.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN amount < 0 THEN -amount ELSE 0 END), 0) "
                "FROM casino_logs WHERE id > %s",
                (stable_id,),
            )
            tail_row = c.fetchone()
            tail_issued = int((tail_row[0] if tail_row else 0) or 0)
            tail_recovered = int((tail_row[1] if tail_row else 0) or 0)
        else:
            tail_issued = 0
            tail_recovered = 0

        c.execute("SELECT COALESCE(SUM(balance), 0) FROM users")
        circulation_row = c.fetchone()
    return (
        stable_issued + tail_issued,
        stable_recovered + tail_recovered,
        int((circulation_row[0] if circulation_row else 0) or 0),
    )


def fetch_casino_stats_rows():
    return call_with_db_retry(_fetch_casino_stats_rows_once)


def _fetch_balance_leaderboard_snapshot_once():
    with db_cursor() as c:
        c.execute("SELECT user_id, balance FROM users ORDER BY balance DESC")
        return c.fetchall()


def fetch_balance_leaderboard_snapshot():
    return call_with_db_retry(_fetch_balance_leaderboard_snapshot_once)


def _fetch_ai_balances_once(user_ids, top: int = 5):
    ids = sorted({str(uid) for uid in user_ids})
    with db_cursor() as c:
        balances = {}
        if ids:
            marks = ",".join(["%s"] * len(ids))
            c.execute(f"SELECT user_id, balance FROM users WHERE user_id IN ({marks})", tuple(ids))
            balances = {str(uid): int(bal or 0) for uid, bal in c.fetchall()}
        c.execute("SELECT user_id, balance FROM users ORDER BY balance DESC LIMIT %s", (int(top),))
        leaders = [(str(uid), int(bal or 0)) for uid, bal in c.fetchall()]
    return balances, leaders


def fetch_ai_balances(user_ids, top: int = 5):
    """Balances of the given users plus the top of the balance board, for the AI chat (read only)."""
    return call_with_db_retry(lambda: _fetch_ai_balances_once(user_ids, top))


def _fetch_level_leaderboard_snapshot_once():
    with db_cursor() as c:
        c.execute("SELECT user_id, level, exp FROM users ORDER BY level DESC, exp DESC")
        return c.fetchall()


def fetch_level_leaderboard_snapshot():
    return call_with_db_retry(_fetch_level_leaderboard_snapshot_once)


def fetch_casino_share_stats_rows(days: int = 7):
    days = max(1, int(days))
    with db_cursor() as c:
        c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM casino_logs "
            "WHERE user_id=%s AND amount > 0 AND reason LIKE %s",
            (config.CASINO_RECOVERY_SHARE_TARGET_ID, f"{config.CASINO_RECOVERY_SHARE_REASON_PREFIX}%"),
        )
        total_row = c.fetchone()
        c.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM casino_logs "
            "WHERE user_id=%s AND amount > 0 AND reason LIKE %s "
            "AND created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)",
            (
                config.CASINO_RECOVERY_SHARE_TARGET_ID,
                f"{config.CASINO_RECOVERY_SHARE_REASON_PREFIX}%",
                days,
            ),
        )
        recent_row = c.fetchone()
        c.execute(
            "SELECT reason, COALESCE(SUM(amount), 0) AS s FROM casino_logs "
            "WHERE user_id=%s AND amount > 0 AND reason LIKE %s "
            "GROUP BY reason ORDER BY s DESC LIMIT 10",
            (config.CASINO_RECOVERY_SHARE_TARGET_ID, f"{config.CASINO_RECOVERY_SHARE_REASON_PREFIX}%"),
        )
        by_reason_rows = c.fetchall()
    total = int((total_row[0] if total_row else 0) or 0)
    recent = int((recent_row[0] if recent_row else 0) or 0)
    return total, recent, by_reason_rows


def ensure_user_exists(user_id, startup_balance=config.DEFAULT_STARTUP_BALANCE):
    """建立帳戶並保證每位玩家只拿一次起始資金。

    帳戶可能先被轉帳、紅包或聊天獎勵以 0 或入帳金額建立（startup_granted=0）。
    玩家第一次以 startup_balance>0 呼叫時補發一次，餘額與流水在同一筆交易寫入。
    """
    global _ensured_conn_id
    uid = str(user_id)
    bal = int(startup_balance)
    conn_id = id(_db.get_db_connection)
    with _ensured_lock:
        if _ensured_conn_id != conn_id:
            _ensured_exists.clear()
            _ensured_granted.clear()
            _ensured_conn_id = conn_id
        if uid in _ensured_granted:
            _ensured_granted.move_to_end(uid)
            return
        if bal <= 0 and uid in _ensured_exists:
            _ensured_exists.move_to_end(uid)
            return

    with db_cursor(commit=True) as c:
        if bal <= 0:
            c.execute("INSERT IGNORE INTO users (user_id, balance) VALUES (%s, 0)", (uid,))
        else:
            c.execute(
                "INSERT IGNORE INTO users (user_id, balance, startup_granted) VALUES (%s, 0, 1)",
                (uid,),
            )
            granted = c.rowcount > 0
            if not granted:
                c.execute("UPDATE users SET startup_granted=1 WHERE user_id=%s AND startup_granted=0", (uid,))
                granted = c.rowcount > 0
            if granted:
                change_balance(c, uid, bal, config.REASON_USER_INITIAL_BALANCE)

    with _ensured_lock:
        if _ensured_conn_id == conn_id:
            _remember_ensured(_ensured_exists, uid)
            if bal > 0:
                _remember_ensured(_ensured_granted, uid)


async def ensure_user_exists_async(user_id, startup_balance=config.DEFAULT_STARTUP_BALANCE):
    # 避免在 event loop 內直接執行同步 DB IO
    import asyncio

    await asyncio.to_thread(ensure_user_exists, user_id, startup_balance)
