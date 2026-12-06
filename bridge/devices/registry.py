"""スタックちゃんの台の登録簿。

台を見分ける鍵はファームの stackchanId（= MQTT トピックの {deviceId}）だけ。
発話の送り先・会話の流れ（session_key）・会話ログ・道具の実行先を、
すべてこの id で「話しかけられた台」にそろえる。

- 知らない id から device/state や音声が届いたら自動で登録する（差せば一覧に出る）
- 台を名乗らない古いファームからの音声は「既定の台」とみなす（1台だった頃と同じ動き）
- 既定の台は設定 `default_device_id`、なければ環境変数 MQTT_DEVICE_ID
"""
import logging
from datetime import datetime

import bridge.core.db as _db_mod
from bridge.config import MQTT_DEVICE_ID, _JST
from bridge.core.db import _db_lock, _get_setting

logger = logging.getLogger(__name__)

_COLUMNS = ("id", "name", "room", "home", "persona", "http_url", "enabled",
            "first_seen_at", "last_seen_at")
_EDITABLE = {"name", "room", "home", "persona", "http_url", "enabled"}

# device/state は 30 秒ごとに届くので、last_seen_at の書き込みは間引く
_TOUCH_INTERVAL_SEC = 60
_last_touch: dict[str, datetime] = {}


def default_device_id() -> str:
    """台を名乗らない呼び出し（古いファーム・Slack・UI）が向かう台。"""
    try:
        configured = (_get_setting("default_device_id", "") or "").strip()
    except Exception:
        configured = ""
    return configured or MQTT_DEVICE_ID


def resolve_device_id(device_id: str | None) -> str:
    """空なら既定の台。前後の空白は落とす。"""
    return (device_id or "").strip() or default_device_id()


def _row_to_dict(row) -> dict:
    d = dict(zip(_COLUMNS, row))
    d["enabled"] = bool(d["enabled"])
    return d


def touch(device_id: str) -> None:
    """台から何か届いたときに呼ぶ。知らない台なら登録し、最後に見た時刻を更新する。

    MQTT スレッドからも呼ばれる。失敗しても受信処理は止めない。
    """
    device_id = (device_id or "").strip()
    if not device_id or _db_mod._db_conn is None:
        return
    now = datetime.now(_JST)
    last = _last_touch.get(device_id)
    if last is not None and (now - last).total_seconds() < _TOUCH_INTERVAL_SEC:
        return
    _last_touch[device_id] = now
    try:
        with _db_lock:
            cur = _db_mod._db_conn.execute(
                "UPDATE devices SET last_seen_at=? WHERE id=?", (now.isoformat(), device_id)
            )
            if cur.rowcount == 0:
                _db_mod._db_conn.execute(
                    "INSERT INTO devices (id, first_seen_at, last_seen_at) VALUES (?,?,?)",
                    (device_id, now.isoformat(), now.isoformat()),
                )
                logger.info("新しい台を登録しました: device=%s", device_id)
            _db_mod._db_conn.commit()
    except Exception as e:
        logger.warning("device touch error: device=%s error=%s", device_id, e)


def get_device(device_id: str) -> dict | None:
    with _db_lock:
        row = _db_mod._db_conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM devices WHERE id=?", (device_id,)
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_devices(*, enabled_only: bool = False, home: str | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(_COLUMNS)} FROM devices"
    where, params = [], []
    if enabled_only:
        where.append("enabled=1")
    if home is not None:
        where.append("home=?")
        params.append(home)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY first_seen_at, id"
    with _db_lock:
        rows = _db_mod._db_conn.execute(sql, params).fetchall()
    return [_row_to_dict(r) for r in rows]


def update_device(device_id: str, **fields) -> dict:
    """呼び名・部屋・性格などを変える。未登録の台なら先に登録する。None のものは変えない。"""
    unknown = set(fields) - _EDITABLE
    if unknown:
        raise ValueError(f"変更できない項目です: {sorted(unknown)}")
    changes = {k: v for k, v in fields.items() if v is not None}
    if get_device(device_id) is None:
        now = datetime.now(_JST).isoformat()
        with _db_lock:
            _db_mod._db_conn.execute(
                "INSERT INTO devices (id, first_seen_at) VALUES (?,?)", (device_id, now)
            )
            _db_mod._db_conn.commit()
    if changes:
        if "enabled" in changes:
            changes["enabled"] = 1 if changes["enabled"] else 0
        for k in ("name", "room", "home", "persona", "http_url"):
            if k in changes:
                changes[k] = str(changes[k]).strip()
        if changes.get("home") == "":
            changes["home"] = "home"
        sets = ", ".join(f"{k}=?" for k in changes)
        with _db_lock:
            _db_mod._db_conn.execute(
                f"UPDATE devices SET {sets} WHERE id=?", (*changes.values(), device_id)
            )
            _db_mod._db_conn.commit()
    return get_device(device_id)  # type: ignore[return-value]


def default_home() -> str:
    """既定の台が置いてある家。地域に結びつく通知（地震・天気）はこの家の台にだけ流す。"""
    try:
        d = get_device(default_device_id())
    except Exception:
        d = None
    return (d or {}).get("home") or "home"


def speak_targets(*, home: str | None = None) -> list[str]:
    """全台に流すとき（地震など）の送り先。

    既定の台は、まだ一度も届いていない（未登録の）ときも含める。
    再起動直後は device/state が来るまで最大30秒かかり、その間に2台目だけが
    登録されていると、防災通知がいつもの台で鳴らなくなるため。
    止めたいときは登録して enabled を外す。
    """
    default_id = default_device_id()
    try:
        ids = [d["id"] for d in list_devices(enabled_only=True, home=home)]
        registered = get_device(default_id) is not None
    except Exception as e:
        logger.warning("speak_targets error (既定の台だけに送る): %s", e)
        return [default_id]
    if not registered and home in (None, "home") and default_id not in ids:
        ids.insert(0, default_id)
    return ids or [default_id]


def _label(d: dict) -> str:
    return d["name"] or d["id"]


def device_context_prompt(device_id: str) -> str:
    """「きみはどの台で、どこにいるか」を LLM に伝える一節。

    1台だけで部屋も性格も未設定なら空文字（いままでと同じプロンプトのまま）。
    """
    try:
        me = get_device(device_id)
        others = [d for d in list_devices(enabled_only=True) if d["id"] != device_id]
    except Exception as e:
        logger.warning("device context error: device=%s error=%s", device_id, e)
        return ""
    if me is None:
        me = {"id": device_id, "name": "", "room": "", "home": "home", "persona": ""}
    same_home = [d for d in others if d["home"] == me["home"]]
    if not (me["name"] or me["room"] or me["persona"] or same_home):
        return ""

    lines = ["【きみの体について】"]
    who = f"きみは「{_label(me)}」という体で話している" if me["name"] else "きみは1台のスタックちゃんの体で話している"
    lines.append(who + (f"。いまは{me['room']}に置かれている。" if me["room"] else "。"))
    if same_home:
        mates = "、".join(
            f"「{_label(d)}」" + (f"（{d['room']}）" if d["room"] else "") for d in same_home
        )
        lines.append(
            f"この家には、ほかに {mates} がいる。きみとは別の体で、"
            "向こうで話したことはきみには聞こえていない。"
            "見ていない・聞いていないことを、知っているふりをしないこと。"
        )
    if me["persona"]:
        lines.append(me["persona"])
    return "\n".join(lines)
