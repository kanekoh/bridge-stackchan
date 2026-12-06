from bridge.config import *  # noqa: F401,F403

import logging
import time
logger = logging.getLogger(__name__)

from bridge.core.expression import (
    _load_expression_map, _expression_map, _parse_expression,
    _resolve_expression, _STACKCHAN_SYSTEM_PROMPT,
)

_openai_client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
_http_client: httpx.AsyncClient = None  # type: ignore  # initialized in lifespan

from bridge.core.errors import _OPENAI_ERROR_REPLIES, _classify_api_error, _deliver_error_reply

from bridge.devices.mqtt import (
    _pending_acks, _main_loop, _mqtt_conn, _MqttConnection,
    publish_speak, wait_for_ack, set_main_loop,
)
import bridge.devices.registry as _device_registry

from bridge.core.db import (
    _db_lock, _db_conn, _init_db,
    _get_setting, _set_setting, _get_display_tz,
    _get_previous_response_id, _save_response_id,
    _SessionData, _get_session_data, _save_session,
    _summarize_and_reset_session,
    _get_all_family_members, _resolve_display_name,
    _record_slack_user, _save_message,
    _fetch_pending_messages, _mark_message_delivered, _filter_messages_for_speaker,
    _save_ingest_metrics, _save_conversation, _fetch_conversations,
)

from bridge.llm.persona import _build_datetime_context, _build_location_context, _build_birthday_context

from bridge.llm.backends import (
    LLMBackend, OpenClawResponsesBackend, OpenAIResponsesBackend,
    _BACKENDS, chat_with_openclaw, chat_with_openai_responses, chat_with_llm,
)

from bridge.llm.tools import (
    _TIMER_TOOLS, _CALENDAR_TOOLS, _MESSAGE_TOOLS, _ALERT_TOOLS, _WEATHER_TOOLS,
    _MEMORY_TOOLS,
    _SONG_TOOLS, _CAPTURE_TOOLS,
    _REQUEST_WEB_SEARCH_TOOL,
    _tool_get_weather, _tool_get_upcoming_items, _tool_get_recent_alerts,
    _execute_tool, _handle_function_calls,
)

from bridge.features.timers import (
    _TimerInfo, _active_timers, _active_timer_infos,
    _fire_timer, _run_timer, _register_timer,
)

from bridge.features.calendar_notify import (
    _fire_calendar_notification, _check_calendar_notifications, _calendar_notification_loop,
)

from bridge.features.weather.notify import (
    _nowcast_tile_coords, _nowcast_pixel_intensity,
    _fetch_nowcast_rain_data, _fetch_openmeteo_rain_data,
    _load_amedas_station_table, _fetch_amedas_snapshots, _estimate_rain_movement,
    _fetch_amedas_openmeteo_rain_data, _check_rain_notification, _rain_llm_comment,
    _fetch_sky_condition, _weather_notify_loop,
    _fetch_iss_ephemeris, _az_to_direction, _get_sunset_utc, _calc_iss_passes,
    _iss_speak, _iss_notify_loop,
    _iss_notified_passes,
    _HtmlTextExtractor, _expand_url_template, _run_web_check, _web_check_notify_loop,
)

from bridge.features.memory import (
    extract_memories, memory_extract_loop,
)

from bridge.features.quake import (
    _PREF_RE, _extract_pref, _PREF_TSUNAMI_AREAS,
    _apply_tsunami_areas_from_pref, _fetch_and_save_timezone,
    _haversine_km, _get_local_scale,
    _SCALE_MAP, _TSUNAMI_GRADE_ORDER, _TSUNAMI_GRADE_LABEL,
    _scale_to_str, _eq_already_seen, _mark_eq_seen,
    _get_tsunami_grade, _save_tsunami_grade, _clear_tsunami_state,
    _build_earthquake_fixed_text, _p2p_speak,
    _handle_earthquake, _earthquake_llm_comment,
    _handle_tsunami, _tsunami_llm_comment,
    _handle_eew, _unknown_p2p_llm,
    _p2pquake_log_event, _p2pquake_ws_loop,
    _p2pquake_ws_status, _p2pquake_recent_events, _P2PQUAKE_EVENT_BUFFER,
)

from bridge.features.song import library as song_library
from bridge.features.song import cache as song_cache
from bridge.features.song import compose as song_compose
from bridge.features.song.triggers import (
    song_trigger_loop, check_departure_songs, song_idle_loop, check_idle_song,
)
from bridge.features.capture.cleanup import capture_cleanup_loop

# Slack アプリ参照（_setup_slack で設定、タイマー発火時の通知に使用）
_slack_app = None  # type: ignore

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _http_client
    import bridge.core.db as _db_mod
    import bridge.devices.mqtt as _mqtt_mod
    _mqtt_mod.set_main_loop(asyncio.get_running_loop())
    _init_db()
    _http_client = httpx.AsyncClient(timeout=60)
    _audio_mod._http_client = _http_client  # share client with audio module
    import bridge.core.http as _http_mod
    _http_mod._http_client = _http_client  # share client with other modules
    logger.info("httpx.AsyncClient initialized")

    slack_handler = _setup_slack()
    if slack_handler:
        asyncio.create_task(slack_handler.start_async())
        logger.info("Slack Socket Mode handler started")

    if CALENDAR_ENABLED:
        from calendar_sync import start_sync_thread
        start_sync_thread(
            _db_mod._db_conn,
            _db_lock,
            GOOGLE_CREDENTIALS_FILE,
            GOOGLE_TOKEN_DIR,
            CALENDAR_SYNC_INTERVAL_MINUTES,
            CALENDAR_DEFAULT_NOTIFY_MINUTES,
            CALENDAR_SYNC_DAYS_AHEAD,
        )
        asyncio.create_task(_calendar_notification_loop())
        logger.info("Calendar sync and notification started")

    if P2PQUAKE_ENABLED:
        asyncio.create_task(_p2pquake_ws_loop())
        logger.info("P2P地震情報 WebSocket started")

    asyncio.create_task(_weather_notify_loop())
    logger.info("Weather notify loop started")

    asyncio.create_task(_iss_notify_loop())  # DB設定で後から有効化可能なため常時起動
    logger.info("ISS notify loop started")

    asyncio.create_task(_web_check_notify_loop())
    logger.info("Web check notify loop started")

    asyncio.create_task(memory_extract_loop())
    logger.info("Memory extract loop started")

    # 歌は起動時に事前生成してキャッシュする（リアルタイム合成はしない）。
    # VOICEVOX ENGINE が落ちていても歌が無効になるだけで、他の機能には影響しない。
    song_library.load_scores()
    if SONG_PREBUILD_ON_START:
        asyncio.create_task(song_cache.prebuild_all(song_library.all_scores()))
        logger.info("Song prebuild started")
    asyncio.create_task(song_trigger_loop())  # DB設定で後から有効化できるため常時起動
    logger.info("Song trigger loop started")
    asyncio.create_task(song_idle_loop())     # 同上（用事がなくてもたまに歌う）
    logger.info("Song idle loop started")

    # 写真の一時保存を期限で消す。記憶（keep_until が NULL）は対象外。
    asyncio.create_task(capture_cleanup_loop())
    logger.info("Capture cleanup loop started")

    _mqtt_conn.start()
    logger.info("MQTT eager connect started")

    yield

    if slack_handler:
        await slack_handler.close_async()
        logger.info("Slack Socket Mode handler stopped")
    await _http_client.aclose()
    logger.info("httpx.AsyncClient closed")
    if _db_mod._db_conn:
        _db_mod._db_conn.close()
        logger.info("SQLite connection closed")


app = FastAPI(title="Bridge API", version="0.1.0", lifespan=lifespan)

# 事前生成した歌の配信。M5Stack は発話と同じく audioUrl を HTTP で取りに来るので、
# ここで配信したものをそのまま MQTT に載せられる。
os.makedirs(SONG_DIR, exist_ok=True)
from fastapi.staticfiles import StaticFiles
app.mount("/songs", StaticFiles(directory=SONG_DIR), name="songs")

from bridge.api.ui import router as _ui_router
app.include_router(_ui_router)

from bridge.api.speak import router as _speak_router
app.include_router(_speak_router)

from bridge.api.songs import router as _songs_router
app.include_router(_songs_router)

from bridge.api.captures import router as _captures_router
app.include_router(_captures_router)

from bridge.api.speaker_id import router as _speaker_id_router
app.include_router(_speaker_id_router)

from bridge.api.devices import router as _devices_router
app.include_router(_devices_router)

from bridge.api.notifications import router as _notifications_router
app.include_router(_notifications_router)

from bridge.api.settings import router as _settings_router
app.include_router(_settings_router)

from bridge.api.calendar import router as _calendar_router
app.include_router(_calendar_router)

from bridge.api.web_checks import router as _web_checks_router
app.include_router(_web_checks_router)

from bridge.api.muse import router as _muse_router, admin_router as _muse_admin_router
app.include_router(_muse_router)
app.include_router(_muse_admin_router)

from bridge.api.debug import router as _debug_router, _WMO_DESC
app.include_router(_debug_router)

import bridge.core.audio as _audio_mod
from bridge.core.audio import get_audio_url_web, resolve_audio_url

import bridge.integrations.stt as _stt_mod
from bridge.integrations.stt import transcribe_audio, identify_speaker

from bridge.integrations.slack import (
    _MENTION_RE, _DURATION_RE,
    _slack_handle_mention, _slack_handle_dm,
    _deliver_pending_messages_after, _notify_message_delivered,
    _record_slack_user_from_body,
    _slack_handle_say, _slack_handle_register, _slack_handle_tell,
    _slack_handle_speak, _parse_duration, _slack_handle_timer, _setup_slack,
)


class SpeakRequest(BaseModel):
    text: str
    source: str = "unknown"
    priority: str = "normal"
    request_id: str | None = None
    device_id: str | None = None  # 省くと既定の台


@app.post("/speak")
async def speak(req: SpeakRequest):
    request_id = req.request_id or str(uuid.uuid4())

    try:
        audio_url, audio_streaming_url = await resolve_audio_url(req.text)
    except Exception as e:
        logger.error("VOICEVOX error: %s", e)
        raise HTTPException(status_code=502, detail=f"VOICEVOX error: {e}")

    try:
        publish_speak(audio_url, audio_streaming_url, req.text, req.source, req.priority, request_id,
                      device_id=req.device_id)
    except Exception as e:
        logger.error("MQTT error: %s", e)
        raise HTTPException(status_code=502, detail=f"MQTT error: {e}")

    logger.info("Spoke: request_id=%s text=%s", request_id, req.text[:40])
    resp: dict = {"requestId": request_id, "audioUrl": audio_url}
    if audio_streaming_url:
        resp["audioStreamingUrl"] = audio_streaming_url
    return resp


async def _process_ingest_audio(
    audio_bytes: bytes,
    filename: str,
    *,
    system_prompt_append: str,
    source: str,
    priority: str,
    req_id: str,
    mode: str,
    effective_session_key: str,
    expression: str,
    upload_ms: int,
    transport: str,
    device_id: str,
):
    """受信済み音声を STT → LLM → VOICEVOX → MQTT のパイプラインに流す共通処理。

    /ingest-audio（一括受信）と /ingest-audio-stream（逐次受信）の両方から呼ばれる。
    音声の受け取り方だけが違い、ここから先の処理は完全に同一。

    device_id は「話しかけられた台」。返事・続けて話す伝言・エラーの声・道具の実行先を
    すべてこの台にそろえる（別の台が返事をするとロボットではなくスピーカーになる）。
    """
    _t0 = time.monotonic()
    _device_registry.touch(device_id)
    device_prompt = _device_registry.device_context_prompt(device_id)
    if device_prompt:
        system_prompt_append = (system_prompt_append + "\n\n" + device_prompt).strip()

    # STT と話者認証は並列だが、この区間の所要時間は max(STT, 話者認証) になる。
    # どちらが律速かを知るため、それぞれの実時間を個別に計測する。
    _stage_ms: dict[str, int] = {}

    async def _timed(name: str, coro):
        _t = time.monotonic()
        try:
            return await coro
        finally:
            _stage_ms[name] = round((time.monotonic() - _t) * 1000)

    try:
        transcript, speaker = await asyncio.gather(
            _timed("stt", transcribe_audio(audio_bytes, filename)),
            _timed("speaker_id", identify_speaker(audio_bytes, request_id=req_id)),
        )
    except Exception as e:
        logger.error("STT error: %s", e)
        error_reply = _classify_api_error(e)
        if error_reply:
            try:
                return await _deliver_error_reply(error_reply, source, priority, req_id, mode, device_id=device_id)
            except Exception as speak_e:
                logger.error("STT error fallback speak failed: %s", speak_e)
        raise HTTPException(status_code=502, detail=f"STT error: {e}")
    _t_stt = time.monotonic()
    logger.info(
        "Transcript: request_id=%s text=%s speaker=%s stt_ms=%s speaker_id_ms=%s stage_ms=%d",
        req_id, transcript[:80], speaker,
        _stage_ms.get("stt"), _stage_ms.get("speaker_id"), round((_t_stt - _t0) * 1000),
    )

    try:
        reply = await chat_with_llm(
            transcript,
            speaker,
            system_prompt_append,
            effective_session_key,
            notify_context={"session_key": effective_session_key, "slack_channel": None, "speaker": speaker,
                            "device_id": device_id},
        )
    except Exception as e:
        logger.error("LLM error: %s", e)
        error_reply = _classify_api_error(e)
        if error_reply:
            try:
                return await _deliver_error_reply(error_reply, source, priority, req_id, mode, device_id=device_id)
            except Exception as speak_e:
                logger.error("LLM error fallback speak failed: %s", speak_e)
        raise HTTPException(status_code=502, detail=f"LLM error: {e}")
    _t_llm = time.monotonic()
    expression, clean_reply = _parse_expression(reply, default=expression)
    speaker_id, stackchan_expr = _resolve_expression(expression)
    logger.info("LLM reply: backend=%s request_id=%s expression=%s text=%s", LLM_BACKEND, req_id, expression, clean_reply[:80])

    # 後から記憶を組み立て直せるよう、要約される前の生の会話を残す。
    # 音声合成の成否とは独立させたいのでここで保存する（失敗しても会話は継続）。
    _save_conversation(
        session_key=effective_session_key, speaker=speaker,
        user_text=transcript, reply_text=clean_reply, source=source, device_id=device_id,
    )

    try:
        audio_url, audio_streaming_url = await resolve_audio_url(clean_reply, speaker_id)
    except Exception as e:
        logger.error("VOICEVOX error: %s", e)
        raise HTTPException(status_code=502, detail=f"VOICEVOX error: {e}")
    _t_voicevox = time.monotonic()

    def _record_ingest_metrics(mqtt_ms: int | None) -> None:
        try:
            _save_ingest_metrics(
                request_id=req_id,
                mode=mode,
                transcript_chars=len(transcript),
                reply_chars=len(clean_reply),
                stt_ms=round((_t_stt - _t0) * 1000),
                llm_ms=round((_t_llm - _t_stt) * 1000),
                voicevox_ms=round((_t_voicevox - _t_llm) * 1000),
                mqtt_ms=mqtt_ms,
                total_ms=round((time.monotonic() - _t0) * 1000),
                stt_only_ms=_stage_ms.get("stt"),
                speaker_id_ms=_stage_ms.get("speaker_id"),
                upload_ms=upload_ms,
                audio_bytes=len(audio_bytes),
                transport=transport,
            )
        except Exception as e:
            logger.warning("ingest_audio metrics save error: %s", e)

    if mode == "async":
        try:
            publish_speak(audio_url, audio_streaming_url, clean_reply, source, priority, req_id, stackchan_expr,
                          device_id=device_id)
        except Exception as e:
            logger.error("MQTT error: %s", e)
            raise HTTPException(status_code=502, detail=f"MQTT error: {e}")
        _record_ingest_metrics(mqtt_ms=round((time.monotonic() - _t_voicevox) * 1000))
        return {"requestId": req_id, "expression": stackchan_expr}

    asyncio.create_task(_deliver_pending_messages_after(
        clean_reply, source, priority, session_key=effective_session_key, speaker=speaker, device_id=device_id,
    ))
    _record_ingest_metrics(mqtt_ms=None)

    resp: dict = {
        "requestId": req_id,
        "deviceId": device_id,
        "transcript": transcript,
        "speaker": speaker,
        "reply": clean_reply,
        "expression": stackchan_expr,
        "audioUrl": audio_url,
    }
    if audio_streaming_url:
        resp["audioStreamingUrl"] = audio_streaming_url
    return resp


@app.post("/ingest-audio")
async def ingest_audio(
    file: UploadFile = File(...),
    system_prompt_append: str = Form(""),
    source: str = Form("stackchan"),
    priority: str = Form("normal"),
    request_id: str = Form(""),
    mode: str = Form("async"),
    session_key: str = Form(""),
    expression: str = Form(""),
    device_id: str = Form(""),
):
    """
    Receive audio from Stack-chan, run STT, call LLM, then deliver the reply.

    Form fields (all optional):
    - system_prompt_append: extra instructions appended to the base system prompt
    - source: label stored in the MQTT message (default: "stackchan")
    - priority: MQTT message priority (default: "normal")
    - request_id: caller-supplied idempotency key (auto-generated if omitted)
    - mode: "async" (default) publishes via MQTT; "sync" returns audioUrl in the response body only
    - session_key: conversation session identifier (defaults to device_id)
    - device_id: 話しかけられた台の stackchanId（省くと既定の台。古いファーム互換）
    - expression: default expression used when LLM reply does not include one (default: "neutral")
    """
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured")

    dev_id = _device_registry.resolve_device_id(device_id)
    # 会話の流れは台ごと。リビングで話した続きはキッチンの台には聞こえていない
    effective_session_key = session_key or dev_id
    req_id = request_id or str(uuid.uuid4())
    # file.read() は本体の受信完了までブロックするため、この区間 ≒ M5Stack からの
    # アップロード所要時間。録音完了後に一括送信している間は丸ごと待ち時間になる。
    _t_upload_start = time.monotonic()
    audio_bytes = await file.read()
    upload_ms = round((time.monotonic() - _t_upload_start) * 1000)
    filename = file.filename or "audio.wav"
    logger.info(
        "Received audio: filename=%s size=%d upload_ms=%d request_id=%s mode=%s device=%s session_key=%s",
        filename, len(audio_bytes), upload_ms, req_id, mode, dev_id, effective_session_key,
    )
    return await _process_ingest_audio(
        audio_bytes, filename,
        system_prompt_append=system_prompt_append, source=source, priority=priority,
        req_id=req_id, mode=mode, effective_session_key=effective_session_key,
        expression=expression, upload_ms=upload_ms, transport="batch", device_id=dev_id,
    )


@app.post("/ingest-audio-stream")
async def ingest_audio_stream(
    request: Request,
    audio_format: str = Query("pcm", description="pcm（生PCM）または wav"),
    sample_rate: int = Query(16000),
    channels: int = Query(1),
    bits: int = Query(16),
    system_prompt_append: str = Query(""),
    source: str = Query("stackchan"),
    priority: str = Query("normal"),
    request_id: str = Query(""),
    mode: str = Query("async"),
    session_key: str = Query(""),
    expression: str = Query(""),
    device_id: str = Query(""),
):
    """
    録音しながら送られてくる音声をチャンク単位で受け取り、揃った時点で /ingest-audio と
    同じパイプラインに流す。

    M5Stack 側が「録音完了 → 一括送信」ではなく「録音開始と同時に送信開始」にできるため、
    アップロード時間を録音時間の裏に隠せる。受信後の処理は /ingest-audio と完全に同一。

    Body: 音声データ本体（chunked transfer-encoding での逐次送信を想定）
      - audio_format=pcm: ヘッダなしの生 PCM。sample_rate/channels/bits から WAV を組み立てる
                          （WAV ヘッダは先頭にデータ長を持つため録音開始時点では書けない）
      - audio_format=wav: WAV をそのまま送る場合

    オプションは /ingest-audio と同じものをクエリパラメータで受け取る。
    """
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured")

    dev_id = _device_registry.resolve_device_id(device_id)
    # 会話の流れは台ごと。リビングで話した続きはキッチンの台には聞こえていない
    effective_session_key = session_key or dev_id
    req_id = request_id or str(uuid.uuid4())

    _t_recv_start = time.monotonic()
    _t_first_byte: float | None = None
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        if _t_first_byte is None:
            _t_first_byte = time.monotonic()
        chunks.append(chunk)
        total += len(chunk)
    raw = b"".join(chunks)

    if not raw:
        raise HTTPException(status_code=400, detail="audio body is empty")

    # 受信区間は録音と重なるため、batch の upload_ms とは意味が異なる
    # （録音時間を含む）。比較を誤らないよう transport 列で区別して記録する。
    recv_ms = round((time.monotonic() - _t_recv_start) * 1000)
    ttfb_ms = round(((_t_first_byte or _t_recv_start) - _t_recv_start) * 1000)

    if audio_format == "wav" or _audio_mod.looks_like_wav(raw):
        audio_bytes = raw
    else:
        audio_bytes = _audio_mod.pcm_to_wav(raw, sample_rate=sample_rate, channels=channels, bits=bits)

    logger.info(
        "Received audio (stream): format=%s raw=%d wav=%d chunks=%d recv_ms=%d ttfb_ms=%d"
        " request_id=%s mode=%s device=%s session_key=%s",
        audio_format, total, len(audio_bytes), len(chunks), recv_ms, ttfb_ms,
        req_id, mode, dev_id, effective_session_key,
    )
    return await _process_ingest_audio(
        audio_bytes, "audio.wav",
        system_prompt_append=system_prompt_append, source=source, priority=priority,
        req_id=req_id, mode=mode, effective_session_key=effective_session_key,
        expression=expression, upload_ms=recv_ms, transport="stream", device_id=dev_id,
    )
