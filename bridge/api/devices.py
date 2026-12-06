"""Device log, metrics, family members, and slack-seen-users endpoints."""
import logging
import re
import sqlite3
from datetime import datetime
from typing import Literal

import httpx
from fastapi import APIRouter, Form, HTTPException, Query
from pydantic import BaseModel, Field

from bridge.config import DEVICE_HTTP_TIMEOUT, DEVICE_HTTP_URL, _JST
import bridge.core.db as _db_mod
from bridge.core.db import (
    _db_lock, _get_setting, _get_display_tz, _get_all_family_members,
    _delete_family_relation, _fetch_family_relations, _save_family_relation,
)
from bridge.devices import registry as _registry
from bridge.devices.mqtt import get_device_state, publish_device_set

logger = logging.getLogger(__name__)

router = APIRouter()

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class DeviceSettingsUpdate(BaseModel):
    brightness: int | None = Field(default=None, ge=0, le=100)
    volume: int | None = Field(default=None, ge=0, le=100)
    speakerId: int | None = None
    greeting: str | None = None
    sleepStart: str | None = None
    sleepEnd: str | None = None
    restart: bool | None = None
    servoTest: Literal["x", "y", False] | None = None
    logLevel: Literal["error", "warn", "info", "debug", "trace"] | None = None
    wakeWord: bool | None = None
    wakeWordRegister: bool | None = None
    wakeWordThreshold: int | None = Field(default=None, ge=10, le=2000)
    # カメラ。暗いときに効くのは露出（cameraAeLevel）で、brightness は後段の補正。
    cameraAeLevel: int | None = Field(default=None, ge=-2, le=2)
    cameraBrightness: int | None = Field(default=None, ge=-2, le=2)
    cameraWarmupFrames: int | None = Field(default=None, ge=0, le=30)
    cameraJpegQuality: int | None = Field(default=None, ge=10, le=100)
    cameraFrameSize: Literal["QQVGA", "QVGA", "CIF", "VGA"] | None = None
    capture: bool | None = None


# ── 台の登録簿 ───────────────────────────────────────────────────────────────
# 台は device/state か音声が届いた時点で自動で登録される。ここでは呼び名・部屋・
# 性格などを付けるだけ。id はファームの stackchanId なので変えられない。

class DeviceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    room: str | None = Field(default=None, max_length=40)
    home: str | None = Field(default=None, max_length=40)
    persona: str | None = Field(default=None, max_length=1000)
    http_url: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None


def _device_view(d: dict) -> dict:
    state = get_device_state(d["id"])
    return {
        **d,
        "is_default": d["id"] == _registry.default_device_id(),
        "online": bool(state),
        "state_received_at": (state or {}).get("received_at"),
    }


@router.get("/api/devices")
def api_devices():
    """登録されている台の一覧。既定の台がまだ届いていなくても一覧には出す。"""
    devices = _registry.list_devices()
    default_id = _registry.default_device_id()
    if not any(d["id"] == default_id for d in devices):
        devices.insert(0, {"id": default_id, "name": "", "room": "", "home": "home", "persona": "",
                           "http_url": "", "enabled": True, "first_seen_at": None, "last_seen_at": None})
    return {"default_device_id": default_id, "devices": [_device_view(d) for d in devices]}


@router.patch("/api/devices/{device_id}")
def api_update_device(device_id: str, req: DeviceUpdate):
    if not device_id.strip() or "/" in device_id or "+" in device_id or "#" in device_id:
        raise HTTPException(status_code=422, detail="台の id に / + # は使えません（MQTT トピックになるため）")
    d = _registry.update_device(device_id.strip(), **req.model_dump())
    return _device_view(d)


@router.get("/api/device/log")
def api_device_log(limit: int = Query(default=200, le=500)):
    """スタックちゃんから受信したログを返す。ts_ms を表示用文字列に変換して返す。"""
    tz = _get_display_tz()
    with _db_lock:
        rows = _db_mod._db_conn.execute(
            "SELECT device_id, level, ts_ms, msg, raw_json, received_at"
            " FROM device_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    entries = []
    for device_id, level, ts_ms, msg, raw_json, received_at in rows:
        if ts_ms is not None:
            ts_dt = datetime.fromtimestamp(ts_ms / 1000, tz=tz)
            ts_str = ts_dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            ts_str = received_at[:19].replace("T", " ")
        entries.append({
            "device_id":   device_id,
            "level":       level or "",
            "ts_str":      ts_str,
            "msg":         msg or "",
            "received_at": received_at[:19].replace("T", " "),
        })
    return {"device_id": _registry.default_device_id(), "timezone": _get_setting("location_timezone", "Asia/Tokyo"), "logs": entries}


@router.get("/api/device/state")
def api_device_state(device_id: str = Query("")):
    """デバイスから直近30秒間隔で受信した device/state を返す（device_id 省略で既定の台）。"""
    dev = _registry.resolve_device_id(device_id)
    state = get_device_state(dev)
    if state is None:
        return {"available": False, "device_id": dev}
    return {"available": True, "device_id": dev, **state}


@router.post("/api/device/settings")
def api_device_settings(req: DeviceSettingsUpdate, device_id: str = Query("")):
    """stackchan/{device}/device/set へ設定変更を publish する。未指定フィールドは送らない。"""
    for field_name in ("sleepStart", "sleepEnd"):
        value = getattr(req, field_name)
        if value is not None and not _TIME_RE.match(value):
            raise HTTPException(status_code=422, detail=f"{field_name} は HH:MM 形式で指定してください")

    greeting = req.greeting if req.greeting else None  # 空文字は「変更なし」
    restart = True if req.restart else None  # False/未指定は送らない

    sent = {
        "wakeWord": req.wakeWord,
        "wakeWordRegister": True if req.wakeWordRegister else None,  # False は送らない
        "wakeWordThreshold": req.wakeWordThreshold,
        "cameraAeLevel": req.cameraAeLevel,
        "cameraBrightness": req.cameraBrightness,
        "cameraWarmupFrames": req.cameraWarmupFrames,
        "cameraJpegQuality": req.cameraJpegQuality,
        "cameraFrameSize": req.cameraFrameSize,
        "brightness": req.brightness,
        "volume": req.volume,
        "speakerId": req.speakerId,
        "greeting": greeting,
        "sleepStart": req.sleepStart,
        "sleepEnd": req.sleepEnd,
        "restart": restart,
        "servoTest": req.servoTest,  # "x"/"y"/False いずれも明示的に送る（restart と違い停止も必要なため）
        "logLevel": req.logLevel,
    }
    sent = {k: v for k, v in sent.items() if v is not None}
    if not sent:
        raise HTTPException(status_code=422, detail="送信する設定がありません")

    publish_device_set(_registry.resolve_device_id(device_id), **sent)
    return {"ok": True, "sent": sent}


# ── デバイス本体への直接 HTTP ────────────────────────────────────────────────
# MQTT の device/state は30秒間隔なので、ウェイクワードのしきい値調整のように
# 「話すたびに動く値」を見るには遅すぎる。調整中だけデバイスの HTTP を直接読む。
# ブラウザから直に叩くと、UI が HTTPS のときに混在コンテンツで止められるため、
# Bridge が代わりに取りに行く。

def _device_http_base(device_id: str | None = None) -> str:
    """デバイスの HTTP アドレス。

    台ごとの登録（devices.http_url）が最優先。既定の台だけは、台を分ける前の
    設定（UI の device_http_url → 環境変数 DEVICE_HTTP_URL）にも戻れる。
    """
    dev = _registry.resolve_device_id(device_id)
    base = ""
    try:
        row = _registry.get_device(dev)
        base = (row or {}).get("http_url") or ""
    except Exception as e:
        logger.debug("device http_url lookup failed: %s", e)
    if not base and dev == _registry.default_device_id():
        base = _get_setting("device_http_url", "") or DEVICE_HTTP_URL
    base = base.strip().rstrip("/")
    if base and not base.startswith("http"):
        base = "http://" + base
    return base


@router.get("/api/device/live")
async def api_device_live(device_id: str = Query("")):
    """デバイスの GET /device をそのまま返す（しきい値調整用の短間隔ポーリング）。

    アドレス未設定や届かないときも 200 で available=false を返す。
    ポーリングのたびにエラーダイアログが出ると調整の邪魔になるため。
    """
    base = _device_http_base(device_id)
    if not base:
        return {"available": False, "reason": "デバイスの HTTP アドレスが未設定です"}
    try:
        async with httpx.AsyncClient(timeout=DEVICE_HTTP_TIMEOUT) as client:
            res = await client.get(f"{base}/device")
            res.raise_for_status()
            return {"available": True, "url": base, "state": res.json()}
    except Exception as e:
        logger.debug("device live fetch failed: %s", e)
        return {"available": False, "url": base, "reason": f"{type(e).__name__}: {e}"}


@router.post("/api/device/wakeword")
async def api_device_wakeword(req: DeviceSettingsUpdate, device_id: str = Query("")):
    """ウェイクワードの設定を送る。デバイスの HTTP を優先し、駄目なら MQTT に回す。

    登録ボタンやしきい値は、押してすぐ結果を見たい操作なので、
    30秒間隔の device/set より速い HTTP を先に試す。
    """
    sent = {
        "wakeWord": req.wakeWord,
        "wakeWordRegister": True if req.wakeWordRegister else None,
        "wakeWordThreshold": req.wakeWordThreshold,
    }
    sent = {k: v for k, v in sent.items() if v is not None}
    if not sent:
        raise HTTPException(status_code=422, detail="送信する設定がありません")

    base = _device_http_base(device_id)
    if base:
        try:
            async with httpx.AsyncClient(timeout=DEVICE_HTTP_TIMEOUT) as client:
                res = await client.post(f"{base}/device", json=sent)
                res.raise_for_status()
            return {"ok": True, "sent": sent, "transport": "http"}
        except Exception as e:
            logger.info("device HTTP 経由に失敗、MQTT に切り替えます: %s", e)

    publish_device_set(_registry.resolve_device_id(device_id), **sent)
    return {"ok": True, "sent": sent, "transport": "mqtt"}


_CAMERA_FIELDS = (
    "cameraAeLevel", "cameraBrightness", "cameraWarmupFrames",
    "cameraJpegQuality", "cameraFrameSize",
)


@router.post("/api/device/camera")
async def api_device_camera(req: DeviceSettingsUpdate, device_id: str = Query("")):
    """カメラの設定を送る。ウェイクワードと同じく HTTP 優先・MQTT 退避。

    露出を変えて試し撮りする、という往復をするので、反映が最大30秒あとになる
    MQTT だけだと調整にならない。`capture: true` は試し撮りの合図で、
    デバイスの HTTP でしか受け付けない（MQTT には撮影依頼の capture トピックがある）。
    """
    sent = {k: getattr(req, k) for k in _CAMERA_FIELDS}
    sent = {k: v for k, v in sent.items() if v is not None}
    shoot = bool(req.capture)
    if not sent and not shoot:
        raise HTTPException(status_code=422, detail="送信する設定がありません")

    base = _device_http_base(device_id)
    if base:
        try:
            payload = dict(sent)
            if shoot:
                payload["capture"] = True
            async with httpx.AsyncClient(timeout=DEVICE_HTTP_TIMEOUT) as client:
                res = await client.post(f"{base}/device", json=payload)
                res.raise_for_status()
            return {"ok": True, "sent": payload, "transport": "http"}
        except Exception as e:
            logger.info("カメラ設定の HTTP 送信に失敗、MQTT に切り替えます: %s", e)

    if shoot and not sent:
        raise HTTPException(
            status_code=503,
            detail="試し撮りはデバイスの HTTP アドレスが必要です（写真ページの「いま撮って」は MQTT で動きます）",
        )
    publish_device_set(_registry.resolve_device_id(device_id), **sent)
    return {"ok": True, "sent": sent, "transport": "mqtt",
            "note": "試し撮りは送っていません" if shoot else ""}


@router.get("/api/device/metrics")
def api_device_metrics(hours: int = Query(default=2, le=24), device_id: str = Query("")):
    """スタックちゃんから受信したメトリクス履歴を返す（最大 hours 時間分）。"""
    limit = hours * 60  # 60秒ごとなので hours*60 件が上限
    dev = _registry.resolve_device_id(device_id)
    with _db_lock:
        rows = _db_mod._db_conn.execute(
            "SELECT ts_ms, heap_free, heap_min, psram_free,"
            "       stack_speech, stack_playback, stack_netmon, stack_mqtttask"
            " FROM (SELECT * FROM device_metrics WHERE device_id=?"
            "       ORDER BY ts_ms DESC LIMIT ?)"
            " ORDER BY ts_ms ASC",
            (dev, limit),
        ).fetchall()
    return {
        "device_id": dev,
        "points": [
            {
                "ts_ms":          r[0],
                "heap_free":      r[1],
                "heap_min":       r[2],
                "psram_free":     r[3],
                "stack_speech":   r[4],
                "stack_playback": r[5],
                "stack_netmon":   r[6],
                "stack_mqtttask": r[7],
            }
            for r in rows
        ],
    }


# 関係図のラベルを「父/母」「祖父/祖母」と出し分けるためだけに使う。未設定可。
_GENDERS = ("male", "female")


def _normalize_gender(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if value not in _GENDERS:
        raise HTTPException(status_code=422, detail=f"gender は {_GENDERS} か空です")
    return value


@router.get("/api/family-members")
def api_list_members():
    return _get_all_family_members()


@router.post("/api/family-members", status_code=201)
def api_create_member(name: str = Form(...), slack_user_id: str = Form(""),
                      mac_address: str = Form(""), gender: str = Form("")):
    now = datetime.now(_JST).isoformat()
    gender = _normalize_gender(gender)
    try:
        with _db_lock:
            cur = _db_mod._db_conn.execute(  # type: ignore[union-attr]
                "INSERT INTO family_members (name, slack_user_id, mac_address, gender, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (name.strip(), slack_user_id.strip() or None, mac_address.strip() or None,
                 gender, now, now),
            )
            _db_mod._db_conn.commit()
        return {"id": cur.lastrowid, "name": name}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"名前 '{name}' はすでに登録されています")


@router.put("/api/family-members/{member_id}")
def api_update_member(member_id: int, name: str = Form(...), slack_user_id: str = Form(""),
                      mac_address: str = Form(""), gender: str = Form("")):
    now = datetime.now(_JST).isoformat()
    gender = _normalize_gender(gender)
    with _db_lock:
        cur = _db_mod._db_conn.execute(  # type: ignore[union-attr]
            "UPDATE family_members SET name=?, slack_user_id=?, mac_address=?, gender=?, updated_at=? WHERE id=?",
            (name.strip(), slack_user_id.strip() or None, mac_address.strip() or None,
             gender, now, member_id),
        )
        _db_mod._db_conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="メンバーが見つかりません")
    return {"id": member_id, "name": name}


@router.get("/api/slack-seen-users")
def api_slack_seen_users():
    """family_members に未登録の Slack ユーザー一覧を返す。"""
    with _db_lock:
        rows = _db_mod._db_conn.execute(  # type: ignore[union-attr]
            """SELECT s.slack_user_id, s.slack_name, s.last_seen_at
               FROM slack_seen_users s
               WHERE NOT EXISTS (
                 SELECT 1 FROM family_members f WHERE f.slack_user_id = s.slack_user_id
               )
               ORDER BY s.last_seen_at DESC""",
        ).fetchall()
    return [{"slack_user_id": r[0], "slack_name": r[1], "last_seen_at": r[2]} for r in rows]


@router.delete("/api/family-members/{member_id}", status_code=204)
def api_delete_member(member_id: int):
    with _db_lock:
        cur = _db_mod._db_conn.execute("DELETE FROM family_members WHERE id=?", (member_id,))  # type: ignore[union-attr]
        _db_mod._db_conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="メンバーが見つかりません")


# ── 家族の関係図 ─────────────────────────────────────────────────────────────
# 家族に閉じる。友達やよその家の子は入れない（撮られる側・書かれる側の同意が
# 取れないため、2026-10-25 に方針として決めた）。

_RELATION_LABELS = {
    "parent": "親子",
    "grandparent": "祖父母と孫",
    "spouse": "夫婦",
    "sibling": "きょうだい",
    "relative": "親戚",
}


def _relation_label(relation: str, from_member: dict | None) -> str:
    """線に出す呼び名。性別が分かっていれば「父」「祖母」まで具体的に書く。

    向きのある関係（親子・祖父母と孫）だけが出し分けの対象で、
    未設定なら「親」「祖父母」と書く。
    """
    gender = (from_member or {}).get("gender")
    if relation == "parent":
        return {"male": "父", "female": "母"}.get(gender, "親")
    if relation == "grandparent":
        return {"male": "祖父", "female": "祖母"}.get(gender, "祖父母")
    return _RELATION_LABELS.get(relation, relation)


@router.get("/api/family-relations")
def api_family_relations():
    """関係図の材料（人と線）をまとめて返す。"""
    members = _get_all_family_members()
    by_id = {m["id"]: m for m in members}
    return {
        "members": members,
        "relations": [
            {**r, "label": _relation_label(r["relation"], by_id.get(r["from_id"]))}
            for r in _fetch_family_relations()
        ],
        "relationTypes": [{"value": k, "label": v} for k, v in _RELATION_LABELS.items()],
        "genders": [{"value": "male", "label": "男性"}, {"value": "female", "label": "女性"}],
    }


@router.post("/api/family-relations", status_code=201)
def api_create_family_relation(
    from_id: int = Form(...), to_id: int = Form(...), relation: str = Form(...),
):
    try:
        new_id = _save_family_relation(from_id, to_id, relation)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=404, detail="その家族メンバーはいません")
    if new_id is None:
        raise HTTPException(status_code=409, detail="同じ関係がすでに登録されています")
    return {"id": new_id}


@router.delete("/api/family-relations/{relation_id}", status_code=204)
def api_delete_family_relation(relation_id: int):
    if not _delete_family_relation(relation_id):
        raise HTTPException(status_code=404, detail="その関係はありません")
