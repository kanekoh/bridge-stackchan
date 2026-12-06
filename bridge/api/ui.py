"""Web UI endpoints."""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from bridge.core.db import _get_setting
from bridge.config import SPEAKER_ID_BROWSER_URL

router = APIRouter()
_templates = Jinja2Templates(directory="templates")


def _ui_context(request: Request, **extra) -> dict:
    """全テンプレートに渡す共通コンテキスト。"""
    return {
        "speaker_id_browser_url": _get_setting("speaker_id_browser_url", SPEAKER_ID_BROWSER_URL),
        **extra,
    }


@router.get("/ui", response_class=HTMLResponse)
async def ui_index():
    return RedirectResponse(url="/ui/dashboard")


@router.get("/ui/dashboard", response_class=HTMLResponse)
async def ui_dashboard(request: Request):
    return _templates.TemplateResponse(request=request, name="dashboard.html", context=_ui_context(request))


@router.get("/ui/device", response_class=HTMLResponse)
async def ui_device(request: Request):
    return _templates.TemplateResponse(request=request, name="device.html", context=_ui_context(request))


@router.get("/ui/members", response_class=HTMLResponse)
async def ui_members(request: Request):
    return _templates.TemplateResponse(request=request, name="members.html", context=_ui_context(request))


@router.get("/ui/family", response_class=HTMLResponse)
async def ui_family(request: Request):
    return _templates.TemplateResponse(request=request, name="family.html", context=_ui_context(request))


@router.get("/ui/messages", response_class=HTMLResponse)
async def ui_messages(request: Request):
    return _templates.TemplateResponse(request=request, name="messages.html", context=_ui_context(request))


@router.get("/ui/muse", response_class=HTMLResponse)
async def ui_muse(request: Request):
    return _templates.TemplateResponse(request=request, name="muse.html", context=_ui_context(request))


@router.get("/ui/test", response_class=HTMLResponse)
async def ui_test(request: Request):
    return _templates.TemplateResponse(request=request, name="test.html", context=_ui_context(request))


@router.get("/ui/memory", response_class=HTMLResponse)
async def ui_memory(request: Request):
    return _templates.TemplateResponse(request=request, name="memory.html", context=_ui_context(request))


@router.get("/ui/songs", response_class=HTMLResponse)
async def ui_songs(request: Request):
    return _templates.TemplateResponse(request=request, name="songs.html", context=_ui_context(request))


@router.get("/ui/captures", response_class=HTMLResponse)
async def ui_captures(request: Request):
    return _templates.TemplateResponse(request=request, name="captures.html", context=_ui_context(request))


@router.get("/ui/speaker-id", response_class=HTMLResponse)
async def ui_speaker_id(request: Request):
    return _templates.TemplateResponse(request=request, name="speaker_id.html", context=_ui_context(request))


@router.get("/ui/weather", response_class=HTMLResponse)
async def ui_weather(request: Request):
    return _templates.TemplateResponse(request=request, name="weather.html", context=_ui_context(request))


@router.get("/ui/earthquake", response_class=HTMLResponse)
async def ui_earthquake(request: Request):
    return _templates.TemplateResponse(request=request, name="earthquake.html", context=_ui_context(request))


@router.get("/ui/settings", response_class=HTMLResponse)
async def ui_settings(request: Request):
    return _templates.TemplateResponse(request=request, name="settings.html", context=_ui_context(request))


@router.get("/ui/notifications", response_class=HTMLResponse)
async def ui_notifications(request: Request):
    return _templates.TemplateResponse(request=request, name="notifications.html", context=_ui_context(request))


@router.get("/ui/logs", response_class=HTMLResponse)
async def ui_logs(request: Request):
    return _templates.TemplateResponse(request=request, name="logs.html", context=_ui_context(request))


@router.get("/ui/web-checks", response_class=HTMLResponse)
async def ui_web_checks(request: Request):
    return _templates.TemplateResponse(request=request, name="web_checks.html", context=_ui_context(request))


@router.get("/ui/metrics", response_class=HTMLResponse)
async def ui_metrics(request: Request):
    return _templates.TemplateResponse(request=request, name="metrics.html", context=_ui_context(request))


@router.get("/ui/performance", response_class=HTMLResponse)
async def ui_performance(request: Request):
    return _templates.TemplateResponse(request=request, name="performance.html", context=_ui_context(request))


@router.get("/ui/travel", response_class=HTMLResponse)
async def ui_travel(request: Request):
    return _templates.TemplateResponse(request=request, name="travel.html", context=_ui_context(request))
