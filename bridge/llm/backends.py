"""LLM Backend Protocol and implementations (OpenClaw, OpenAI Responses)."""
import asyncio
import json
import logging
import sys
import time
from datetime import datetime
from typing import Protocol

import bridge.config as _cfg
from bridge.core.expression import _STACKCHAN_SYSTEM_PROMPT
from bridge.core.db import (
    _SessionData, _get_session_data, _save_session, _summarize_and_reset_session,
    _get_setting,
)
from bridge.llm.persona import (
    _build_datetime_context, _build_location_context, _build_birthday_context,
    _build_datetime_stamp, DATETIME_RULE,
    _build_family_context, _build_memory_context,
)

logger = logging.getLogger(__name__)


def _get_main():
    """Return the main module (lazy lookup to avoid circular import)."""
    return sys.modules.get("main")


def _cfg_val(name: str):
    """Get a config value from main module (allows test patching) or fall back to bridge.config."""
    main_mod = _get_main()
    if main_mod is not None and hasattr(main_mod, name):
        return getattr(main_mod, name)
    return getattr(_cfg, name)


# reasoning.effort を受け付けるモデルの接頭辞。
# ここに載っていないと effort を送らず API 側の既定（medium）で動くため、
# 新しい世代を足したときは必ず追加する（遅くなり、隠れ推論トークンの分だけ高くなる）。
_REASONING_MODEL_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


def _supports_reasoning_effort(model: str) -> bool:
    """reasoning.effort パラメータを受け付けるモデルか（非対応モデルに送ると 400 エラーになる）。"""
    return model.startswith(_REASONING_MODEL_PREFIXES)


# ホスト型ツール web_search_preview に対応しないモデル。
# 付けたまま送ると 400 になるため、送信前に落とす。
# 2026-10 現在、選択肢に残したモデル（gpt-6-luna / gpt-5.6-luna）はどちらも対応するため空。
# 非対応モデルを選べるようにするときはここに足す。
_NO_WEB_SEARCH_MODELS: tuple[str, ...] = ()


def _supports_web_search(model: str) -> bool:
    return not model.startswith(_NO_WEB_SEARCH_MODELS)


# 記憶抽出は JSON を組み立てるため、会話用の出力上限では途中で切れて
# パースに失敗する。1日分をまとめて処理するので余裕を持たせる。
_MEMORY_MAX_OUTPUT_TOKENS = 4000


def _resolve_model(purpose: str) -> str:
    """用途に応じて使うモデルを決める。

    purpose="notify" は地震・天気・タイマーなどの短い一言生成。ツールも会話履歴も
    使わないため、会話用より安いモデルで足りる。
    purpose="memory" は会話ログからの記憶抽出。1日1回しか走らずコスト差が無視
    できる一方、hide_from の判断を誤るとサプライズが漏れるため安さより確実さを取る。
    purpose="compose" は歌の作曲。長い JSON を破綻なく組み立てる必要があり、
    安いモデルだと楽譜が通らず作り直しが増えるので会話用以上を推奨。
    いずれも未設定なら会話用にフォールバックする。
    """
    chat_model = _get_setting("openai_responses_model", "") or _cfg_val("OPENAI_RESPONSES_MODEL")
    if purpose == "notify":
        return _get_setting("openai_responses_model_notify", "") or chat_model
    if purpose == "memory":
        return _get_setting("openai_responses_model_memory", "") or chat_model
    if purpose == "compose":
        return _get_setting("openai_responses_model_compose", "") or chat_model
    return chat_model


def _resolve_service_tier(purpose: str) -> str | None:
    """Fast モードで送るなら "fast"、通常なら None（service_tier を送らない）。

    Fast は料金が2倍なので、待ち時間がそのまま体感になる会話（purpose=chat）だけに付ける。
    通知・記憶・作曲は待たせても困らないため、設定が fast でも通常のまま。
    """
    if purpose != "chat":
        return None
    tier = _get_setting("openai_responses_service_tier", "") or _cfg_val("OPENAI_RESPONSES_SERVICE_TIER")
    return "fast" if tier == "fast" else None


def _round_stats(data: dict, api_ms: int, tool_ms: int | None) -> dict:
    """1往復ぶんの内訳。どこで時間を使っているかをログから追えるようにする。"""
    usage = data.get("usage") or {}
    called = []
    for item in data.get("output") or []:
        kind = item.get("type")
        if kind == "function_call":
            called.append(item.get("name") or "?")
        elif kind and kind.endswith("_call"):  # web_search_call など API 側で動いた道具
            called.append(kind)
    return {
        "api_ms": api_ms,
        "tool_ms": tool_ms,
        "tier": data.get("service_tier"),
        "in": usage.get("input_tokens"),
        "cached": (usage.get("input_tokens_details") or {}).get("cached_tokens"),
        "out": usage.get("output_tokens"),
        "reasoning": (usage.get("output_tokens_details") or {}).get("reasoning_tokens"),
        "called": called,
    }


def _log_llm_breakdown(purpose: str, model: str, session_key: str | None, rounds: list[dict], total_ms: int) -> None:
    """返答1回ぶんのまとめ。往復回数・API の待ち・道具の実行・トークン・処理された tier。"""
    api_total = sum(r["api_ms"] for r in rounds)
    tool_total = sum(r["tool_ms"] or 0 for r in rounds)
    logger.info(
        "LLM breakdown: purpose=%s model=%s session_key=%s rounds=%d total_ms=%d api_ms=%d "
        "tool_ms=%d other_ms=%d tiers=%s per_round=%s",
        purpose, model, session_key or "(none)", len(rounds), total_ms, api_total, tool_total,
        total_ms - api_total - tool_total,
        ",".join(str(r["tier"]) for r in rounds),
        json.dumps(rounds, ensure_ascii=False),
    )


def _resolve_max_output_tokens(purpose: str):
    """記憶抽出と作曲は出力上限を広げる（JSON が途中で切れると全滅するため）。"""
    configured = _cfg_val("OPENAI_RESPONSES_MAX_OUTPUT_TOKENS")
    if purpose in ("memory", "compose"):
        if configured is None:
            return _MEMORY_MAX_OUTPUT_TOKENS
        return max(int(configured), _MEMORY_MAX_OUTPUT_TOKENS)
    return configured


def _is_stale_session(updated_at: str | None) -> bool:
    """最後の更新が今日でなければ True（設置場所のタイムゾーンで判定）。"""
    if not updated_at:
        return False
    from bridge.core.db import _get_display_tz
    tz = _get_display_tz()
    try:
        last = datetime.fromisoformat(updated_at)
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=tz)
    return last.astimezone(tz).date() != datetime.now(tz).date()


def build_instruction_parts(
    *, speaker: str | None = None, purpose: str = "chat",
    system_prompt_append: str = "", web_search_on_demand: bool = False,
) -> list[tuple[str, str]]:
    """LLM に渡す instructions を (名前, 本文) の並びで組み立てる。

    デバッグ画面が実際に送っている内容とズレないよう、組み立てはここに集約し、
    バックエンドもデバッグ用 API も同じ関数を通す。
    """
    parts: list[tuple[str, str]] = [
        ("system_prompt", _STACKCHAN_SYSTEM_PROMPT),
        # 日時の値そのものは発言の先頭に付ける（キャッシュを壊さないため。persona.DATETIME_RULE 参照）
        ("datetime_rule", DATETIME_RULE),
    ]
    fam = _build_family_context()
    if fam:
        parts.append(("family", fam))
    # 通知の一言生成では記憶を持ち出さない（会話のときだけ）
    if purpose != "notify":
        mem = _build_memory_context(speaker)
        if mem:
            parts.append(("memory", mem))
    loc = _build_location_context()
    if loc:
        parts.append(("location", loc))
    bd = _build_birthday_context()
    if bd:
        parts.append(("birthday", bd))
    if web_search_on_demand:
        parts.append(("web_search_guide",
            "Web検索ガイドライン:\n"
            "- 雑談・感情表現・既に知っている内容ではWeb検索を使わない\n"
            "- 「最新」「今日」「いま」「天気」「ニュース」など現在の情報が必要なときだけ "
            "request_web_search を呼ぶ"))
    if system_prompt_append:
        parts.append(("system_prompt_append", system_prompt_append))
    return parts


def function_tools(use_functions: bool) -> list[dict]:
    """会話で LLM に渡す自前の道具（Responses 形式）。Web 検索は経路ごとに足す。

    OpenAI と Chat Completions（chat_provider）の両方が同じものを渡すため、ここに集める。
    """
    if not use_functions or _cfg_val("DISABLE_TOOLS"):
        return []
    main_mod = _get_main()
    tools: list[dict] = []
    for name in ("_TIMER_TOOLS", "_WEATHER_TOOLS"):
        tools.extend(getattr(main_mod, name, []))
    if _cfg_val("CALENDAR_ENABLED"):
        tools.extend(getattr(main_mod, "_CALENDAR_TOOLS", []))
    for name in ("_MESSAGE_TOOLS", "_MEMORY_TOOLS", "_SONG_TOOLS", "_CAPTURE_TOOLS"):
        tools.extend(getattr(main_mod, name, []))
    if _cfg_val("P2PQUAKE_ENABLED"):
        tools.extend(getattr(main_mod, "_ALERT_TOOLS", []))
    return tools


class LLMBackend(Protocol):
    async def chat(
        self,
        text: str,
        audio: bytes | None,
        speaker: str | None,
        system_prompt_append: str,
        session_key: str,
        notify_context: dict | None,
        use_functions: bool,
        purpose: str = "chat",
    ) -> str: ...


class OpenClawResponsesBackend:
    async def chat(
        self,
        text: str,
        audio: bytes | None,
        speaker: str | None,
        system_prompt_append: str,
        session_key: str,
        notify_context: dict | None,
        use_functions: bool,
        purpose: str = "chat",
    ) -> str:
        main_mod = _get_main()
        _http_client = getattr(main_mod, "_http_client", None)
        _handle_function_calls = getattr(main_mod, "_handle_function_calls", None)
        _TIMER_TOOLS = getattr(main_mod, "_TIMER_TOOLS", [])
        _WEATHER_TOOLS = getattr(main_mod, "_WEATHER_TOOLS", [])
        _CALENDAR_TOOLS = getattr(main_mod, "_CALENDAR_TOOLS", [])
        _MESSAGE_TOOLS = getattr(main_mod, "_MESSAGE_TOOLS", [])
        _ALERT_TOOLS = getattr(main_mod, "_ALERT_TOOLS", [])
        _MEMORY_TOOLS = getattr(main_mod, "_MEMORY_TOOLS", [])
        _SONG_TOOLS = getattr(main_mod, "_SONG_TOOLS", [])
        _CAPTURE_TOOLS = getattr(main_mod, "_CAPTURE_TOOLS", [])

        OPENCLAW_BASE_URL = _cfg_val("OPENCLAW_BASE_URL")
        OPENCLAW_GATEWAY_TOKEN = _cfg_val("OPENCLAW_GATEWAY_TOKEN")
        OPENCLAW_SESSION_KEY = _cfg_val("OPENCLAW_SESSION_KEY")
        OPENCLAW_MODEL = _cfg_val("OPENCLAW_MODEL")  # OpenClaw はモデル切替の対象外
        OPENCLAW_MAX_OUTPUT_TOKENS = _cfg_val("OPENCLAW_MAX_OUTPUT_TOKENS")
        CALENDAR_ENABLED = _cfg_val("CALENDAR_ENABLED")
        P2PQUAKE_ENABLED = _cfg_val("P2PQUAKE_ENABLED")

        url = OPENCLAW_BASE_URL.rstrip("/") + "/responses"
        headers: dict = {
            "Content-Type": "application/json",
            "x-openclaw-scopes": "operator.read,operator.write",
        }
        if OPENCLAW_GATEWAY_TOKEN:
            headers["Authorization"] = f"Bearer {OPENCLAW_GATEWAY_TOKEN}"
        effective_session = session_key or OPENCLAW_SESSION_KEY
        if effective_session:
            headers["x-openclaw-session-key"] = effective_session

        user_input: str | list = f"[話者: {speaker}] {text}" if speaker else text
        instructions_parts = [_build_datetime_context()]
        fam_ctx = _build_family_context()
        if fam_ctx:
            instructions_parts.append(fam_ctx)
        # 通知の一言生成では記憶を持ち出さない（会話のときだけ）
        if purpose != "notify":
            mem_ctx = _build_memory_context(speaker)
            if mem_ctx:
                instructions_parts.append(mem_ctx)
        loc_ctx = _build_location_context()
        if loc_ctx:
            instructions_parts.append(loc_ctx)
        birthday_ctx = _build_birthday_context()
        if birthday_ctx:
            instructions_parts.append(birthday_ctx)
        if system_prompt_append:
            instructions_parts.append(system_prompt_append)
        tools = list(_TIMER_TOOLS) if use_functions else []
        if use_functions:
            tools.extend(_WEATHER_TOOLS)
        if use_functions and CALENDAR_ENABLED:
            tools.extend(_CALENDAR_TOOLS)
        if use_functions:
            tools.extend(_MESSAGE_TOOLS)
        if use_functions:
            tools.extend(_MEMORY_TOOLS)
        if use_functions:
            tools.extend(_SONG_TOOLS)
        if use_functions:
            tools.extend(_CAPTURE_TOOLS)
        if use_functions and P2PQUAKE_ENABLED:
            tools.extend(_ALERT_TOOLS)

        logger.info(
            "OpenClaw request: url=%s model=%s session_key=%s",
            url, OPENCLAW_MODEL, OPENCLAW_SESSION_KEY or "(none)",
        )

        for _ in range(5):  # Function calling ループ（最大 5 回）
            payload: dict = {
                "model": OPENCLAW_MODEL,
                "input": user_input,
                "instructions": "\n\n".join(instructions_parts),
            }
            if OPENCLAW_MAX_OUTPUT_TOKENS is not None:
                payload["max_output_tokens"] = OPENCLAW_MAX_OUTPUT_TOKENS
            if tools:
                payload["tools"] = tools
            try:
                resp = await _http_client.post(url, json=payload, headers=headers)
                if not resp.is_success:
                    logger.error("OpenClaw HTTP %d: body=%s", resp.status_code, resp.text[:500])
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                logger.error("OpenClaw error detail: type=%s message=%s", type(e).__name__, e)
                raise

            output = data.get("output", [])
            function_outputs = await _handle_function_calls(output, notify_context or {})
            if function_outputs is None:
                if "output_text" in data:
                    return data["output_text"]
                for item in output:
                    for content in item.get("content", []):
                        if content.get("type") == "output_text":
                            return content["text"]
                raise RuntimeError(f"OpenClaw response に返答テキストが見つかりません: {data}")
            user_input = function_outputs

        raise RuntimeError("OpenClaw function calling loop exceeded max iterations")


class OpenAIResponsesBackend:
    async def chat(
        self,
        text: str,
        audio: bytes | None,
        speaker: str | None,
        system_prompt_append: str,
        session_key: str,
        notify_context: dict | None,
        use_functions: bool,
        purpose: str = "chat",
        *,
        input_items: list | None = None,
    ) -> str:
        """input_items を渡すと履歴を OpenAI に預けない（previous_response_id を読まず保存もしない）。

        会話の流れを自前で持つ経路（chat_provider）が、履歴・今回の発言・途中までの道具の
        呼び出しと結果を Responses の input にして渡す。日時の付与も呼び出し側で済んでいる。
        """
        stateless = input_items is not None
        main_mod = _get_main()
        _http_client = getattr(main_mod, "_http_client", None)
        _handle_function_calls = getattr(main_mod, "_handle_function_calls", None)
        _REQUEST_WEB_SEARCH_TOOL = getattr(main_mod, "_REQUEST_WEB_SEARCH_TOOL", None)

        OPENAI_RESPONSES_BASE_URL = _cfg_val("OPENAI_RESPONSES_BASE_URL")
        OPENAI_API_KEY = _cfg_val("OPENAI_API_KEY")
        OPENAI_RESPONSES_MODEL = _resolve_model(purpose)
        OPENAI_RESPONSES_MAX_OUTPUT_TOKENS = _resolve_max_output_tokens(purpose)
        OPENAI_RESPONSES_REASONING_EFFORT = _get_setting("openai_responses_reasoning_effort", "") or _cfg_val("OPENAI_RESPONSES_REASONING_EFFORT")
        service_tier = _resolve_service_tier(purpose)
        OPENAI_RESPONSES_WEB_SEARCH = _cfg_val("OPENAI_RESPONSES_WEB_SEARCH")
        OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND = _cfg_val("OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND")
        OPENAI_RESPONSES_WEB_SEARCH_TOOL = _cfg_val("OPENAI_RESPONSES_WEB_SEARCH_TOOL")
        DISABLE_SESSION_HISTORY = _cfg_val("DISABLE_SESSION_HISTORY")
        DISABLE_TOOLS = _cfg_val("DISABLE_TOOLS")
        SESSION_SUMMARY_THRESHOLD = _cfg_val("SESSION_SUMMARY_THRESHOLD")

        url = OPENAI_RESPONSES_BASE_URL.rstrip("/") + "/responses"
        headers: dict = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}",
        }

        user_input: str | list = f"[話者: {speaker}] {text}" if speaker else text
        # 毎分変わる日時は instructions ではなく発言の先頭へ。手前がすべてキャッシュに乗る
        user_input = f"{_build_datetime_stamp()}\n{user_input}"
        if stateless:
            user_input = list(input_items or [])

        # _handle_function_calls から enable_web_search フラグを書き戻すため、ここで必ず辞書化する
        notify_ctx: dict = notify_context if notify_context is not None else {}

        instructions_parts = [p for _, p in build_instruction_parts(
            speaker=speaker, purpose=purpose,
            system_prompt_append=system_prompt_append,
            web_search_on_demand=bool(OPENAI_RESPONSES_WEB_SEARCH and OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND),
        )]

        session = _get_session_data(session_key) if session_key else _SessionData(None, 0, 0, None)
        previous_response_id = session.response_id if not (DISABLE_SESSION_HISTORY or stateless) else None

        # 日付が変わったら会話チェーンを切る。
        # instructions は毎回作り直され、previous_response_id を使っても
        # 古い instructions は引き継がれない。しかし会話の本文は残るため、
        # 前日の「今日は土曜だよ」「今日は誕生日だね」といったやり取りが
        # 生きたまま参照され、新しい【現在の日時】より優先されてしまう。
        # 要約は previous_response_id が無いときに注入されるので文脈は残る。
        if previous_response_id and _is_stale_session(session.updated_at):
            logger.info(
                "Session chain reset: date changed (session_key=%s last_updated=%s)",
                session_key, session.updated_at,
            )
            previous_response_id = None

        # previous_response_id がない（新規 or リセット後）かつサマリがあれば過去の文脈として注入
        if not previous_response_id and session.summary:
            instructions_parts.append(
                f"【過去の会話の要約】\n{session.summary}"
            )

        tools = function_tools(use_functions)
        # use_functions=False は「道具なしで一言返す」意味なので Web 検索も付けない。
        # 通知の一言生成に検索は不要で、非対応モデルでは 400 の原因にもなる。
        if (
            OPENAI_RESPONSES_WEB_SEARCH
            and not DISABLE_TOOLS
            and use_functions
            and _supports_web_search(OPENAI_RESPONSES_MODEL)
        ):
            if OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND:
                if _REQUEST_WEB_SEARCH_TOOL:
                    tools.append(_REQUEST_WEB_SEARCH_TOOL)
            else:
                tools.append({"type": OPENAI_RESPONSES_WEB_SEARCH_TOOL})

        logger.info(
            "OpenAI Responses request: purpose=%s model=%s service_tier=%s session_key=%s "
            "previous_response_id=%s char_in=%d char_out=%d has_summary=%s web_search=%s on_demand=%s "
            "instructions_chars=%d tools=%d tools_chars=%d",
            purpose, OPENAI_RESPONSES_MODEL, service_tier or "default", session_key or "(none)",
            previous_response_id or "(none)",
            session.char_count_in, session.char_count_out, bool(session.summary),
            OPENAI_RESPONSES_WEB_SEARCH, OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND,
            len("\n\n".join(instructions_parts)), len(tools), len(json.dumps(tools, ensure_ascii=False)),
        )

        _t_start = time.monotonic()
        rounds: list[dict] = []
        for _ in range(5):  # Function calling ループ（最大 5 回）
            # ON_DEMAND モードで LLM が前ターンに request_web_search を呼んでいたら、
            # ここで本物の web_search_preview に差し替える（Pass 2 への昇格）
            if (
                OPENAI_RESPONSES_WEB_SEARCH
                and OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND
                and notify_ctx.get("enable_web_search")
            ):
                tools = [t for t in tools if t.get("name") != "request_web_search"]
                if (
                    _supports_web_search(OPENAI_RESPONSES_MODEL)
                    and not any(t.get("type") == OPENAI_RESPONSES_WEB_SEARCH_TOOL for t in tools)
                ):
                    tools.append({"type": OPENAI_RESPONSES_WEB_SEARCH_TOOL})
                    logger.info("Web search promoted to Pass 2")
                notify_ctx["enable_web_search"] = False  # 多重昇格防止

            payload: dict = {
                "model": OPENAI_RESPONSES_MODEL,
                "input": user_input,
                "instructions": "\n\n".join(instructions_parts),
            }
            if previous_response_id:
                payload["previous_response_id"] = previous_response_id
            if OPENAI_RESPONSES_MAX_OUTPUT_TOKENS is not None:
                payload["max_output_tokens"] = OPENAI_RESPONSES_MAX_OUTPUT_TOKENS
            if OPENAI_RESPONSES_REASONING_EFFORT and _supports_reasoning_effort(OPENAI_RESPONSES_MODEL):
                payload["reasoning"] = {"effort": OPENAI_RESPONSES_REASONING_EFFORT}
            if service_tier:
                payload["service_tier"] = service_tier
            if tools:
                payload["tools"] = tools

            _t_api = time.monotonic()
            try:
                resp = await _http_client.post(url, json=payload, headers=headers)

                # previous_response_id が壊れた状態（未解決の function_call が残っている）の場合、
                # リセットして同じ入力で再試行する。会話の連続性は失われるが処理は継続できる。
                # 注意: function_call_output 送信中（user_input がリスト）はリセットしない。
                #       そこで 400 が出るのは call_id の不一致など別の問題であり、
                #       リセットすると function_call_output だけが残って状況が悪化する。
                if (
                    resp.status_code == 400
                    and previous_response_id
                    and isinstance(user_input, str)
                    and "tool" in resp.text.lower()
                ):
                    logger.warning(
                        "previous_response_id has unresolved function call, resetting and retrying: "
                        "session_key=%s previous_response_id=%s",
                        session_key, previous_response_id,
                    )
                    previous_response_id = None
                    payload.pop("previous_response_id", None)
                    resp = await _http_client.post(url, json=payload, headers=headers)

                if not resp.is_success:
                    logger.error("OpenAI Responses HTTP %d: body=%s", resp.status_code, resp.text[:500])
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                logger.error("OpenAI Responses error: type=%s message=%s", type(e).__name__, e)
                raise

            # 混雑時、Fast は通常処理に落とされることがある（その回は通常料金）。
            # gpt-5.6 以前は Fast で処理されると "priority" が返る。落ちたら "default"。
            if service_tier and data.get("service_tier") not in ("fast", "priority"):
                logger.warning(
                    "Fast mode requested but served as service_tier=%s (model=%s)",
                    data.get("service_tier"), OPENAI_RESPONSES_MODEL,
                )

            api_ms = round((time.monotonic() - _t_api) * 1000)

            response_id = data.get("id")
            output = data.get("output", [])
            _t_tool = time.monotonic()
            function_outputs = await _handle_function_calls(output, notify_ctx)
            tool_ms = round((time.monotonic() - _t_tool) * 1000) if function_outputs is not None else None
            rounds.append(_round_stats(data, api_ms, tool_ms))

            if function_outputs is None:
                # 最終テキストレスポンス → ここでのみ DB に保存する
                # （function_call の中間レスポンス ID を保存すると次回の会話で 400 エラーになるため）
                reply_text = data.get("output_text") or ""
                if not reply_text:
                    for item in output:
                        for content in item.get("content", []):
                            if content.get("type") == "output_text":
                                reply_text = content["text"]
                                break
                        if reply_text:
                            break
                _log_llm_breakdown(
                    purpose, OPENAI_RESPONSES_MODEL, session_key, rounds,
                    round((time.monotonic() - _t_start) * 1000),
                )
                if not reply_text:
                    raise RuntimeError(f"OpenAI Responses response に返答テキストが見つかりません: {data}")

                if session_key and not stateless:
                    new_in  = session.char_count_in  + len(text)
                    new_out = session.char_count_out + len(reply_text)
                    _save_session(
                        session_key=session_key,
                        response_id=response_id,
                        char_count_in=new_in,
                        char_count_out=new_out,
                        summary=session.summary,
                    )
                    logger.info(
                        "Session saved: session_key=%s response_id=%s char_in=%d char_out=%d total=%d",
                        session_key, response_id, new_in, new_out, new_in + new_out,
                    )
                    # 閾値を超えたら要約してリセット（次回リクエストからクリーンな状態になる）
                    if response_id and (new_in + new_out) >= SESSION_SUMMARY_THRESHOLD:
                        logger.info(
                            "Session char threshold reached (%d >= %d), summarizing: session_key=%s",
                            new_in + new_out, SESSION_SUMMARY_THRESHOLD, session_key,
                        )
                        asyncio.create_task(_summarize_and_reset_session(session_key, response_id))

                return reply_text

            # Function call あり → ループ内での previous_response_id を更新して継続
            # （DB には保存しない。function_call の未解決状態を DB に残さないため）
            if response_id:
                previous_response_id = response_id
            user_input = function_outputs

        raise RuntimeError("OpenAI Responses function calling loop exceeded max iterations")


_BACKENDS: dict[str, LLMBackend] = {
    "openclaw": OpenClawResponsesBackend(),
    "openai": OpenAIResponsesBackend(),
}


async def chat_with_openclaw(
    text: str,
    speaker: str | None = None,
    system_prompt_append: str = "",
    notify_context: dict | None = None,
    use_functions: bool = True,
    purpose: str = "chat",
) -> str:
    return await _BACKENDS["openclaw"].chat(
        text, None, speaker, system_prompt_append, "", notify_context, use_functions, purpose
    )


async def chat_with_openai_responses(
    text: str,
    speaker: str | None = None,
    system_prompt_append: str = "",
    session_key: str = "",
    notify_context: dict | None = None,
    use_functions: bool = True,
    purpose: str = "chat",
) -> str:
    return await _BACKENDS["openai"].chat(
        text, None, speaker, system_prompt_append, session_key, notify_context, use_functions, purpose
    )


async def chat_with_llm(
    text: str,
    speaker: str | None = None,
    system_prompt_append: str = "",
    session_key: str = "",
    notify_context: dict | None = None,
    use_functions: bool = True,
    purpose: str = "chat",
) -> str:
    """Dispatch to the configured LLM backend (LLM_BACKEND env).

    notify_context: {"session_key": str, "slack_channel": str | None}
    use_functions: False にすると Function Calling ツールを含めない（タイマー発火時など）
    purpose: "notify" にすると通知用の安いモデルを使う（地震・天気・タイマーなど）
    """
    LLM_BACKEND = _cfg_val("LLM_BACKEND")
    if LLM_BACKEND == "openai":
        # 会話だけ速いプロバイダ（Cerebras など）に送る設定なら、履歴を自前で持つ経路へ
        from bridge.llm import chat_provider
        cfg = chat_provider.resolve_config()
        if cfg is not None:
            return await chat_provider.chat(
                cfg, text, speaker, system_prompt_append, session_key, notify_context, use_functions, purpose,
            )
    backend = _BACKENDS.get(LLM_BACKEND)
    if backend is None:
        raise ValueError(f"Unknown LLM_BACKEND: {LLM_BACKEND!r}")
    return await backend.chat(text, None, speaker, system_prompt_append, session_key, notify_context, use_functions, purpose)
