import asyncio
import io
import math
import os
import re
import socket
import sqlite3
import uuid
import json
import logging
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Protocol
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
import ephem
from PIL import Image
import httpx
import openai
import paho.mqtt.client as mqtt
import yaml
from fastapi import FastAPI, Form, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

VOICEVOX_URL = os.getenv("VOICEVOX_URL", "http://localhost:50021")
VOICEVOX_SPEAKER = int(os.getenv("VOICEVOX_SPEAKER", "1"))
VOICEVOX_API_KEY = os.getenv("VOICEVOX_API_KEY", "")

MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USERNAME = os.getenv("MQTT_USERNAME", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_TLS = os.getenv("MQTT_TLS", "false").lower() == "true"
MQTT_DEVICE_ID = os.getenv("MQTT_DEVICE_ID", "default")
MQTT_QOS = int(os.getenv("MQTT_QOS", "1"))
MQTT_ACK_TIMEOUT = float(os.getenv("MQTT_ACK_TIMEOUT", "15.0"))

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENCLAW_BASE_URL = os.getenv("OPENCLAW_BASE_URL", "http://localhost:18789/v1")
OPENCLAW_MODEL = os.getenv("OPENCLAW_MODEL", "openclaw")
OPENCLAW_GATEWAY_TOKEN = os.getenv("OPENCLAW_GATEWAY_TOKEN", "")
OPENCLAW_SESSION_KEY = os.getenv("OPENCLAW_SESSION_KEY", "")
_raw = os.getenv("OPENCLAW_MAX_OUTPUT_TOKENS", "")
OPENCLAW_MAX_OUTPUT_TOKENS: int | None = int(_raw) if _raw.strip() else None

SPEAKER_ID_URL = os.getenv("SPEAKER_ID_URL", "")
SPEAKER_ID_API_KEY = os.getenv("SPEAKER_ID_API_KEY", "")
SPEAKER_ID_THRESHOLD = float(os.getenv("SPEAKER_ID_THRESHOLD", "0.75"))
SPEAKER_ID_BROWSER_URL = os.getenv("SPEAKER_ID_BROWSER_URL", "")  # ブラウザからアクセスする URL（例: http://raspberrypi:8082）
# whisper-1 / gpt-4o(-mini)-transcribe は 2027-02-26 に停止する。gpt-transcribe が最速（約620ms）
STT_MODEL = os.getenv("STT_MODEL", "gpt-transcribe")

# LLM バックエンド切り替え
LLM_BACKEND = os.getenv("LLM_BACKEND", "openai")  # "openclaw" or "openai"
OPENAI_RESPONSES_BASE_URL = os.getenv("OPENAI_RESPONSES_BASE_URL", "https://api.openai.com/v1")
OPENAI_RESPONSES_MODEL = os.getenv("OPENAI_RESPONSES_MODEL", "gpt-5.6-luna")
_raw_or = os.getenv("OPENAI_RESPONSES_MAX_OUTPUT_TOKENS", "")
OPENAI_RESPONSES_MAX_OUTPUT_TOKENS: int | None = int(_raw_or) if _raw_or.strip() else None
# gpt-5.x / gpt-6 系（推論モデル）の reasoning effort。none/low/medium/high/xhigh/max。
# 未設定なら medium がデフォルトになり、隠れ推論トークンの分だけ消費が増える。
# 実測: gpt-5.6-luna + tool呼び出しで medium=reasoning 22トークン、low=17、none=0。
# 会話用途では none で十分（tool呼び出しの精度低下は確認されていない）。
# 空文字にすると reasoning パラメータ自体を送らず API 側のデフォルトに委ねる。
OPENAI_RESPONSES_REASONING_EFFORT = os.getenv("OPENAI_RESPONSES_REASONING_EFFORT", "none")
# 会話（purpose=chat）の処理優先度。"fast" で OpenAI の Fast モード（料金2倍）。
# 通知・記憶・作曲は待たせても困らないため、ここを fast にしても通常のまま。
# 実測（2026-12-01、開発機から gpt-5.6-luna・交互12回ずつ）: 中央値 2370→1722ms、p90 3081→1867ms。
OPENAI_RESPONSES_SERVICE_TIER = os.getenv("OPENAI_RESPONSES_SERVICE_TIER", "default")
OPENAI_RESPONSES_WEB_SEARCH = os.getenv("OPENAI_RESPONSES_WEB_SEARCH", "false").lower() == "true"
OPENAI_RESPONSES_WEB_SEARCH_TOOL = os.getenv("OPENAI_RESPONSES_WEB_SEARCH_TOOL", "web_search_preview")
# 実験: True にすると Pass 1 では request_web_search のみ提示し、LLM が必要と判断したときだけ
# Pass 2 で web_search_preview を有効化する。雑談ターンの平均レイテンシを短縮できる。
OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND = os.getenv("OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND", "false").lower() == "true"
# 会話（purpose=chat）だけを OpenAI 互換の Chat Completions に送る（bridge/llm/chat_provider.py）。
# "cerebras" / "groq"。未設定・"off" なら今まで通り OpenAI だけ。UI の設定（chat_provider）が優先。
# 1分あたりの回数（CHAT_PROVIDER_RPM）を超えそうなとき・失敗したときは、その回だけ OpenAI で返す。
# 実測（2026-12-06、開発機）: Cerebras gpt-oss-120b は雑談 0.48秒・道具込み 0.8〜1.0秒、
# OpenAI gpt-5.6-luna（Fast）は 1.2〜1.6秒・2.8〜3.5秒。
CHAT_PROVIDER = os.getenv("CHAT_PROVIDER", "off")
CHAT_PROVIDER_MODEL = os.getenv("CHAT_PROVIDER_MODEL", "gpt-oss-120b")
CHAT_PROVIDER_RPM = os.getenv("CHAT_PROVIDER_RPM", "5")  # Cerebras 無料枠の gpt-oss-120b は 5
CHAT_PROVIDER_REASONING_EFFORT = os.getenv("CHAT_PROVIDER_REASONING_EFFORT", "low")
CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
# Muse（Meta AI のエージェント）が /api/muse/* を呼ぶときのトークン（Authorization: Bearer）。
# 未設定なら /api/muse/* はすべて 503（うっかり認証なしで開かないように）
MUSE_API_TOKEN = os.getenv("MUSE_API_TOKEN", "")
# 切り分け用フラグ (デフォルト false = 通常動作)
DISABLE_SESSION_HISTORY = os.getenv("DISABLE_SESSION_HISTORY", "false").lower() == "true"
DISABLE_TOOLS = os.getenv("DISABLE_TOOLS", "false").lower() == "true"
# 会話サマリ: 合計文字数がこの閾値を超えたら会話を要約してリセットする
SESSION_SUMMARY_THRESHOLD = int(os.getenv("SESSION_SUMMARY_THRESHOLD", "3000"))
SESSION_SUMMARY_MAX_TOKENS = int(os.getenv("SESSION_SUMMARY_MAX_TOKENS", "500"))

DB_PATH = os.getenv("DB_PATH", "data/bridge.db")

# Google Calendar / Tasks
CALENDAR_ENABLED = os.getenv("CALENDAR_ENABLED", "false").lower() == "true"

# Google Geolocation API（Stack-chan からの位置更新）
GOOGLE_GEOLOCATION_API_KEY = os.getenv("GOOGLE_GEOLOCATION_API_KEY", "")

# 旅行検出（設置場所の履歴から「家」より離れているとみなす距離のしきい値）
TRAVEL_DISTANCE_THRESHOLD_KM = float(os.getenv("TRAVEL_DISTANCE_THRESHOLD_KM", "20"))

# 天気通知
WEATHER_NOTIFY_RAIN     = os.getenv("WEATHER_NOTIFY_RAIN", "false")
WEATHER_CHECK_INTERVAL  = int(os.getenv("WEATHER_CHECK_INTERVAL", "900"))   # 15分
WEATHER_RAIN_THRESHOLD  = float(os.getenv("WEATHER_RAIN_THRESHOLD", "0.3")) # mm/15min で雨とみなす
WEATHER_RAIN_SUDDEN_MUL = 5.0  # 閾値の何倍以上で「急な雨」とみなすか

# ─── JMA ナウキャスト設定 ───────────────────────────────────────────────────
_NOWCAST_ZOOM = 9
_NOWCAST_COLOR_MAP: list[tuple[tuple[int, int, int], float]] = [
    ((242, 242, 255), 0.3),   # 微雨
    ((160, 210, 255), 0.7),   # 小雨
    ((  0, 150, 255), 3.0),   # 雨
    ((  0,  65, 255), 7.0),   # 強雨
    ((250, 245,   0), 15.0),  # 激しい雨
    ((255, 153,   0), 25.0),  # 非常に激しい雨
    ((255,  40,   0), 40.0),  # 猛烈な雨
    ((180,   0, 104), 65.0),  # 猛烈な雨+
]

# P2P地震情報 WebSocket
P2PQUAKE_ENABLED = os.getenv("P2PQUAKE_ENABLED", "false").lower() == "true"
P2PQUAKE_WS_URL = os.getenv("P2PQUAKE_WS_URL", "wss://api.p2pquake.net/v2/ws")
P2PQUAKE_MIN_SCALE = int(os.getenv("P2PQUAKE_MIN_SCALE", "30"))  # 震度3以上で通知
P2PQUAKE_TSUNAMI_TARGET_AREAS: set[str] = set(
    os.getenv("P2PQUAKE_TSUNAMI_TARGET_AREAS", "相模湾・三浦半島,神奈川県,伊豆諸島").split(",")
)
# earthquake_log の保存上限（超過分は古い順に削除。ディスク枯渇防止）
EARTHQUAKE_LOG_MAX_ROWS = int(os.getenv("EARTHQUAKE_LOG_MAX_ROWS", "1000"))
# ISS 通過通知
ISS_NOTIFY_ENABLED  = os.getenv("ISS_NOTIFY_ENABLED", "false").lower() == "true"
ISS_MIN_ELEVATION   = float(os.getenv("ISS_MIN_ELEVATION", "30"))   # 最大仰角が何度以上のパスを通知するか
ISS_NOTIFY_AHEAD    = int(os.getenv("ISS_NOTIFY_AHEAD", "5"))       # 何分前に通知するか
# ISS の軌道データ。NASA/JSC の TOPO が出す OEM（軌道暦）を使う。
# 1ファイルに15日分が入っているので、取得先が数日落ちても通知は続く。
# 以前は CelesTrak の TLE（1日分）だけに頼っていて、2026-10-17 からの障害で
# 通知が完全に止まった。
ISS_OEM_URL   = os.getenv(
    "ISS_OEM_URL",
    "https://nasa-public-data.s3.amazonaws.com/iss-coords/current/ISS_OEM/ISS.OEM_J2K_EPH.txt",
)
ISS_OEM_CACHE_FILE    = os.getenv("ISS_OEM_CACHE_FILE", "data/iss/ISS_OEM.txt")
ISS_OEM_REFRESH_HOURS = float(os.getenv("ISS_OEM_REFRESH_HOURS", "6"))  # 失敗後に再挑戦するまでの間隔

GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "secrets/credentials.json")
GOOGLE_TOKEN_DIR = os.getenv("GOOGLE_TOKEN_DIR", "secrets")
CALENDAR_SYNC_INTERVAL_MINUTES = int(os.getenv("CALENDAR_SYNC_INTERVAL_MINUTES", "30"))
CALENDAR_DEFAULT_NOTIFY_MINUTES = int(os.getenv("CALENDAR_DEFAULT_NOTIFY_MINUTES", "15"))
CALENDAR_SYNC_DAYS_AHEAD = int(os.getenv("CALENDAR_SYNC_DAYS_AHEAD", "7"))
CALENDAR_NOTIFY_CHECK_INTERVAL = int(os.getenv("CALENDAR_NOTIFY_CHECK_INTERVAL", "60"))
CALENDAR_NOTIFY_GRACE_MINUTES = int(os.getenv("CALENDAR_NOTIFY_GRACE_MINUTES", "60"))

EXPRESSION_MAP_FILE = os.getenv("EXPRESSION_MAP_FILE", "config/expression_map.yaml")

# ─── 歌（VOICEVOX ENGINE の歌声合成） ──────────────────────────────────────
# 発話は Web 高速版（api.tts.quest）を使うが、そちらには歌唱 API がないため
# 歌だけはローカルの VOICEVOX ENGINE 0.25.2 を使う。常駐していない場合は
# 歌機能だけが無効になり、他の機能には影響しない。
# コンテナから見たホストは slirp4netns の allow_host_loopback 経由（10.0.2.2）。
VOICEVOX_SING_URL     = os.getenv("VOICEVOX_SING_URL", "http://127.0.0.1:50021")
VOICEVOX_SING_TIMEOUT = float(os.getenv("VOICEVOX_SING_TIMEOUT", "180"))
SONG_CONFIG_DIR       = os.getenv("SONG_CONFIG_DIR", "config/songs")   # 楽譜 YAML
SONG_DIR              = os.getenv("SONG_DIR", "data/songs")            # 生成済み MP3
# スタックちゃんから見た Bridge の URL。MQTT に載せる audioUrl の組み立てに使うため、
# リクエストからは決められない（例: http://raspberrypi.local:8000）。
SONG_PUBLIC_BASE_URL  = os.getenv("SONG_PUBLIC_BASE_URL", "")
SONG_SAMPLE_RATE      = int(os.getenv("SONG_SAMPLE_RATE", "24000"))    # 発話（VOICEVOX）と同じ。変えると無音になることがある
SONG_BITRATE          = os.getenv("SONG_BITRATE", "64k")
SONG_PREBUILD_ON_START = os.getenv("SONG_PREBUILD_ON_START", "true").lower() == "true"
FFMPEG_BIN            = os.getenv("FFMPEG_BIN", "ffmpeg")

# ─── デバイスへの直接 HTTP ────────────────────────────────────────────────
# device/state の publish は30秒間隔のため、ウェイクワードのしきい値調整のように
# 「話すたびに変わる値」を見るには遅すぎる。そういう値だけ、デバイス本体の
# HTTP（GET /device）を Bridge 経由で直接読む。UI から変えられるよう
# app_settings の device_http_url が優先される。
DEVICE_HTTP_URL     = os.getenv("DEVICE_HTTP_URL", "")          # 例: http://192.168.10.30
DEVICE_HTTP_TIMEOUT = float(os.getenv("DEVICE_HTTP_TIMEOUT", "3"))

# ─── キャプチャ（写真・音声） ──────────────────────────────────────────────
# 一時保存（既定7日で自動削除）と記憶（keep_until が NULL＝ずっと残す）を分ける。
# 家族の顔が写るため、配信は Access で保護されたホスト名側のエンドポイントだけにし、
# 歌のような認証なしの静的配信には絶対に置かない。
CAPTURE_DIR          = os.getenv("CAPTURE_DIR", "data/captures")
CAPTURE_TEMP_DAYS    = int(os.getenv("CAPTURE_TEMP_DAYS", "7"))       # 一時保存の既定日数
CAPTURE_MAX_BYTES    = int(os.getenv("CAPTURE_MAX_BYTES", str(8 * 1024 * 1024)))
CAPTURE_CLEANUP_INTERVAL = int(os.getenv("CAPTURE_CLEANUP_INTERVAL", "3600"))

# 歌のトリガー（既定値。実運用の切り替えは UI（app_settings）で行う）
SONG_TRIGGER_ENABLED         = os.getenv("SONG_TRIGGER_ENABLED", "false").lower() == "true"
SONG_TRIGGER_CHECK_INTERVAL  = int(os.getenv("SONG_TRIGGER_CHECK_INTERVAL", "60"))
SONG_TRIGGER_LEAD_MINUTES    = int(os.getenv("SONG_TRIGGER_LEAD_MINUTES", "10"))    # 出発リミットの何分前から
SONG_TRIGGER_PREP_MINUTES    = int(os.getenv("SONG_TRIGGER_PREP_MINUTES", "10"))    # 準備バッファ
SONG_TRIGGER_TRAVEL_MINUTES  = int(os.getenv("SONG_TRIGGER_TRAVEL_MINUTES", "15"))  # 移動時間の既定値
SONG_QUIET_START             = os.getenv("SONG_QUIET_START", "22:00")
SONG_QUIET_END               = os.getenv("SONG_QUIET_END", "07:00")
SONG_COOLDOWN_MINUTES        = int(os.getenv("SONG_COOLDOWN_MINUTES", "30"))

# 「ふと歌う」（時折ひとりで歌い出す）
SONG_IDLE_ENABLED     = os.getenv("SONG_IDLE_ENABLED", "false").lower() == "true"
SONG_IDLE_CHECK_INTERVAL = int(os.getenv("SONG_IDLE_CHECK_INTERVAL", "900"))  # 15分
SONG_IDLE_MIN_HOURS   = float(os.getenv("SONG_IDLE_MIN_HOURS", "6"))   # 前に歌ってから最低これだけ空ける
SONG_IDLE_CHANCE      = float(os.getenv("SONG_IDLE_CHANCE", "0.25"))   # 条件を満たした回ごとに歌う確率
SONG_IDLE_START       = os.getenv("SONG_IDLE_START", "09:00")          # 歌い出してよい時間帯
SONG_IDLE_END         = os.getenv("SONG_IDLE_END", "20:00")

# Slack (Socket Mode — 両方設定されている場合のみ有効)
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN", "")

_JST = timezone(timedelta(hours=9))

_KNOWN_EXPRESSIONS = {"neutral", "happy", "sad", "sleepy", "angry", "doubt"}

# Explicitly export underscore-prefixed names so `from bridge.config import *` works
__all__ = [
    # stdlib / third-party re-exports (needed by main.py at module level)
    "asyncio", "io", "math", "os", "re", "socket", "sqlite3", "uuid", "json",
    "logging", "threading", "asynccontextmanager", "dataclass", "HTMLParser",
    "Protocol", "datetime", "timezone", "timedelta", "ZoneInfo", "ZoneInfoNotFoundError",
    "aiohttp", "ephem", "Image", "httpx", "openai", "mqtt", "yaml",
    "FastAPI", "Form", "HTTPException", "Query", "Request", "UploadFile", "File",
    "HTMLResponse", "RedirectResponse", "Jinja2Templates", "BaseModel", "load_dotenv",
    # config constants
    "VOICEVOX_URL", "VOICEVOX_SPEAKER", "VOICEVOX_API_KEY",
    "MQTT_BROKER", "MQTT_PORT", "MQTT_USERNAME", "MQTT_PASSWORD", "MQTT_TLS",
    "MQTT_DEVICE_ID", "MQTT_QOS", "MQTT_ACK_TIMEOUT",
    "OPENAI_API_KEY", "OPENCLAW_BASE_URL", "OPENCLAW_MODEL", "OPENCLAW_GATEWAY_TOKEN",
    "OPENCLAW_SESSION_KEY", "OPENCLAW_MAX_OUTPUT_TOKENS",
    "SPEAKER_ID_URL", "SPEAKER_ID_API_KEY", "SPEAKER_ID_THRESHOLD",
    "SPEAKER_ID_BROWSER_URL", "STT_MODEL",
    "LLM_BACKEND", "OPENAI_RESPONSES_BASE_URL", "OPENAI_RESPONSES_MODEL",
    "OPENAI_RESPONSES_MAX_OUTPUT_TOKENS", "OPENAI_RESPONSES_REASONING_EFFORT",
    "OPENAI_RESPONSES_SERVICE_TIER",
    "OPENAI_RESPONSES_WEB_SEARCH",
    "OPENAI_RESPONSES_WEB_SEARCH_TOOL", "OPENAI_RESPONSES_WEB_SEARCH_ON_DEMAND",
    "CHAT_PROVIDER", "CHAT_PROVIDER_MODEL", "CHAT_PROVIDER_RPM", "CHAT_PROVIDER_REASONING_EFFORT",
    "CEREBRAS_API_KEY", "GROQ_API_KEY", "MUSE_API_TOKEN",
    "DISABLE_SESSION_HISTORY", "DISABLE_TOOLS",
    "SESSION_SUMMARY_THRESHOLD", "SESSION_SUMMARY_MAX_TOKENS",
    "DB_PATH", "CALENDAR_ENABLED", "GOOGLE_GEOLOCATION_API_KEY",
    "TRAVEL_DISTANCE_THRESHOLD_KM",
    "WEATHER_NOTIFY_RAIN", "WEATHER_CHECK_INTERVAL", "WEATHER_RAIN_THRESHOLD",
    "WEATHER_RAIN_SUDDEN_MUL",
    "_NOWCAST_ZOOM", "_NOWCAST_COLOR_MAP",
    "P2PQUAKE_ENABLED", "P2PQUAKE_WS_URL", "P2PQUAKE_MIN_SCALE",
    "P2PQUAKE_TSUNAMI_TARGET_AREAS", "EARTHQUAKE_LOG_MAX_ROWS",
    "ISS_NOTIFY_ENABLED", "ISS_MIN_ELEVATION", "ISS_NOTIFY_AHEAD",
    "ISS_OEM_URL", "ISS_OEM_CACHE_FILE", "ISS_OEM_REFRESH_HOURS",
    "GOOGLE_CREDENTIALS_FILE", "GOOGLE_TOKEN_DIR",
    "CALENDAR_SYNC_INTERVAL_MINUTES", "CALENDAR_DEFAULT_NOTIFY_MINUTES",
    "CALENDAR_SYNC_DAYS_AHEAD", "CALENDAR_NOTIFY_CHECK_INTERVAL",
    "CALENDAR_NOTIFY_GRACE_MINUTES",
    "EXPRESSION_MAP_FILE", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
    "VOICEVOX_SING_URL", "VOICEVOX_SING_TIMEOUT",
    "SONG_CONFIG_DIR", "SONG_DIR", "SONG_PUBLIC_BASE_URL",
    "SONG_SAMPLE_RATE", "SONG_BITRATE", "SONG_PREBUILD_ON_START", "FFMPEG_BIN",
    "SONG_TRIGGER_ENABLED", "SONG_TRIGGER_CHECK_INTERVAL", "SONG_TRIGGER_LEAD_MINUTES",
    "SONG_TRIGGER_PREP_MINUTES", "SONG_TRIGGER_TRAVEL_MINUTES",
    "SONG_QUIET_START", "SONG_QUIET_END", "SONG_COOLDOWN_MINUTES",
    "SONG_IDLE_ENABLED", "SONG_IDLE_CHECK_INTERVAL", "SONG_IDLE_MIN_HOURS",
    "SONG_IDLE_CHANCE", "SONG_IDLE_START", "SONG_IDLE_END",
    "CAPTURE_DIR", "CAPTURE_TEMP_DAYS", "CAPTURE_MAX_BYTES", "CAPTURE_CLEANUP_INTERVAL",
    "DEVICE_HTTP_URL", "DEVICE_HTTP_TIMEOUT",
    "_JST", "_KNOWN_EXPRESSIONS",
]
