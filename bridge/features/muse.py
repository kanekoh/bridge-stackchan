"""Muse（家族が使う Meta AI のエージェント）との窓口の台帳。

Muse は Webhook を受けられないので、Cloudflare 経由で /api/muse/* を取りに来る（bridge/api/muse.py）。
家のネットワークには入れない（Tailscale はやめた。2026-12-06 決定）。

- 依頼（muse_requests）: 家族が Web UI で登録 → Muse が取りに来て状態を進める。
  状態は unconfirmed（未確認）→ in_progress（処理中）→ done（完了）、途中で cancelled（キャンセル）。
  完了・キャンセルの後は動かさない（Muse が知らずに進めようとしたら 409 で今の状態を返す）
- 対象（muse_targets）: Muse に見張ってもらうもの（例: リニア体験乗車）。名前と条件は Muse が書き、
  画面でできるのは「みる/みない」の切り替えと、名前だけの追加まで
- 伝言: Muse からの知らせは既存の伝言板（messages、送り主 "Muse"）に入れ、スタックちゃんが
  会話のあとに「そういえば」で伝える。二重登録は dedupe_key の一意性で防ぐ
"""
import sqlite3
from datetime import datetime

import bridge.core.db as _db_mod
from bridge.config import _JST
from bridge.core.db import _db_lock, _get_all_family_members, _get_setting, _set_setting

SENDER = "Muse"
STATUSES = ("unconfirmed", "in_progress", "done", "cancelled")
OPEN_STATUSES = ("unconfirmed", "in_progress")
# 今の状態から進めてよい先。同じ状態への更新（結果の書き足し）は open の間だけ許す
_TRANSITIONS = {
    "unconfirmed": {"unconfirmed", "in_progress", "done", "cancelled"},
    "in_progress": {"in_progress", "done", "cancelled"},
    "done": set(),
    "cancelled": set(),
}

_REQUEST_COLS = ("id", "content", "requested_by", "status", "result", "created_at", "updated_at", "updated_by")
_TARGET_COLS = ("key", "name", "conditions", "watch", "source", "created_at", "updated_at")


class TransitionError(Exception):
    def __init__(self, current: str):
        super().__init__(current)
        self.current = current


class DuplicateKey(Exception):
    pass


def _now() -> str:
    return datetime.now(_JST).isoformat()


def _conn():
    return _db_mod._db_conn


def _request_dict(row) -> dict:
    d = dict(zip(_REQUEST_COLS, row))
    d["no"] = d.pop("id")
    return d


def _target_dict(row) -> dict:
    d = dict(zip(_TARGET_COLS, row))
    d["watch"] = bool(d["watch"])
    return d


def family_names() -> list[str]:
    return [m["name"] for m in _get_all_family_members() if m.get("name")]


# ── 依頼 ─────────────────────────────────────────────────────────────────────

def create_request(content: str, requested_by: str | None) -> dict:
    now = _now()
    with _db_lock:
        cur = _conn().execute(
            "INSERT INTO muse_requests (content, requested_by, status, created_at, updated_at, updated_by)"
            " VALUES (?, ?, 'unconfirmed', ?, ?, 'ui')",
            (content, requested_by or None, now, now),
        )
        _conn().commit()
        no = cur.lastrowid
    return get_request(no)  # type: ignore[return-value]


def get_request(no: int) -> dict | None:
    with _db_lock:
        row = _conn().execute(
            f"SELECT {', '.join(_REQUEST_COLS)} FROM muse_requests WHERE id = ?", (no,)
        ).fetchone()
    return _request_dict(row) if row else None


def list_requests(statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict]:
    sql = f"SELECT {', '.join(_REQUEST_COLS)} FROM muse_requests"
    args: list = []
    if statuses:
        sql += f" WHERE status IN ({', '.join('?' for _ in statuses)})"
        args.extend(statuses)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with _db_lock:
        rows = _conn().execute(sql, args).fetchall()
    return [_request_dict(r) for r in rows]


def update_request(no: int, status: str, result: str | None, by: str) -> dict | None:
    """状態を進める。見つからなければ None、進めてはいけない状態なら TransitionError。"""
    with _db_lock:
        row = _conn().execute("SELECT status, result FROM muse_requests WHERE id = ?", (no,)).fetchone()
        if row is None:
            return None
        current, old_result = row
        if status not in _TRANSITIONS.get(current, set()):
            raise TransitionError(current)
        _conn().execute(
            "UPDATE muse_requests SET status = ?, result = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (status, result if result is not None else old_result, _now(), by, no),
        )
        _conn().commit()
    return get_request(no)


def count_by_status() -> dict[str, int]:
    with _db_lock:
        rows = _conn().execute("SELECT status, COUNT(*) FROM muse_requests GROUP BY status").fetchall()
    counts = {s: 0 for s in STATUSES}
    counts.update({r[0]: r[1] for r in rows})
    return counts


# ── 対象 ─────────────────────────────────────────────────────────────────────

def list_targets(watch: bool | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(_TARGET_COLS)} FROM muse_targets"
    args: list = []
    if watch is not None:
        sql += " WHERE watch = ?"
        args.append(1 if watch else 0)
    sql += " ORDER BY created_at"
    with _db_lock:
        rows = _conn().execute(sql, args).fetchall()
    return [_target_dict(r) for r in rows]


def get_target(key: str) -> dict | None:
    with _db_lock:
        row = _conn().execute(
            f"SELECT {', '.join(_TARGET_COLS)} FROM muse_targets WHERE key = ?", (key,)
        ).fetchone()
    return _target_dict(row) if row else None


def upsert_target(key: str, name: str, conditions: str | None, source: str) -> tuple[dict, bool]:
    """(対象, 新規か)。書き直しても「みる/みない」は家族が決めたまま変えない。"""
    now = _now()
    with _db_lock:
        exists = _conn().execute("SELECT 1 FROM muse_targets WHERE key = ?", (key,)).fetchone() is not None
        if exists:
            _conn().execute(
                "UPDATE muse_targets SET name = ?, conditions = ?, updated_at = ? WHERE key = ?",
                (name, conditions, now, key),
            )
        else:
            _conn().execute(
                "INSERT INTO muse_targets (key, name, conditions, watch, source, created_at, updated_at)"
                " VALUES (?, ?, ?, 1, ?, ?, ?)",
                (key, name, conditions, source, now, now),
            )
        _conn().commit()
    return get_target(key), not exists  # type: ignore[return-value]


def set_target_watch(key: str, watch: bool) -> dict | None:
    with _db_lock:
        cur = _conn().execute(
            "UPDATE muse_targets SET watch = ?, updated_at = ? WHERE key = ?", (1 if watch else 0, _now(), key),
        )
        _conn().commit()
    return get_target(key) if cur.rowcount else None


def delete_target(key: str) -> bool:
    with _db_lock:
        cur = _conn().execute("DELETE FROM muse_targets WHERE key = ?", (key,))
        _conn().commit()
    return cur.rowcount > 0


# ── 伝言 ─────────────────────────────────────────────────────────────────────

def request_dedupe_key(no: int, kind: str) -> str:
    return f"req:{no}:{kind}"


def watch_dedupe_key(target: str, event_id: str) -> str:
    return f"watch:{target}:{event_id}"


def add_message(content: str, recipient: str | None, dedupe_key: str) -> tuple[int, bool]:
    """(伝言の id, 重複だったか)。同じ鍵がすでにあれば作らずに既存の id を返す。"""
    with _db_lock:
        try:
            cur = _conn().execute(
                "INSERT INTO messages (sender, recipient, content, created_at, dedupe_key) VALUES (?, ?, ?, ?, ?)",
                (SENDER, recipient or None, content, _now(), dedupe_key),
            )
            _conn().commit()
            return cur.lastrowid, False  # type: ignore[return-value]
        except sqlite3.IntegrityError:
            row = _conn().execute("SELECT id FROM messages WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
            return row[0], True


def list_messages(limit: int = 50) -> list[dict]:
    with _db_lock:
        rows = _conn().execute(
            "SELECT id, recipient, content, created_at, delivered_at, dedupe_key FROM messages"
            " WHERE sender = ? ORDER BY id DESC LIMIT ?", (SENDER, limit),
        ).fetchall()
    return [dict(zip(("id", "recipient", "content", "created_at", "delivered_at", "dedupe_key"), r)) for r in rows]


def pending_message_count() -> int:
    with _db_lock:
        row = _conn().execute(
            "SELECT COUNT(*) FROM messages WHERE sender = ? AND delivered_at IS NULL", (SENDER,)
        ).fetchone()
    return row[0]


# ── 状態 ─────────────────────────────────────────────────────────────────────

def touch_access() -> None:
    _set_setting("muse_last_access", _now())


def status() -> dict:
    counts = count_by_status()
    return {
        "online": True,
        "now": _now(),
        "requests": {"unconfirmed": counts["unconfirmed"], "in_progress": counts["in_progress"]},
        "messages_pending": pending_message_count(),
        "targets_watching": len(list_targets(watch=True)),
        "last_muse_access": _get_setting("muse_last_access", "") or None,
    }
