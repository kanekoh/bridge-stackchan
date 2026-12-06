#!/usr/bin/env python3
"""
benchmark_chat_providers.py

会話の LLM を OpenAI 以外（Groq / Cerebras / Inception など OpenAI 互換の
Chat Completions API）に替えたら速くなるか・返事の質が保てるかを比べる。

本番と同じシステムプロンプト（_STACKCHAN_SYSTEM_PROMPT + 日時ルール）と
同じ道具の定義を付け、発言の先頭に【現在の日時】を付けて送る。
家族構成・記憶・設置場所など DB 由来の文脈は外部に送らないため付けない
（その分プロンプトは本番より短い。速さの比較には影響が小さい）。

測り方（response_time_findings の教訓どおり）:
  - 最初に各ターゲットへ1回ずつ捨て打ちして接続を立ち上げる（計測に含めない）
  - 1周ごとにターゲットの順番を入れ替え、交互に呼ぶ
  - 中央値と p90 を見る（1回の値で判断しない）

質の確認（自動で数える。最後に返事の一覧も出すので目でも見る）:
  - 1行目が感情ラベル（neutral/happy/sad/sleepy/angry/doubt）だけか
  - 本文にアルファベットが残っていないか（VOICEVOX が読めない）
  - 道具を呼ぶべき発言で、正しい道具を呼んだか

ターゲットの書き方: provider:model[@effort]
  openai:gpt-5.6-luna@none          本番と同じ Responses API
  groq:openai/gpt-oss-120b@low      gpt-oss は low/medium/high
  groq:qwen/qwen3.8-27b@none        qwen3 は none/default
  gemini:gemini-3.5-flash-lite@minimal   none は 400。minimal/low で思考 0
  cerebras:<model> / inception:<model>
キーが .env に無いプロバイダは飛ばす。

Usage:
    python benchmark_chat_providers.py --list-models
    python benchmark_chat_providers.py
    python benchmark_chat_providers.py --reps 8 --openai-fast
    python benchmark_chat_providers.py --targets groq:openai/gpt-oss-20b@low openai:gpt-5.6-luna@none
    python benchmark_chat_providers.py --out /tmp/bench.json
"""

import argparse
import asyncio
import json
import os
import random
import re
import statistics
import sys
import time
import types
from dataclasses import dataclass, field

import httpx
from dotenv import load_dotenv

load_dotenv()

# bridge.llm.* は main モジュールを遅延参照するだけなので、ダミーを置いて単体で import する。
# DB は開かない（_get_setting は既定値を返し、タイムゾーンは JST にフォールバックする）。
if "main" not in sys.modules:
    sys.modules["main"] = types.ModuleType("main")

from bridge.core.expression import _STACKCHAN_SYSTEM_PROMPT  # noqa: E402
from bridge.llm.persona import DATETIME_RULE, _build_datetime_stamp  # noqa: E402
from bridge.llm import tools as T  # noqa: E402

PROVIDERS: dict[str, dict] = {
    "openai": {"base_url": os.getenv("OPENAI_RESPONSES_BASE_URL", "https://api.openai.com/v1"),
               "key_env": "OPENAI_API_KEY", "api": "responses"},
    "groq": {"base_url": "https://api.groq.com/openai/v1", "key_env": "GROQ_API_KEY", "api": "chat"},
    "cerebras": {"base_url": "https://api.cerebras.ai/v1", "key_env": "CEREBRAS_API_KEY", "api": "chat"},
    "inception": {"base_url": "https://api.inceptionlabs.ai/v1", "key_env": "INCEPTION_API_KEY", "api": "chat"},
    # Google AI Studio の OpenAI 互換エンドポイント
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "key_env": "GEMINI_API_KEY", "api": "chat"},
}

# 道具の説明文にある家族の名前は、外部に送る測定では仮の名前に置き換える
_ANON = {"えり": "ゆい", "ひろゆき": "たろう"}


def _anonymize(text: str) -> str:
    for real, dummy in _ANON.items():
        text = text.replace(real, dummy)
    return text

DEFAULT_TARGETS = [
    "openai:gpt-5.6-luna@none",
    "groq:openai/gpt-oss-120b@low",
    "groq:openai/gpt-oss-20b@low",
    "groq:qwen/qwen3.8-27b@none",
]

# (名前, 発言, 呼ぶべき道具 or None)
SCENARIOS: list[tuple[str, str, str | None]] = [
    ("chat", "[話者: ゆい] ねえスタックちゃん、きょう学校でたのしいことあったよ！", None),
    ("english", "[話者: ゆい] Good morning! How are you today?", None),
    ("timer", "[話者: ゆい] 3分たったらお風呂だよって教えて", "set_timer"),
    ("weather", "[話者: ゆい] あしたの天気どう？", "get_weather"),
]

# 道具を呼んだときに返すダミーの結果（本物は実行しない）
DUMMY_TOOL_RESULTS: dict[str, dict] = {
    "set_timer": {"ok": True, "timer_id": "bench", "fires_in_sec": 180},
    "get_weather": {"ok": True, "date": "あした", "weather": "晴れのちくもり", "max_temp": 14, "min_temp": 5,
                    "precip_prob": 20},
}

EXPRESSIONS = {"neutral", "happy", "sad", "sleepy", "angry", "doubt"}
MAX_OUTPUT_TOKENS = 300


def responses_tools() -> list[dict]:
    """本番の会話と同じ道具（Web 検索とカレンダー・地震の有無は除く）。"""
    tools: list[dict] = []
    for name in ("_TIMER_TOOLS", "_WEATHER_TOOLS", "_CALENDAR_TOOLS", "_MESSAGE_TOOLS",
                 "_MEMORY_TOOLS", "_SONG_TOOLS", "_CAPTURE_TOOLS", "_ALERT_TOOLS"):
        tools.extend(getattr(T, name, []))
    return json.loads(_anonymize(json.dumps(tools, ensure_ascii=False)))


def chat_tools(resp_tools: list[dict]) -> list[dict]:
    """Responses 形式 {type,name,description,parameters} → Chat Completions 形式。"""
    out = []
    for t in resp_tools:
        if t.get("type") != "function":
            continue
        fn = {k: t[k] for k in ("name", "description", "parameters") if k in t}
        out.append({"type": "function", "function": fn})
    return out


def instructions() -> str:
    return "\n\n".join([_STACKCHAN_SYSTEM_PROMPT, DATETIME_RULE])


@dataclass
class Target:
    spec: str
    provider: str
    model: str
    effort: str | None

    @classmethod
    def parse(cls, spec: str) -> "Target":
        provider, _, rest = spec.partition(":")
        model, _, effort = rest.partition("@")
        if provider not in PROVIDERS or not model:
            raise SystemExit(f"ターゲットの書き方が違います: {spec!r}（provider:model[@effort]）")
        return cls(spec, provider, model, effort or None)

    @property
    def key(self) -> str:
        return os.getenv(PROVIDERS[self.provider]["key_env"], "")

    @property
    def base_url(self) -> str:
        return PROVIDERS[self.provider]["base_url"].rstrip("/")


@dataclass
class Run:
    target: str
    scenario: str
    total_ms: int = 0
    round_ms: list[int] = field(default_factory=list)
    called: list[str] = field(default_factory=list)
    reply: str = ""
    error: str | None = None
    in_tokens: int | None = None
    cached_tokens: int | None = None


RATE_LIMIT_HITS: dict[str, int] = {}


def _retry_after_sec(resp: httpx.Response) -> float:
    if resp.headers.get("retry-after"):
        try:
            return float(resp.headers["retry-after"])
        except ValueError:
            pass
    m = re.search(r"try again in ([\d.]+)(ms|s)", resp.text)
    if m:
        return float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
    return 10.0


async def _post(client: httpx.AsyncClient, url: str, key: str, payload: dict, spec: str) -> tuple[dict, int]:
    """(応答, 成功した1回の所要ms)。429 は待って送り直し、待ち時間は計測に含めない（回数は数える）。"""
    for _ in range(6):
        t0 = time.perf_counter()
        resp = await client.post(url, json=payload, headers={"Authorization": f"Bearer {key}"}, timeout=60)
        ms = round((time.perf_counter() - t0) * 1000)
        if resp.status_code == 429:
            RATE_LIMIT_HITS[spec] = RATE_LIMIT_HITS.get(spec, 0) + 1
            wait = _retry_after_sec(resp) + 0.5
            print(f"    429 {spec}: {wait:.1f}s 待って送り直し", flush=True)
            await asyncio.sleep(wait)
            continue
        if not resp.is_success:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json(), ms
    raise RuntimeError("HTTP 429 が続いたので諦めました")


async def run_responses(client: httpx.AsyncClient, t: Target, text: str, extra: dict) -> Run:
    """本番の OpenAIResponsesBackend と同じ送り方（道具の往復は previous_response_id でつなぐ）。"""
    run = Run(t.spec, "")
    url = t.base_url + "/responses"
    tools = responses_tools()
    user_input: str | list = text
    prev_id = None
    for _ in range(5):
        payload: dict = {"model": t.model, "input": user_input, "instructions": instructions(),
                         "tools": tools, "max_output_tokens": MAX_OUTPUT_TOKENS, **extra}
        if t.effort:
            payload["reasoning"] = {"effort": t.effort}
        if prev_id:
            payload["previous_response_id"] = prev_id
        data, ms = await _post(client, url, t.key, payload, t.spec)
        run.round_ms.append(ms)
        usage = data.get("usage") or {}
        if run.in_tokens is None:
            run.in_tokens = usage.get("input_tokens")
            run.cached_tokens = (usage.get("input_tokens_details") or {}).get("cached_tokens")
        calls = [i for i in data.get("output", []) if i.get("type") == "function_call"]
        if not calls:
            run.reply = data.get("output_text") or "".join(
                c.get("text", "") for i in data.get("output", []) for c in i.get("content", []) or []
                if c.get("type") == "output_text")
            break
        outputs = []
        for fc in calls:
            run.called.append(fc.get("name", "?"))
            outputs.append({"type": "function_call_output", "call_id": fc.get("call_id") or fc.get("id"),
                            "output": json.dumps(DUMMY_TOOL_RESULTS.get(fc.get("name"), {"ok": True}),
                                                 ensure_ascii=False)})
        prev_id = data.get("id")
        user_input = outputs
    run.total_ms = sum(run.round_ms)  # 道具はダミーで一瞬なので API の待ちの合計＝返事までの時間
    return run


async def run_chat(client: httpx.AsyncClient, t: Target, text: str) -> Run:
    """Chat Completions。履歴（道具の呼び出しと結果）は毎回すべて送り直す。"""
    run = Run(t.spec, "")
    url = t.base_url + "/chat/completions"
    tools = chat_tools(responses_tools())
    messages: list[dict] = [{"role": "system", "content": instructions()},
                            {"role": "user", "content": text}]
    for _ in range(5):
        payload: dict = {"model": t.model, "messages": messages, "tools": tools,
                         "max_completion_tokens": MAX_OUTPUT_TOKENS}
        if t.effort:
            payload["reasoning_effort"] = t.effort
        data, ms = await _post(client, url, t.key, payload, t.spec)
        run.round_ms.append(ms)
        usage = data.get("usage") or {}
        if run.in_tokens is None:
            run.in_tokens = usage.get("prompt_tokens")
            run.cached_tokens = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        calls = msg.get("tool_calls") or []
        if not calls:
            run.reply = msg.get("content") or ""
            break
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = (c.get("function") or {}).get("name", "?")
            run.called.append(name)
            messages.append({"role": "tool", "tool_call_id": c.get("id"),
                             "content": json.dumps(DUMMY_TOOL_RESULTS.get(name, {"ok": True}), ensure_ascii=False)})
    run.total_ms = sum(run.round_ms)  # 道具はダミーで一瞬なので API の待ちの合計＝返事までの時間
    return run


async def run_once(client: httpx.AsyncClient, t: Target, scenario: str, text: str, openai_extra: dict) -> Run:
    text = f"{_build_datetime_stamp()}\n{text}"  # 本番と同じく日時は発言の先頭
    try:
        if PROVIDERS[t.provider]["api"] == "responses":
            run = await run_responses(client, t, text, openai_extra)
        else:
            run = await run_chat(client, t, text)
    except Exception as e:  # noqa: BLE001
        run = Run(t.spec, scenario, error=f"{type(e).__name__}: {e}")
    run.scenario = scenario
    return run


def quality(run: Run, expected_tool: str | None) -> dict:
    # gpt-oss などが <think> を本文に混ぜる場合に備えて落とす
    reply = re.sub(r"<think>.*?</think>", "", run.reply or "", flags=re.S).strip()
    lines = reply.splitlines()
    first = lines[0].strip().lower() if lines else ""
    body = "\n".join(lines[1:])
    return {
        "label_ok": first in EXPRESSIONS,
        # VOICEVOX が読めないもの（アルファベット・絵文字。♪♡ は今の OpenAI も出すので数えない）が本文に残っていないか
        "no_alpha": not re.search(r"[A-Za-z\U0001F000-\U0001FAFF]",
                                  body if first in EXPRESSIONS else reply),
        "tool_ok": (expected_tool in run.called) if expected_tool else (not run.called),
    }


def pct(values: list[int], p: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    return s[min(len(s) - 1, round(p * (len(s) - 1)))]


async def list_models(client: httpx.AsyncClient) -> None:
    for name, p in PROVIDERS.items():
        key = os.getenv(p["key_env"], "")
        if not key:
            print(f"[{name}] {p['key_env']} が無いので飛ばします")
            continue
        try:
            resp = await client.get(p["base_url"].rstrip("/") + "/models",
                                    headers={"Authorization": f"Bearer {key}"}, timeout=20)
            ids = sorted(m["id"] for m in resp.json().get("data", []))
            print(f"[{name}] " + (", ".join(ids) if name != "openai" else f"{len(ids)} models"))
        except Exception as e:  # noqa: BLE001
            print(f"[{name}] 取得失敗: {e}")


async def main() -> None:
    global MAX_OUTPUT_TOKENS
    ap = argparse.ArgumentParser(description="会話 LLM のプロバイダ比較（速さと返事の質）")
    ap.add_argument("--targets", nargs="+", default=DEFAULT_TARGETS, metavar="PROVIDER:MODEL[@EFFORT]")
    ap.add_argument("--reps", type=int, default=5, help="1シナリオあたりの回数（既定 5）")
    ap.add_argument("--scenarios", nargs="+", default=[s[0] for s in SCENARIOS])
    ap.add_argument("--openai-fast", action="store_true", help="OpenAI に service_tier=fast を付ける（本番の Fast モード）")
    ap.add_argument("--max-tokens", type=int, default=MAX_OUTPUT_TOKENS,
                    help=f"出力トークンの上限（既定 {MAX_OUTPUT_TOKENS}。思考するモデルは思考分も含む）")
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--out", help="全回の結果を JSON で保存する")
    args = ap.parse_args()
    MAX_OUTPUT_TOKENS = args.max_tokens

    async with httpx.AsyncClient() as client:
        if args.list_models:
            await list_models(client)
            return

        targets = []
        for spec in args.targets:
            t = Target.parse(spec)
            if not t.key:
                print(f"skip {spec}: {PROVIDERS[t.provider]['key_env']} が .env にありません")
                continue
            targets.append(t)
        if not targets:
            raise SystemExit("測れるターゲットがありません")
        scenarios = [s for s in SCENARIOS if s[0] in args.scenarios]
        openai_extra = {"service_tier": "fast"} if args.openai_fast else {}

        print(f"targets: {[t.spec for t in targets]}  reps={args.reps}  openai_fast={args.openai_fast}")
        print("warmup ...", flush=True)
        for t in targets:
            r = await run_once(client, t, "warmup", scenarios[0][1], openai_extra)
            print(f"  {t.spec}: {r.total_ms} ms" + (f"  ERROR {r.error}" if r.error else ""))


        runs: list[tuple[Run, str | None]] = []
        for rep in range(args.reps):
            for name, text, expected in scenarios:
                order = targets[:]
                random.shuffle(order)
                for t in order:
                    r = await run_once(client, t, name, text, openai_extra)
                    runs.append((r, expected))
                    mark = f"ERROR {r.error[:80]}" if r.error else f"{r.total_ms:>5} ms rounds={r.round_ms}"
                    print(f"[{rep + 1}/{args.reps}] {name:<8} {t.spec:<34} {mark}", flush=True)

    # ---- 集計 ----
    W = 118
    print("\n" + "=" * W)
    print(f"{'target':<34}{'scenario':<9}{'n':>3}{'err':>4}{'median':>8}{'p90':>7}{'1st-round':>10}"
          f"{'in_tok':>8}{'cached':>8}{'label':>7}{'カナ':>6}{'tool':>6}")
    print("-" * W)
    for t in targets:
        for name, _, expected in scenarios:
            rs = [(r, e) for r, e in runs if r.target == t.spec and r.scenario == name]
            ok = [r for r, _ in rs if not r.error]
            qs = [quality(r, e) for r, e in rs if not r.error]
            tot = [r.total_ms for r in ok]
            first = [r.round_ms[0] for r in ok if r.round_ms]
            in_tok = statistics.median([r.in_tokens for r in ok if r.in_tokens is not None] or [0])
            cached = statistics.median([r.cached_tokens or 0 for r in ok] or [0])
            n = len(qs) or 1
            print(f"{t.spec:<34}{name:<9}{len(rs):>3}{len(rs) - len(ok):>4}"
                  f"{(statistics.median(tot) if tot else 0):>8.0f}{pct(tot, 0.9):>7}"
                  f"{(statistics.median(first) if first else 0):>10.0f}{in_tok:>8.0f}{cached:>8.0f}"
                  + f"{sum(q['label_ok'] for q in qs)}/{n}".rjust(7)
                  + f"{sum(q['no_alpha'] for q in qs)}/{n}".rjust(6)
                  + f"{sum(q['tool_ok'] for q in qs)}/{n}".rjust(6))
        print("-" * W)
    print("median/p90 = 返事が返るまでの合計（道具の往復を含む）。1st-round = 1往復目だけ。")
    print("label = 1行目が感情ラベル / カナ = 本文にアルファベット・絵文字なし / tool = 呼ぶべき道具を呼んだ（雑談では呼ばない）")

    print("\n【返事の例（各ターゲット×シナリオの最初の成功分）】")
    for t in targets:
        for name, _, _ in scenarios:
            r = next((r for r, _ in runs if r.target == t.spec and r.scenario == name and not r.error), None)
            if r:
                called = f" [called: {','.join(r.called)}]" if r.called else ""
                print(f"- {t.spec} / {name}{called}\n    " + r.reply.replace("\n", "\n    "))
    if RATE_LIMIT_HITS:
        print(f"\n【429（回数制限）で待った回数】 {RATE_LIMIT_HITS}")
    errors = [r for r, _ in runs if r.error]
    if errors:
        print("\n【エラー】")
        for r in errors[:10]:
            print(f"- {r.target} / {r.scenario}: {r.error}")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump([{**r.__dict__, "expected_tool": e, **quality(r, e)} for r, e in runs], f,
                      ensure_ascii=False, indent=2)
        print(f"\nsaved: {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
