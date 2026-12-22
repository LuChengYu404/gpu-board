"""Local device labels and advisory holds shared by clients of one SQLite file."""
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager


_POLICIES = ("open", "short", "reserved", "paused")


def _validate(policy, note):
    if policy not in _POLICIES:
        raise ValueError("未知的设备策略")
    if not isinstance(note, str) or len(note) > 100:
        raise ValueError("备注须为不超过 100 个字符的文本")


def _digest(ticket):
    return hashlib.sha256(ticket.encode("ascii")).digest()


class Marks:
    def __init__(self, path):
        self.path = path
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS marks (
                node TEXT PRIMARY KEY, policy TEXT, note TEXT,
                revision INTEGER NOT NULL DEFAULT 0,
                owner TEXT, expires INTEGER, ticket_hash BLOB
            )""")

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise ValueError("标记正在更新，请刷新后重试") from exc
            raise
        finally:
            db.close()

    @contextmanager
    def _change(self, node_id, revision):
        if type(revision) is not int:
            raise ValueError("请提供当前版本号")
        with self._db(write=True) as db:
            db.execute("INSERT OR IGNORE INTO marks(node) VALUES (?)", (node_id,))
            row = db.execute("SELECT * FROM marks WHERE node = ?", (node_id,)).fetchone()
            if not row or row["revision"] != revision:
                raise ValueError("状态已变化，请刷新后重试")
            yield db, row

    def get(self, node_id, default_policy, default_note):
        _validate(default_policy, default_note)
        with self._db() as db:
            row = db.execute("SELECT * FROM marks WHERE node = ?", (node_id,)).fetchone()
        state = dict(policy=default_policy, note=default_note, revision=0, claim=None)
        if row:
            state["revision"] = row["revision"]
            if row["policy"] is not None:
                state.update(policy=row["policy"], note=row["note"])
            if row["expires"] and row["expires"] > time.time():
                state["claim"] = dict(owner=row["owner"], expires=row["expires"])
        return state

    def edit(self, node_id, policy, note, revision):
        _validate(policy, note)
        with self._change(node_id, revision) as (db, _):
            # An edit can change future admission, never revoke an active hold.
            db.execute("""UPDATE marks SET policy=?, note=?, revision=revision+1
                          WHERE node=?""", (policy, note, node_id))

    def take(self, node_id, owner, minutes, revision, default_policy, default_note, short=False):
        _validate(default_policy, default_note)
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", owner):
            raise ValueError("占用者限 1 至 64 位英文字母、数字、点、下划线或短横线")
        if type(minutes) is not int or not 1 <= minutes <= 30:
            raise ValueError("占用时长须为 1 至 30 的整数分钟")
        with self._change(node_id, revision) as (db, row):
            policy = row["policy"] or default_policy
            if policy != "open" and not (policy == "short" and short is True):
                raise ValueError("当前策略不允许此类占用")
            now = int(time.time())
            if row["expires"] and row["expires"] > now:
                raise ValueError("已有有效占用")
            ticket = secrets.token_urlsafe(32)
            db.execute("""UPDATE marks SET owner=?, expires=?, ticket_hash=?,
                          revision=revision+1 WHERE node=?""",
                       (owner, now + 60 * minutes, _digest(ticket), node_id))
        return ticket

    def release(self, node_id, ticket):
        if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
            raise ValueError("占用凭证无效")
        with self._db(write=True) as db:
            cursor = db.execute("""UPDATE marks SET owner=NULL, expires=NULL,
                                   ticket_hash=NULL, revision=revision+1
                                   WHERE node=? AND ticket_hash=? AND expires>?""",
                                (node_id, _digest(ticket), int(time.time())))
            if cursor.rowcount != 1:
                raise ValueError("占用凭证无效或已过期")
