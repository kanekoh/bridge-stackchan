"""会話だけを速いプロバイダ（Cerebras など）に送る経路のテスト。

主眼は3つ。
- 1分あたりの回数が足りない・失敗した・Web 検索が要る回は OpenAI が返し、会話は止まらない
- 途中で OpenAI に替わっても、実行済みの道具をもう一度実行しない（タイマーが2つにならない）
- どちらで返しても会話の流れ（自前の履歴）は1本につながり、日付が変わったら切れる

Run:
    pytest test_chat_provider.py -v
"""
import copy
import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("OPENAI_API_KEY", "sk-test")
os.environ.setdefault("DB_PATH", "/tmp/test-bridge-chat-provider.db")

import main  # noqa: E402,F401  (chat_provider は main の _http_client / _execute_tool を参照する)
import bridge.core.db as _db_mod  # noqa: E402
from bridge.llm import chat_provider as cp  # noqa: E402
from bridge.llm.backends import chat_with_llm  # noqa: E402

CEREBRAS_URL = "https://api.cerebras.ai/v1/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/responses"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(_db_mod, "DB_PATH", str(tmp_path / "chat_provider.db"))
    old_conn = _db_mod._db_conn
    _db_mod._init_db()
    cp._sent.clear()
    cp._stats.__init__()
    yield _db_mod._db_conn
    _db_mod._db_conn.close()
    _db_mod._db_conn = old_conn
    cp._sent.clear()


@pytest.fixture
def enabled(db):
    with (
        patch("main.LLM_BACKEND", "openai"),
        patch("main.CHAT_PROVIDER", "cerebras"),
        patch("main.CEREBRAS_API_KEY", "ck-test"),
        patch("main.CHAT_PROVIDER_RPM", "5"),
        patch("main.OPENAI_RESPONSES_WEB_SEARCH", False),
        patch("main.OPENAI_RESPONSES_BASE_URL", "https://api.openai.com/v1"),
    ):
        yield


def _resp(data, status=200):
    r = MagicMock()
    r.status_code = status
    r.is_success = 200 <= status < 300
    r.json.return_value = data
    r.text = json.dumps(data, ensure_ascii=False)
    return r


class FakeHttp:
    """URL ごとに用意した応答を順番に返し、送ったものを記録する。"""

    def __init__(self, cerebras=(), openai=()):
        self.queues = {CEREBRAS_URL: list(cerebras), OPENAI_URL: list(openai)}
        self.calls: list[tuple[str, dict]] = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, copy.deepcopy(json)))
        q = self.queues.get(url)
        assert q, f"unexpected POST {url}"
        item = q.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def sent(self, url):
        return [p for u, p in self.calls if u == url]


def cerebras_text(text):
    return _resp({"choices": [{"message": {"role": "assistant", "content": text}}],
                  "usage": {"prompt_tokens": 2700, "completion_tokens": 20}})


def cerebras_tool(name, args, call_id="call_1"):
    return _resp({"choices": [{"message": {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)}}],
    }}]})


def openai_text(text, rid="resp_1"):
    return _resp({"id": rid, "output_text": text, "output": []})


async def _talk(text="こんにちは", session_key="dev1", **kw):
    return await chat_with_llm(text, speaker="ゆい", session_key=session_key, **kw)


# ── 設定 ─────────────────────────────────────────────────────────────────────

def test_off_by_default(db):
    with patch("main.CHAT_PROVIDER", "off"):
        assert cp.resolve_config() is None


def test_no_api_key_means_off(db):
    with patch("main.CHAT_PROVIDER", "cerebras"), patch("main.CEREBRAS_API_KEY", ""):
        assert cp.resolve_config() is None


def test_ui_settings_override_env(enabled):
    _db_mod._set_setting("chat_provider_rpm", "1000")
    _db_mod._set_setting("chat_provider_model", "other-model")
    cfg = cp.resolve_config()
    assert cfg.rpm == 1000
    assert cfg.model == "other-model"
    assert cfg.effort == "low"


def test_ui_can_turn_it_off(enabled):
    _db_mod._set_setting("chat_provider", "off")
    assert cp.resolve_config() is None


def test_bad_rpm_falls_back_to_5(enabled):
    _db_mod._set_setting("chat_provider_rpm", "たくさん")
    assert cp.resolve_config().rpm == 5


def test_settings_api_lists_the_new_keys():
    from bridge.api.settings import _EDITABLE_SETTINGS
    for key in ("chat_provider", "chat_provider_model", "chat_provider_rpm", "chat_provider_reasoning_effort"):
        assert key in _EDITABLE_SETTINGS


# ── 変換 ─────────────────────────────────────────────────────────────────────

def test_tools_are_converted_to_chat_format():
    out = cp.to_chat_tools([{"type": "function", "name": "set_timer", "description": "d", "parameters": {"type": "object"}},
                            {"type": "web_search_preview"}])
    assert out == [{"type": "function", "function": {"name": "set_timer", "description": "d", "parameters": {"type": "object"}}}]


def test_messages_are_converted_to_responses_input():
    items = cp.to_responses_input([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "3分たったら教えて"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "set_timer", "arguments": '{"seconds": 180}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"status": "ok"}'},
    ])
    assert items == [
        {"role": "user", "content": "3分たったら教えて"},
        {"type": "function_call", "call_id": "call_1", "name": "set_timer", "arguments": '{"seconds": 180}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"status": "ok"}'},
    ]


def test_emoji_are_removed_but_music_notes_stay():
    assert cp.clean_reply("happy\nたのしいね💖✨♪") == "happy\nたのしいね♪"


# ── 速いプロバイダが返す ──────────────────────────────────────────────────────

async def test_chat_is_answered_by_cerebras(enabled):
    http = FakeHttp(cerebras=[cerebras_text("happy\nこんにちは！")])
    with patch("main._http_client", http):
        reply = await _talk()
    assert reply == "happy\nこんにちは！"
    assert http.sent(OPENAI_URL) == []
    payload = http.sent(CEREBRAS_URL)[0]
    assert payload["model"] == "gpt-oss-120b"
    assert payload["reasoning_effort"] == "low"
    assert payload["messages"][0]["role"] == "system"
    # 日時は発言の先頭（instructions に入れるとキャッシュが外れる）
    assert payload["messages"][-1]["content"].startswith("【現在の日時】")
    assert payload["messages"][-1]["content"].endswith("[話者: ゆい] こんにちは")
    assert any(t["function"]["name"] == "set_timer" for t in payload["tools"])


async def test_history_is_sent_on_the_next_turn(enabled):
    http = FakeHttp(cerebras=[cerebras_text("happy\nこんにちは！"), cerebras_text("happy\nカレーいいね")])
    with patch("main._http_client", http):
        await _talk("こんにちは")
        await _talk("夕飯はカレー")
    msgs = http.sent(CEREBRAS_URL)[1]["messages"]
    assert msgs[1] == {"role": "user", "content": "[話者: ゆい] こんにちは"}
    assert msgs[2] == {"role": "assistant", "content": "happy\nこんにちは！"}


async def test_tools_run_through_the_shared_executor(enabled):
    http = FakeHttp(cerebras=[cerebras_tool("set_timer", {"seconds": 180, "label": "お風呂"}),
                              cerebras_text("happy\n3分たったら教えるね")])
    execute = AsyncMock(return_value={"status": "ok", "timer_id": "t1"})
    with patch("main._http_client", http), patch("main._execute_tool", execute):
        reply = await _talk("3分たったらお風呂って教えて")
    assert reply == "happy\n3分たったら教えるね"
    execute.assert_awaited_once()
    assert execute.await_args.args[0] == "set_timer"
    second = http.sent(CEREBRAS_URL)[1]["messages"]
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "call_1"


# ── OpenAI に回す ────────────────────────────────────────────────────────────

async def test_not_enough_room_in_the_minute_goes_to_openai(enabled):
    for _ in range(4):  # 5回中4回使用済み → 道具込みの2回分が残っていない
        cp._record_request(cp.resolve_config())
    http = FakeHttp(openai=[openai_text("happy\nOpenAI だよ")])
    with patch("main._http_client", http):
        reply = await _talk()
    assert reply == "happy\nOpenAI だよ"
    assert http.sent(CEREBRAS_URL) == []
    payload = http.sent(OPENAI_URL)[0]
    assert "previous_response_id" not in payload
    assert payload["input"][-1]["content"].endswith("[話者: ゆい] こんにちは")
    assert cp.status()["fallback"] == {"rate_limit_local": 1}


async def test_rpm_counts_every_request(enabled):
    """5回/分なら、1回ずつの返事は4回目まで Cerebras（使用3 + 見込み2 = 5）。5回目は OpenAI。"""
    http = FakeHttp(cerebras=[cerebras_text(f"happy\n{i}") for i in range(4)],
                    openai=[openai_text("happy\nOpenAI")])
    with patch("main._http_client", http):
        for i in range(5):
            await _talk(str(i))
    assert len(http.sent(CEREBRAS_URL)) == 4
    assert len(http.sent(OPENAI_URL)) == 1


async def test_429_before_any_tool_goes_to_openai_with_the_same_input(enabled):
    http = FakeHttp(cerebras=[_resp({"error": "rate"}, status=429)],
                    openai=[openai_text("happy\nだいじょうぶ")])
    with patch("main._http_client", http):
        reply = await _talk()
    assert reply == "happy\nだいじょうぶ"
    assert http.sent(OPENAI_URL)[0]["input"][-1]["role"] == "user"
    assert cp.status()["fallback"] == {"http_429": 1}


async def test_timeout_goes_to_openai(enabled):
    import httpx
    http = FakeHttp(cerebras=[httpx.ReadTimeout("slow")], openai=[openai_text("happy\nおまたせ")])
    with patch("main._http_client", http):
        assert await _talk() == "happy\nおまたせ"
    assert cp.status()["fallback"] == {"timeout": 1}


async def test_failure_after_a_tool_does_not_run_the_tool_twice(enabled):
    """タイマーをセットした後で 429 → OpenAI は結果を受け取って続きを書くだけ。"""
    http = FakeHttp(cerebras=[cerebras_tool("set_timer", {"seconds": 180, "label": "お風呂"}),
                              _resp({"error": "rate"}, status=429)],
                    openai=[openai_text("happy\n3分たったら教えるね")])
    execute = AsyncMock(return_value={"status": "ok", "timer_id": "t1"})
    with patch("main._http_client", http), patch("main._execute_tool", execute):
        reply = await _talk("3分たったらお風呂って教えて")
    assert reply == "happy\n3分たったら教えるね"
    execute.assert_awaited_once()
    items = http.sent(OPENAI_URL)[0]["input"]
    assert {"type": "function_call", "call_id": "call_1", "name": "set_timer",
            "arguments": json.dumps({"seconds": 180, "label": "お風呂"})} in items
    assert items[-1]["type"] == "function_call_output" and items[-1]["call_id"] == "call_1"


async def test_local_limit_mid_turn_hands_over_with_tool_results(enabled):
    """道具を実行している間に別の台が枠を使い切ったら、2往復目は OpenAI が引き継ぐ。"""
    _db_mod._set_setting("chat_provider_rpm", "3")
    cfg = cp.resolve_config()
    cp._record_request(cfg)  # 1/3 使用済み。始めは見込み2回分がある

    async def execute(name, args, ctx):
        cp._record_request(cfg)  # ほかの会話が1回使った → 3/3
        return {"status": "ok"}

    http = FakeHttp(cerebras=[cerebras_tool("set_timer", {"seconds": 60, "label": "x"})],
                    openai=[openai_text("happy\nセットしたよ")])
    tool = AsyncMock(side_effect=execute)
    with patch("main._http_client", http), patch("main._execute_tool", tool):
        reply = await _talk("1分たったら教えて")
    assert reply == "happy\nセットしたよ"
    assert len(http.sent(CEREBRAS_URL)) == 1
    tool.assert_awaited_once()
    assert http.sent(OPENAI_URL)[0]["input"][-1]["type"] == "function_call_output"
    assert cp.status()["fallback"] == {"rate_limit_local": 1}


async def test_web_search_request_is_answered_by_openai_with_search(enabled):
    with patch("main.OPENAI_RESPONSES_WEB_SEARCH", True), patch("main.OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND", True):
        http = FakeHttp(cerebras=[cerebras_tool("request_web_search", {"query": "今日のニュース"})],
                        openai=[openai_text("happy\nニュースだよ")])
        execute = AsyncMock()
        with patch("main._http_client", http), patch("main._execute_tool", execute):
            reply = await _talk("今日のニュースは？")
    assert reply == "happy\nニュースだよ"
    execute.assert_not_awaited()
    assert any(t["function"]["name"] == "request_web_search" for t in http.sent(CEREBRAS_URL)[0]["tools"])
    tools = http.sent(OPENAI_URL)[0]["tools"]
    assert any(t.get("type") == "web_search_preview" for t in tools)
    assert cp.status()["fallback"] == {"web_search": 1}


# ── 流れは1本 ────────────────────────────────────────────────────────────────

async def test_openai_turns_join_the_same_history(enabled):
    for _ in range(4):
        cp._record_request(cp.resolve_config())
    http = FakeHttp(openai=[openai_text("happy\nOpenAI の返事")])
    with patch("main._http_client", http):
        await _talk("ひとつめ")
    cp._sent.clear()
    http = FakeHttp(cerebras=[cerebras_text("happy\nCerebras の返事")])
    with patch("main._http_client", http):
        await _talk("ふたつめ")
    msgs = http.sent(CEREBRAS_URL)[0]["messages"]
    assert {"role": "assistant", "content": "happy\nOpenAI の返事"} in msgs


async def test_notify_with_session_uses_history_without_response_chain(enabled):
    http = FakeHttp(cerebras=[cerebras_text("happy\nこんにちは！")],
                    openai=[openai_text("neutral\n地震があったよ")])
    with patch("main._http_client", http):
        await _talk("こんにちは")
        await chat_with_llm("地震を伝えて", session_key="dev1", use_functions=False, purpose="notify")
    payload = http.sent(OPENAI_URL)[0]
    assert "previous_response_id" not in payload
    assert payload["input"][0] == {"role": "user", "content": "[話者: ゆい] こんにちは"}
    rows = _db_mod._fetch_llm_history("dev1", "1970-01-01", 10)
    assert [r["content"] for r in rows][-1] == "neutral\n地震があったよ"


async def test_yesterdays_history_is_not_sent(enabled):
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with _db_mod._db_lock:
        _db_mod._db_conn.execute(
            "INSERT INTO llm_history (session_key, role, content, created_at) VALUES ('dev1','user','おととい',?)", (old,))
        _db_mod._db_conn.commit()
    http = FakeHttp(cerebras=[cerebras_text("happy\nきょうだよ")])
    with patch("main._http_client", http):
        await _talk("きょう")
    msgs = http.sent(CEREBRAS_URL)[0]["messages"]
    assert all("おととい" not in m["content"] for m in msgs)


async def test_no_session_key_keeps_no_history(enabled):
    http = FakeHttp(cerebras=[cerebras_text("happy\nよみあげるね")])
    with patch("main._http_client", http):
        await chat_with_llm("みんなに伝えて", session_key="", use_functions=False)
    assert _db_mod._fetch_llm_history("", "1970-01-01", 10) == []


async def test_long_history_is_summarized(enabled):
    http = FakeHttp(cerebras=[cerebras_text("happy\n" + "あ" * 50)],
                    openai=[openai_text("ゆいとカレーの話をした")])
    with patch("main._http_client", http), patch("main.SESSION_SUMMARY_THRESHOLD", 10), \
         patch.object(cp.asyncio, "create_task") as create_task:
        await _talk("夕飯はカレー")
        coro = create_task.call_args.args[0]
        await coro
    assert _db_mod._get_session_data("dev1").summary == "ゆいとカレーの話をした"
    assert _db_mod._fetch_llm_history("dev1", "1970-01-01", 10) == []


# ── 無効なら今まで通り ─────────────────────────────────────────────────────────

async def test_disabled_keeps_the_openai_response_chain(db):
    http = FakeHttp(openai=[openai_text("happy\nいつもどおり", rid="resp_x")])
    with patch("main.LLM_BACKEND", "openai"), patch("main.CHAT_PROVIDER", "off"), \
         patch("main.OPENAI_RESPONSES_BASE_URL", "https://api.openai.com/v1"), patch("main._http_client", http):
        await _talk()
    assert http.sent(OPENAI_URL)[0]["input"].endswith("[話者: ゆい] こんにちは")
    assert _db_mod._get_session_data("dev1").response_id == "resp_x"
    assert _db_mod._fetch_llm_history("dev1", "1970-01-01", 10) == []
