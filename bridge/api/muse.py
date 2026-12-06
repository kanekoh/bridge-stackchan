"""Muse との窓口の API。

/api/muse/*       … Muse が呼ぶ。Cloudflare Tunnel の専用ホスト名から、Path ^/api/muse/ だけ通す。
                    Cloudflare Access の Service Token に加えて、ここでも MUSE_API_TOKEN を確かめる
                    （Access の設定を外してしまっても、ここで止まる）
/api/admin/muse/* … 家の画面（/ui/muse）が呼ぶ。ほかの UI 用 API と同じく家の中だけ。
                    パスを /api/muse/ と分けてあるのは、Muse 用のホスト名から届かないようにするため
"""
import hmac
import logging
import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from bridge.features import muse as store
from bridge.llm.backends import _cfg_val

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def require_muse_token(authorization: str | None = Header(default=None)) -> None:
    token = _cfg_val("MUSE_API_TOKEN") or ""
    if not token:
        raise HTTPException(status_code=503, detail="MUSE_API_TOKEN が設定されていません")
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="トークンが違います")
    store.touch_access()


router = APIRouter(prefix="/api/muse", dependencies=[Depends(require_muse_token)])
admin_router = APIRouter(prefix="/api/admin/muse")


def _parse_statuses(raw: str | None, default: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if not raw:
        return default
    if raw == "all":
        return None
    statuses = tuple(s.strip() for s in raw.split(",") if s.strip())
    bad = [s for s in statuses if s not in store.STATUSES]
    if bad:
        raise HTTPException(status_code=400, detail=f"知らない状態です: {', '.join(bad)}（{', '.join(store.STATUSES)}）")
    return statuses


def _check_recipient(name: str | None) -> str | None:
    name = (name or "").strip() or None
    if name and name not in store.family_names():
        raise HTTPException(status_code=400, detail=f"家族に「{name}」がいません（宛先なしなら全員向け）")
    return name


# ── Muse が呼ぶ ──────────────────────────────────────────────────────────────

@router.get("/status")
def muse_status():
    """生存確認を兼ねる。未確認・処理中の依頼の数、まだ家族に伝えていない Muse の伝言の数。"""
    return store.status()


@router.get("/requests")
def muse_list_requests(status: str | None = Query(default=None, description="カンマ区切り。省略時は unconfirmed,in_progress。all で全部")):
    return store.list_requests(_parse_statuses(status, store.OPEN_STATUSES))


@router.get("/requests/{no}")
def muse_get_request(no: int):
    req = store.get_request(no)
    if req is None:
        raise HTTPException(status_code=404, detail=f"依頼 {no} はありません")
    return req


class RequestUpdate(BaseModel):
    status: Literal["unconfirmed", "in_progress", "done", "cancelled"]
    result: str | None = Field(default=None, max_length=1000)


@router.patch("/requests/{no}")
def muse_update_request(no: int, body: RequestUpdate):
    try:
        req = store.update_request(no, body.status, body.result, by="muse")
    except store.TransitionError as e:
        raise HTTPException(status_code=409, detail={
            "message": f"依頼 {no} は {e.current} なので {body.status} にできません", "status": e.current,
        })
    if req is None:
        raise HTTPException(status_code=404, detail=f"依頼 {no} はありません")
    logger.info("Muse updated request %d: status=%s", no, body.status)
    return req


class MuseMessage(BaseModel):
    content: str = Field(min_length=1, max_length=500)
    # 依頼への返事: request_no + kind（途中経過・完了など）。宛先の既定は頼んだ人
    request_no: int | None = None
    kind: str | None = Field(default=None, max_length=40)
    # ウォッチの知らせ: target + event_id。宛先の既定は全員
    target: str | None = Field(default=None, max_length=64)
    event_id: str | None = Field(default=None, max_length=120)
    to: str | None = Field(default=None, max_length=40)


@router.post("/messages")
def muse_post_message(body: MuseMessage, response: Response):
    """家族への伝言。同じ組（依頼番号＋種類、または対象＋出来事）は二度入れない。"""
    if body.request_no is not None:
        if not (body.kind or "").strip():
            raise HTTPException(status_code=400, detail="依頼への返事には kind（途中経過・完了など）が要ります")
        req = store.get_request(body.request_no)
        if req is None:
            raise HTTPException(status_code=404, detail=f"依頼 {body.request_no} はありません")
        key = store.request_dedupe_key(body.request_no, body.kind.strip())
        recipient = _check_recipient(body.to) if body.to else req["requested_by"]
    elif (body.target or "").strip() and (body.event_id or "").strip():
        key = store.watch_dedupe_key(body.target.strip(), body.event_id.strip())
        recipient = _check_recipient(body.to)
    else:
        raise HTTPException(status_code=400, detail="request_no と kind、または target と event_id のどちらかが要ります")

    message_id, duplicate = store.add_message(body.content.strip(), recipient, key)
    response.status_code = 200 if duplicate else 201
    if not duplicate:
        logger.info("Muse message saved: id=%d key=%s recipient=%s", message_id, key, recipient or "(all)")
    return {"message_id": message_id, "duplicate": duplicate, "dedupe_key": key, "recipient": recipient}


@router.get("/targets")
def muse_list_targets(watch: bool | None = Query(default=None, description="true で「みる」だけ")):
    return store.list_targets(watch)


class TargetBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    conditions: str | None = Field(default=None, max_length=2000)


@router.put("/targets/{key}")
def muse_put_target(key: str, body: TargetBody, response: Response):
    """対象を書く（なければ作る）。「みる/みない」は家族が画面で決めるので、ここでは変えない。"""
    if not _KEY_RE.match(key):
        raise HTTPException(status_code=400, detail="key は英数字と . _ - で64文字まで")
    target, created = store.upsert_target(key, body.name.strip(), body.conditions, source="muse")
    response.status_code = 201 if created else 200
    return target


@router.delete("/targets/{key}", status_code=204)
def muse_delete_target(key: str):
    if not store.delete_target(key):
        raise HTTPException(status_code=404, detail=f"対象 {key} はありません")


# ── 家の画面が呼ぶ ────────────────────────────────────────────────────────────

@admin_router.get("/overview")
def admin_overview():
    return {
        "status": store.status(),
        "token_configured": bool(_cfg_val("MUSE_API_TOKEN")),
        "family": store.family_names(),
    }


@admin_router.get("/requests")
def admin_list_requests(status: str | None = Query(default="all")):
    return store.list_requests(_parse_statuses(status, None))


class NewRequest(BaseModel):
    content: str = Field(min_length=1, max_length=1000)
    requested_by: str | None = Field(default=None, max_length=40)


@admin_router.post("/requests", status_code=201)
def admin_create_request(body: NewRequest):
    return store.create_request(body.content.strip(), _check_recipient(body.requested_by))


@admin_router.post("/requests/{no}/cancel")
def admin_cancel_request(no: int):
    try:
        req = store.update_request(no, "cancelled", None, by="ui")
    except store.TransitionError as e:
        raise HTTPException(status_code=409, detail=f"依頼 {no} は {e.current} なのでキャンセルできません")
    if req is None:
        raise HTTPException(status_code=404, detail=f"依頼 {no} はありません")
    return req


@admin_router.get("/targets")
def admin_list_targets():
    return store.list_targets()


class NewTarget(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@admin_router.post("/targets", status_code=201)
def admin_create_target(body: NewTarget):
    """画面から足せるのは名前だけ（条件は Muse と話して決め、Muse が書く）。"""
    target, _ = store.upsert_target(f"ui-{uuid.uuid4().hex[:8]}", body.name.strip(), None, source="ui")
    return target


class WatchBody(BaseModel):
    watch: bool


@admin_router.patch("/targets/{key}")
def admin_set_watch(key: str, body: WatchBody):
    target = store.set_target_watch(key, body.watch)
    if target is None:
        raise HTTPException(status_code=404, detail=f"対象 {key} はありません")
    return target


@admin_router.get("/messages")
def admin_list_messages():
    return store.list_messages()
