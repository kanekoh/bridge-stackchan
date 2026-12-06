"""会話だけを OpenAI 互換の Chat Completions（Cerebras など）に送る経路。

なぜ: 声のやり取りでは LLM の待ち時間がそのまま体感になる。Cerebras の gpt-oss-120b は
OpenAI gpt-5.6-luna（Fast）の約3倍速く、道具の呼び出しも確実だった（2026-12-06 実測、
benchmark_chat_providers.py）。ただし無料枠は1分5回しか呼べず、Web 検索もない。

仕組み:
- 有効にすると（設定 chat_provider）、session_key のある呼び出しは用途を問わず
  会話の流れを自前の履歴（llm_history）で持つ。OpenAI に回す回も履歴を input として渡し、
  previous_response_id は使わない。どちらで返しても流れが1本につながるようにするため
- 速いプロバイダに送るのは purpose="chat" だけ。通知・記憶・作曲は今まで通り OpenAI
- 1分あたりの回数を手元で数え、1回の返事に要る分（_TURN_RESERVE）が残っていなければ
  最初から OpenAI に回す。途中で上限・429・失敗・Web 検索の要求に当たったら、
  そこまでの道具の呼び出しと結果ごと OpenAI に渡して続きを書かせる（道具を二度実行しない）
"""
import asyncio
import json
import logging
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from bridge.core.db import (
    _append_llm_history, _fetch_llm_history, _delete_llm_history,
    _get_session_data, _save_session, _get_setting, _get_display_tz,
)
from bridge.llm.persona import _build_datetime_stamp

logger = logging.getLogger(__name__)

# OpenAI 互換の Chat Completions を出しているプロバイダ。API キーは環境変数だけで持つ（DB に置かない）。
PROVIDERS: dict[str, dict] = {
    "cerebras": {"label": "Cerebras", "base_url": "https://api.cerebras.ai/v1", "key": "CEREBRAS_API_KEY"},
    "groq": {"label": "Groq", "base_url": "https://api.groq.com/openai/v1", "key": "GROQ_API_KEY"},
}

# 1回の返事に見込むリクエスト数。道具を1回使うと2往復になる
_TURN_RESERVE = 2
_RATE_WINDOW_SEC = 60.0
# 1往復の待ちの上限。ふだん 0.5 秒前後なので、これを超えたら OpenAI に回した方が早い
_REQUEST_TIMEOUT_SEC = 8.0
# 思考する gpt-oss は思考の分も出力上限に数えられる。足りないと本文が空になる
_MAX_COMPLETION_TOKENS = 1024
_MAX_ROUNDS = 5
# 履歴として送る件数の上限（発言と返事で1件ずつ）。要約が走るまでの保険
_HISTORY_LIMIT = 40

# VOICEVOX が読めず画面でも浮く絵文字を落とす。♪♡（U+2600 台）は今の OpenAI も出すので残す
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF✀-➿️‍]")


def _cfg_val(name: str):
    from bridge.llm.backends import _cfg_val as _v
    return _v(name)


@dataclass
class ProviderConfig:
    provider: str
    label: str
    base_url: str
    api_key: str
    model: str
    rpm: int
    effort: str | None


def resolve_config() -> ProviderConfig | None:
    """有効なら設定を返す。無効・キー未設定・知らないプロバイダなら None（今まで通り OpenAI だけ）。"""
    provider = (_get_setting("chat_provider", "") or _cfg_val("CHAT_PROVIDER") or "").strip().lower()
    if provider in ("", "off"):
        return None
    preset = PROVIDERS.get(provider)
    if preset is None:
        logger.warning("chat_provider: unknown provider %r, using OpenAI", provider)
        return None
    api_key = _cfg_val(preset["key"]) or ""
    if not api_key:
        logger.warning("chat_provider: %s is not set, using OpenAI", preset["key"])
        return None
    raw_rpm = (_get_setting("chat_provider_rpm", "") or str(_cfg_val("CHAT_PROVIDER_RPM") or "")).strip()
    try:
        rpm = max(1, int(raw_rpm))
    except ValueError:
        rpm = 5
    effort = (_get_setting("chat_provider_reasoning_effort", "") or _cfg_val("CHAT_PROVIDER_REASONING_EFFORT") or "").strip()
    return ProviderConfig(
        provider=provider,
        label=preset["label"],
        base_url=preset["base_url"].rstrip("/"),
        api_key=api_key,
        model=(_get_setting("chat_provider_model", "") or _cfg_val("CHAT_PROVIDER_MODEL") or "").strip(),
        rpm=rpm,
        effort=None if effort in ("", "default") else effort,
    )


# ── 1分あたりの回数（手元で数える） ────────────────────────────────────────────

_sent: dict[str, deque] = {}


def _window(provider: str, now: float) -> deque:
    q = _sent.setdefault(provider, deque())
    while q and now - q[0] >= _RATE_WINDOW_SEC:
        q.popleft()
    return q


def used_last_minute(provider: str) -> int:
    return len(_window(provider, time.monotonic()))


def _has_room(cfg: ProviderConfig, need: int) -> bool:
    return len(_window(cfg.provider, time.monotonic())) + need <= cfg.rpm


def _record_request(cfg: ProviderConfig) -> None:
    _window(cfg.provider, time.monotonic()).append(time.monotonic())


# ── 状況（デバッグ表示用） ────────────────────────────────────────────────────

@dataclass
class _Stats:
    served: int = 0
    fallback: dict[str, int] = field(default_factory=dict)
    last_route: str = ""
    last_at: str = ""


_stats = _Stats()


def _note_route(route: str, reason: str | None = None) -> None:
    if reason:
        _stats.fallback[reason] = _stats.fallback.get(reason, 0) + 1
    else:
        _stats.served += 1
    _stats.last_route = route if not reason else f"{route} ({reason})"
    _stats.last_at = datetime.now(timezone.utc).isoformat()


def status() -> dict:
    cfg = resolve_config()
    return {
        "enabled": cfg is not None,
        "provider": cfg.provider if cfg else None,
        "model": cfg.model if cfg else None,
        "rpm": cfg.rpm if cfg else None,
        "used_last_minute": used_last_minute(cfg.provider) if cfg else 0,
        "served": _stats.served,
        "fallback": dict(_stats.fallback),
        "last_route": _stats.last_route,
        "last_at": _stats.last_at,
    }


# ── 履歴 ─────────────────────────────────────────────────────────────────────

def _today_start_utc_iso() -> str:
    """設置場所のタイムゾーンで今日の0時（日付が変わったら流れを切る。OpenAI 経路と同じ）。"""
    tz = _get_display_tz()
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat()


def _load_history(session_key: str) -> list[dict]:
    return _fetch_llm_history(session_key, _today_start_utc_iso(), _HISTORY_LIMIT)


def _history_messages(rows: list[dict]) -> list[dict]:
    return [{"role": r["role"], "content": r["content"]} for r in rows]


async def _summarize_history(session_key: str, rows: list[dict], old_summary: str | None) -> None:
    """長くなった履歴を要約して llm_sessions.summary に置き、要約した分を消す。"""
    main_mod = sys.modules.get("main")
    http = getattr(main_mod, "_http_client", None)
    if http is None or not rows:
        return
    transcript = "\n".join(
        f"{'ユーザー' if r['role'] == 'user' else 'スタックちゃん'}: {r['content']}" for r in rows
    )
    prompt = (
        "次の会話を日本語で要約してください。重要な情報（タスク、約束、ユーザーの好み、"
        "進行中のトピック、決定事項）を含め、次回の会話で文脈として使えるように簡潔にまとめてください。\n\n"
        + (f"【これまでの要約】\n{old_summary}\n\n" if old_summary else "")
        + f"【会話】\n{transcript}"
    )
    model = (
        _get_setting("openai_responses_model_notify", "")
        or _get_setting("openai_responses_model", "")
        or _cfg_val("OPENAI_RESPONSES_MODEL")
    )
    try:
        resp = await http.post(
            _cfg_val("OPENAI_RESPONSES_BASE_URL").rstrip("/") + "/responses",
            json={"model": model, "input": prompt, "max_output_tokens": _cfg_val("SESSION_SUMMARY_MAX_TOKENS")},
            headers={"Authorization": f"Bearer {_cfg_val('OPENAI_API_KEY')}"},
        )
        resp.raise_for_status()
        data = resp.json()
        summary = data.get("output_text") or "".join(
            c.get("text", "") for item in data.get("output", []) for c in (item.get("content") or [])
            if c.get("type") == "output_text"
        )
    except Exception as e:  # noqa: BLE001
        logger.error("History summarization failed: session_key=%s error=%s", session_key, e)
        return
    if not summary:
        return
    _save_session(session_key=session_key, response_id=None, char_count_in=0, char_count_out=0, summary=summary)
    _delete_llm_history(session_key, rows[-1]["id"])
    logger.info("History summarized: session_key=%s rows=%d summary_len=%d", session_key, len(rows), len(summary))


# ── 形式の変換 ────────────────────────────────────────────────────────────────

def to_chat_tools(responses_tools: list[dict]) -> list[dict]:
    """Responses 形式 {type, name, description, parameters} → Chat Completions 形式。"""
    out = []
    for t in responses_tools:
        if t.get("type") != "function":
            continue
        out.append({"type": "function", "function": {k: t[k] for k in ("name", "description", "parameters") if k in t}})
    return out


def to_responses_input(messages: list[dict]) -> list[dict]:
    """Chat Completions の messages（system を除く）→ Responses の input。

    道具の呼び出しと結果も function_call / function_call_output として渡すので、
    OpenAI は実行済みの道具をもう一度呼ばずに続きを書ける（2026-12-06 確認）。
    """
    items: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": m.get("tool_call_id"), "output": m.get("content") or ""})
            continue
        if role == "assistant" and m.get("tool_calls"):
            if m.get("content"):
                items.append({"role": "assistant", "content": m["content"]})
            for c in m["tool_calls"]:
                fn = c.get("function") or {}
                items.append({
                    "type": "function_call", "call_id": c.get("id"),
                    "name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}",
                })
            continue
        items.append({"role": role, "content": m.get("content") or ""})
    return items


def clean_reply(text: str) -> str:
    return _EMOJI_RE.sub("", text or "").strip()


# ── Chat Completions の往復 ───────────────────────────────────────────────────

class _HandOff(Exception):
    """ここから先は OpenAI に任せる。messages はそこまでの流れ（実行済みの道具を含む）。"""

    def __init__(self, reason: str, messages: list[dict], web_search: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.messages = messages
        self.web_search = web_search


def _round_stats(data: dict, api_ms: int, tool_ms: int | None, called: list[str]) -> dict:
    usage = data.get("usage") or {}
    return {
        "api_ms": api_ms,
        "tool_ms": tool_ms,
        "tier": None,
        "in": usage.get("prompt_tokens"),
        "cached": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        "out": usage.get("completion_tokens"),
        "reasoning": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        "called": called,
    }


async def _run_chat_completions(
    cfg: ProviderConfig, messages: list[dict], tools: list[dict],
    notify_ctx: dict, purpose: str, session_key: str,
) -> str:
    from bridge.llm.backends import _log_llm_breakdown

    main_mod = sys.modules.get("main")
    http = getattr(main_mod, "_http_client", None)
    execute_tool = getattr(main_mod, "_execute_tool", None)
    if http is None or execute_tool is None:
        raise _HandOff("not_ready", messages)

    url = cfg.base_url + "/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}"}
    rounds: list[dict] = []
    t_start = time.monotonic()
    for i in range(_MAX_ROUNDS):
        # 2往復目以降で上限に当たったら、ここまでの流れごと OpenAI へ
        if i > 0 and not _has_room(cfg, 1):
            raise _HandOff("rate_limit_local", messages)
        payload: dict = {"model": cfg.model, "messages": messages, "max_completion_tokens": _MAX_COMPLETION_TOKENS}
        if tools:
            payload["tools"] = tools
        if cfg.effort:
            payload["reasoning_effort"] = cfg.effort
        _record_request(cfg)
        t_api = time.monotonic()
        try:
            resp = await http.post(url, json=payload, headers=headers, timeout=_REQUEST_TIMEOUT_SEC)
        except httpx.TimeoutException:
            raise _HandOff("timeout", messages)
        except httpx.HTTPError as e:
            raise _HandOff(f"error:{type(e).__name__}", messages)
        api_ms = round((time.monotonic() - t_api) * 1000)
        if resp.status_code == 429:
            raise _HandOff("http_429", messages)
        if not resp.is_success:
            logger.error("%s HTTP %d: body=%s", cfg.label, resp.status_code, resp.text[:300])
            raise _HandOff(f"http_{resp.status_code}", messages)
        try:
            data = resp.json()
            msg = (data.get("choices") or [{}])[0].get("message") or {}
        except (ValueError, AttributeError):
            raise _HandOff("bad_response", messages)

        calls = msg.get("tool_calls") or []
        names = [(c.get("function") or {}).get("name", "") for c in calls]
        if not calls:
            rounds.append(_round_stats(data, api_ms, None, []))
            _log_llm_breakdown(purpose, f"{cfg.provider}:{cfg.model}", session_key, rounds,
                               round((time.monotonic() - t_start) * 1000))
            reply = clean_reply(msg.get("content") or "")
            if not reply:
                raise _HandOff("empty_reply", messages)
            return reply
        # Web 検索はこのプロバイダにはない。頼まれたら（ほかの道具は実行せずに）OpenAI で検索させる
        if "request_web_search" in names:
            rounds.append(_round_stats(data, api_ms, None, names))
            raise _HandOff("web_search", messages, web_search=True)

        messages = messages + [{"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls}]
        t_tool = time.monotonic()
        for c in calls:
            fn = c.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = await execute_tool(fn.get("name", ""), args, notify_ctx)
            messages.append({"role": "tool", "tool_call_id": c.get("id"),
                             "content": json.dumps(result, ensure_ascii=False)})
        rounds.append(_round_stats(data, api_ms, round((time.monotonic() - t_tool) * 1000), names))

    raise _HandOff("loop_exceeded", messages)


# ── 入口 ─────────────────────────────────────────────────────────────────────

async def chat(
    cfg: ProviderConfig,
    text: str,
    speaker: str | None,
    system_prompt_append: str,
    session_key: str,
    notify_context: dict | None,
    use_functions: bool,
    purpose: str,
) -> str:
    """chat_with_llm から呼ばれる。会話は速いプロバイダ、それ以外と退避は OpenAI。履歴は自前。"""
    from bridge.llm.backends import OpenAIResponsesBackend, build_instruction_parts, function_tools

    history_on = bool(session_key) and not _cfg_val("DISABLE_SESSION_HISTORY")
    rows = _load_history(session_key) if history_on else []
    history = _history_messages(rows)
    user_content = f"[話者: {speaker}] {text}" if speaker else text
    # 日時は発言の先頭（instructions に入れるとキャッシュが外れる）。履歴には付けずに残す
    stamped = f"{_build_datetime_stamp()}\n{user_content}"
    notify_ctx: dict = notify_context if notify_context is not None else {}

    reply: str | None = None
    openai_input: list[dict] | None = None
    if purpose == "chat":
        if _has_room(cfg, _TURN_RESERVE):
            web_search = bool(_cfg_val("OPENAI_RESPONSES_WEB_SEARCH")) and use_functions and not _cfg_val("DISABLE_TOOLS")
            parts = [p for _, p in build_instruction_parts(
                speaker=speaker, purpose=purpose, system_prompt_append=system_prompt_append,
                web_search_on_demand=web_search,
            )]
            summary = _get_session_data(session_key).summary if session_key else None
            if summary:
                parts.append(f"【過去の会話の要約】\n{summary}")
            tools = function_tools(use_functions)
            if web_search:
                req = getattr(sys.modules.get("main"), "_REQUEST_WEB_SEARCH_TOOL", None)
                if req:
                    tools = tools + [req]
            messages = [{"role": "system", "content": "\n\n".join(parts)}, *history,
                        {"role": "user", "content": stamped}]
            try:
                reply = await _run_chat_completions(
                    cfg, messages, to_chat_tools(tools), notify_ctx, purpose, session_key,
                )
                _note_route(cfg.provider)
            except _HandOff as h:
                logger.warning("Chat provider %s handed off to OpenAI: reason=%s session_key=%s",
                               cfg.provider, h.reason, session_key or "(none)")
                _note_route("openai", h.reason)
                openai_input = to_responses_input(h.messages)
                if h.web_search:
                    notify_ctx["enable_web_search"] = True
        else:
            logger.info("Chat provider %s: %d/%d requests in the last minute, using OpenAI",
                        cfg.provider, used_last_minute(cfg.provider), cfg.rpm)
            _note_route("openai", "rate_limit_local")

    if reply is None:
        if openai_input is None:
            openai_input = [*history, {"role": "user", "content": stamped}]
        reply = await OpenAIResponsesBackend().chat(
            text, None, speaker, system_prompt_append, session_key, notify_ctx, use_functions, purpose,
            input_items=openai_input,
        )

    if history_on:
        _append_llm_history(session_key, "user", user_content)
        _append_llm_history(session_key, "assistant", reply)
        total = sum(len(r["content"]) for r in rows) + len(user_content) + len(reply)
        if total >= _cfg_val("SESSION_SUMMARY_THRESHOLD"):
            done = _load_history(session_key)
            old = _get_session_data(session_key).summary
            asyncio.create_task(_summarize_history(session_key, done, old))
    return reply
