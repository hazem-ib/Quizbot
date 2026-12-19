import os
import io
import re
import csv
import json
import html
import hmac
import hashlib
import gzip as _gzip
import logging
import platform
import urllib.parse
import asyncio
import random
import secrets
import time
import threading
import subprocess
import sys
import uuid
import math
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any, Literal, Tuple
import psycopg2
from psycopg2 import pool
from psycopg2.extras import execute_values
from psycopg2.extensions import TRANSACTION_STATUS_IDLE
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header, Request, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator
from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Poll,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PollAnswerHandler,
    PollHandler,
    filters,
    ContextTypes,
)



# --- Language files (English shown, Arabic preserved) -----------------
# One file per language in api/locales/ (en.json, ar.json) sharing the
# same stable keys under "strings". Arabic is the source text in the
# markup/code; outgoing bot text/buttons are translated through the
# paired keys. Adding a language later is just a new file in that
# folder -- the loader discovers it and no interface logic changes.
# There is intentionally no language button in the UI right now.
def _load_locales():
    """Discover api/locales/<code>.json files -> {code: {key: text}}."""
    locales = {}
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locales")
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return locales
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                data = json.load(fh)
            strings = data.get("strings") if isinstance(data, dict) else None
            if isinstance(strings, dict) and strings:
                locales[name[:-5]] = {str(k): str(v) for k, v in strings.items() if k and v}
        except Exception:
            continue
    return locales

_LOCALES = _load_locales()
# Arabic source text -> English, paired by the shared stable keys.
_I18N_EN = {
    _LOCALES["ar"][key]: text
    for key, text in _LOCALES.get("en", {}).items()
    if key in _LOCALES.get("ar", {})
}
_I18N_LONG = sorted((k for k in _I18N_EN if len(k) >= 12), key=len, reverse=True)
# Dynamic composed labels (frag_* keys) also translate inside longer text.
_I18N_FRAG = sorted(
    (_LOCALES["ar"][key] for key in _LOCALES.get("en", {})
     if key.startswith("frag_") and key in _LOCALES.get("ar", {})),
    key=len, reverse=True)
_USER_LANG_CACHE: Dict[Any, str] = {}
_I18N_PATTERNS = [
    (re.compile(r"(\d+) سؤال"), r"\1 questions"),
    (re.compile(r"(\d+) أسئلة"), r"\1 questions"),
    (re.compile(r"(\d+) مشارك"), r"\1 participants"),
    (re.compile(r"(\d+) إجابة"), r"\1 answers"),
    (re.compile(r"(\d+) دقيقة و(\d+) ثانية"), r"\1 min \2 sec"),
    (re.compile(r"من (\d+)"), r"from \1"),
    (re.compile(r"إلى «"), "to «"),
    (re.compile(r"(\d+) يوم"), r"\1 days"),
    (re.compile(r"(\d+) ساعة"), r"\1 hours"),
    (re.compile(r"(\d+) دقيقة"), r"\1 min"),
    (re.compile(r"(\d+) ثانية"), r"\1 sec"),
    (re.compile(r"(\d+) ثوانٍ"), r"\1 sec"),
    (re.compile(r"سؤال (\d+) من (\d+)"), r"Question \1 of \2"),
    (re.compile(r"(\d+(?:\.\d+)?)٪"), r"\1%"),
]

def _tr_en(text):
    """Translate Arabic UI text to English; leave user content untouched.

    Exact matches first, then long known UI phrases inside composed
    strings, then numeric patterns. Short words are never replaced inside
    longer text, so bank names and question text stay as written.
    """
    if not isinstance(text, str) or not text:
        return text
    if not re.search(r"[\u0600-\u06FF]", text):
        return text
    stripped = text.strip()
    if stripped in _I18N_EN:
        return text.replace(stripped, _I18N_EN[stripped], 1)
    out = text
    for phrase in _I18N_LONG:
        if phrase in out:
            out = out.replace(phrase, _I18N_EN[phrase])
    for phrase in _I18N_FRAG:
        if phrase in out:
            out = out.replace(phrase, _I18N_EN[phrase])
    for pattern, repl in _I18N_PATTERNS:
        out = pattern.sub(repl, out)
    out = out.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    return out

def _get_user_lang(chat_id) -> str:
    """Stored language for a chat/user; English is the default."""
    try:
        key = int(chat_id)
    except (TypeError, ValueError):
        return "en"
    if key in _USER_LANG_CACHE:
        return _USER_LANG_CACHE[key]
    lang = "en"
    try:
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT value FROM config WHERE key = %s", (f"lang:{key}",))
                row = c.fetchone()
                if row and row[0] in ("en", "ar"):
                    lang = row[0]
    except Exception:
        lang = "en"
    _USER_LANG_CACHE[key] = lang
    return lang

def _set_user_lang(chat_id, lang: str) -> str:
    lang = "ar" if lang == "ar" else "en"
    try:
        key = int(chat_id)
    except (TypeError, ValueError):
        return lang
    _USER_LANG_CACHE[key] = lang
    try:
        with PooledConn() as conn:
            with conn.cursor() as c:
                c.execute(
                    """INSERT INTO config (key, value) VALUES (%s, %s)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                    (f"lang:{key}", lang),
                )
            conn.commit()
    except Exception:
        logger.warning("Could not persist language for %s", key)
    return lang

def _translate_markup(markup):
    try:
        rows = getattr(markup, "inline_keyboard", None)
        if not rows:
            return markup
        new_rows = []
        for row in rows:
            new_row = []
            for btn in row:
                new_row.append(InlineKeyboardButton(
                    _tr_en(btn.text),
                    url=getattr(btn, "url", None),
                    callback_data=getattr(btn, "callback_data", None),
                    web_app=getattr(btn, "web_app", None),
                    switch_inline_query=getattr(btn, "switch_inline_query", None),
                    switch_inline_query_current_chat=getattr(
                        btn, "switch_inline_query_current_chat", None),
                ))
            new_rows.append(new_row)
        return InlineKeyboardMarkup(new_rows)
    except Exception:
        return markup

def _install_bot_translation():
    """Translate outgoing bot text/buttons per chat language (default en)."""
    if getattr(Bot, "_quizbot_i18n_installed", False):
        return
    Bot._quizbot_i18n_installed = True
    orig_send_message = Bot.send_message
    orig_edit_text = Bot.edit_message_text
    orig_send_document = Bot.send_document
    orig_answer_cb = Bot.answer_callback_query
    orig_send_poll = Bot.send_poll
    orig_send_photo = Bot.send_photo

    async def send_message(self, chat_id, text, *args, **kwargs):
        if _get_user_lang(chat_id) == "en":
            text = _tr_en(text)
            if kwargs.get("reply_markup") is not None:
                kwargs["reply_markup"] = _translate_markup(kwargs["reply_markup"])
        return await orig_send_message(self, chat_id, text, *args, **kwargs)

    async def edit_message_text(self, text, *args, **kwargs):
        chat_id = kwargs.get("chat_id")
        if chat_id is None or _get_user_lang(chat_id) == "en":
            text = _tr_en(text)
            if kwargs.get("reply_markup") is not None:
                kwargs["reply_markup"] = _translate_markup(kwargs["reply_markup"])
        return await orig_edit_text(self, text, *args, **kwargs)

    async def send_document(self, chat_id, document, *args, **kwargs):
        if _get_user_lang(chat_id) == "en":
            if kwargs.get("caption"):
                kwargs["caption"] = _tr_en(kwargs["caption"])
            if kwargs.get("reply_markup") is not None:
                kwargs["reply_markup"] = _translate_markup(kwargs["reply_markup"])
        return await orig_send_document(self, chat_id, document, *args, **kwargs)

    async def answer_callback_query(self, callback_query_id, *args, **kwargs):
        if kwargs.get("text"):
            kwargs["text"] = _tr_en(kwargs["text"])
        return await orig_answer_cb(self, callback_query_id, *args, **kwargs)

    async def send_poll(self, chat_id, question, options, *args, **kwargs):
        if _get_user_lang(chat_id) == "en":
            question = _tr_en(question)
            options = [_tr_en(o) if isinstance(o, str) else o for o in options]
            if kwargs.get("explanation"):
                kwargs["explanation"] = _tr_en(kwargs["explanation"])
            if kwargs.get("reply_markup") is not None:
                kwargs["reply_markup"] = _translate_markup(kwargs["reply_markup"])
        return await orig_send_poll(self, chat_id, question, options, *args, **kwargs)

    async def send_photo(self, chat_id, photo, *args, **kwargs):
        if _get_user_lang(chat_id) == "en":
            if kwargs.get("caption"):
                kwargs["caption"] = _tr_en(kwargs["caption"])
            if kwargs.get("reply_markup") is not None:
                kwargs["reply_markup"] = _translate_markup(kwargs["reply_markup"])
        return await orig_send_photo(self, chat_id, photo, *args, **kwargs)

    Bot.send_message = send_message
    Bot.send_poll = send_poll
    Bot.send_photo = send_photo
    Bot.edit_message_text = edit_message_text
    Bot.send_document = send_document
    Bot.answer_callback_query = answer_callback_query

def extract_pdf_mcq_rows(pdf_bytes: bytes) -> Dict[str, Any]:
    """Load the PDF parser only when a PDF import is requested."""
    try:
        from api.pdf_mcq_importer import extract_pdf_mcq_rows as _extract
    except Exception as exc:
        raise ValueError("وحدة استيراد PDF غير متوفرة حالياً على السيرفر.") from exc
    return _extract(pdf_bytes)


# --- PDF generation guard: many concurrent exports must not crush
# the server. At most 2 generations run at once, others wait in a
# bounded queue; identical inputs reuse a cached result; the same
# user repeating the same export joins the in-flight one.
_PDF_GEN_SEMAPHORE = threading.BoundedSemaphore(2)
_PDF_CACHE: Dict[str, Any] = {}
_PDF_INFLIGHT: Dict[str, Any] = {}
_PDF_GUARD_LOCK = threading.Lock()
_PDF_CACHE_TTL_SECONDS = 600.0
_PDF_QUEUE_TIMEOUT_SECONDS = 90.0


def _pdf_cache_key(bank_name, questions, solved, settings):
    material = json.dumps(
        {"name": bank_name, "solved": bool(solved),
         "settings": settings or {}, "questions": questions},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _build_pdf_guarded(user_id, bank_name, questions, solved=False, settings=None):
    key = _pdf_cache_key(bank_name, questions, solved, settings)
    now = time.monotonic()
    with _PDF_GUARD_LOCK:
        hit = _PDF_CACHE.get(key)
        if hit and now - hit[0] < _PDF_CACHE_TTL_SECONDS:
            return hit[1]
        event = _PDF_INFLIGHT.get(key)
        if event is None:
            event = threading.Event()
            _PDF_INFLIGHT[key] = event
            owner = True
        else:
            owner = False
    if not owner:
        if not event.wait(timeout=_PDF_QUEUE_TIMEOUT_SECONDS + 120):
            raise HTTPException(
                status_code=503,
                detail="جارٍ إنشاء ملف PDF مماثل حاليًا. حاول مرة أخرى بعد قليل.")
        with _PDF_GUARD_LOCK:
            hit = _PDF_CACHE.get(key)
        if hit:
            return hit[1]
        raise HTTPException(
            status_code=503,
            detail="تعذر إنشاء ملف PDF حاليًا بسبب ضغط الطلبات. حاول مرة أخرى بعد قليل.")
    try:
        if not _PDF_GEN_SEMAPHORE.acquire(timeout=_PDF_QUEUE_TIMEOUT_SECONDS):
            raise HTTPException(
                status_code=503,
                detail="الخادم مشغول بإنشاء ملفات PDF أخرى حاليًا. حاول مرة أخرى بعد قليل.")
        try:
            pdf = build_bank_pdf_bytes(
                bank_name, questions, solved=solved, settings=settings)
        finally:
            _PDF_GEN_SEMAPHORE.release()
        with _PDF_GUARD_LOCK:
            if len(_PDF_CACHE) > 8:
                _PDF_CACHE.clear()
            _PDF_CACHE[key] = (time.monotonic(), pdf)
        return pdf
    finally:
        with _PDF_GUARD_LOCK:
            _PDF_INFLIGHT.pop(key, None)
        event.set()


def build_bank_pdf_bytes(
    bank_name: str,
    questions: list,
    solved: bool = False,
    settings: Optional[dict] = None,
) -> bytes:
    """Load PyMuPDF/export code only when a PDF export is requested."""
    try:
        from api.pdf_bank_exporter import build_bank_pdf_bytes as _build
    except Exception as exc:
        raise RuntimeError("وحدة تصدير PDF غير متوفرة حالياً على السيرفر.") from exc
    return _build(bank_name, questions, solved=solved, settings=settings)


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
OWNER_ID = os.environ.get("OWNER_ID", "").strip()
TELEGRAM_INIT_DATA_MAX_AGE_SECONDS = 24 * 60 * 60
TELEGRAM_INIT_DATA_FUTURE_TOLERANCE_SECONDS = 30
PDF_WEB_IMPORT_ENABLED = False
logger = logging.getLogger(__name__)
_install_bot_translation()
_collective_quiz_timeout_worker_task: Optional[asyncio.Task] = None
_WORKER_ID = uuid.uuid4().hex
_active_publish_jobs = set()
_active_pdf_jobs = set()
_active_jobs_lock = threading.Lock()
_background_job_tasks = set()
_background_update_tasks = set()
_processed_update_ids: Dict[int, float] = {}
_inflight_update_ids: Dict[int, float] = {}
_processed_update_lock = threading.Lock()
_UPDATE_DEDUPE_TTL_SECONDS = 60 * 60
_UPDATE_DEDUPE_MAX = 10000
_dedupe_last_prune = 0.0
# One shared, initialized bot Application for webhook updates. Building
# a fresh PTB Application per update paid a get_me HTTPS round-trip +
# new httpx pool before every /start, callback and poll answer.
_shared_bot_app = None
_shared_bot_app_lock = None  # asyncio.Lock, created lazily in-loop
_bot_username_cache = ""
_CSV_MAX_BYTES = 10 * 1024 * 1024
_CSV_MAX_ROWS = 5000
_PDF_MAX_BYTES = 25 * 1024 * 1024
_TERMINAL_PUBLISH_STATUSES = (
    "completed", "partial_failed", "partial_uncertain", "uncertain", "failed", "cancelled",
)


def _bot_commands(lang="en"):
    if lang == "ar":
        return [
            BotCommand("start", "فتح لوحة الإدارة أو بدء اختبار"),
            BotCommand("app", "فتح الاختبارات الإلكترونية"),
            BotCommand("stop", "إيقاف الاختبار الجاري"),
            BotCommand("skip", "تخطي السؤال الجماعي الحالي"),
            BotCommand("id", "عرض معرّف المحادثة"),
        ]
    return [
        BotCommand("start", "Open the admin panel or start a quiz"),
        BotCommand("app", "Open the online exams"),
        BotCommand("stop", "Stop the current quiz"),
        BotCommand("skip", "Skip the current group question"),
        BotCommand("id", "Show the chat ID"),
    ]


async def _publish_bot_commands(bot=None):
    """Keep Telegram's command menu current (incl. /app) on deploy.

    Publishing only the default scope was not enough: a command list
    previously set (e.g. via BotFather) for all-private-chats or for
    the Arabic language overrides the default in the owner's client,
    so /app never appeared. Publish every scope the menu can be
    resolved from, for the default and Arabic/English languages,
    then read the private-chat list back and log what Telegram
    actually stored. Failures propagate to the caller, which logs
    them; nothing is swallowed here.
    """
    if bot is None and not BOT_TOKEN:
        logger.warning("Bot commands not published: BOT_TOKEN is not configured")
        return []
    scopes = [
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
        BotCommandScopeAllChatAdministrators(),
    ]
    languages = [None, "ar", "en"]

    async def _publish(active_bot):
        for scope in scopes:
            for language in languages:
                await active_bot.set_my_commands(
                    _bot_commands(language or "en"), scope=scope,
                    language_code=language)
        stored = await active_bot.get_my_commands(
            scope=BotCommandScopeAllPrivateChats(), language_code="ar")
        names = [command.command for command in stored]
        logger.info(
            "Bot commands published and verified: %s", ", ".join(names))
        if "app" not in names:
            raise RuntimeError(
                f"Telegram command menu verification failed: {names}")
        return stored

    if bot is not None:
        return await _publish(bot)
    async with Bot(BOT_TOKEN) as active_bot:
        return await _publish(active_bot)


async def _startup_background():
    """DB init / cleanup / job recovery, off the serving path.

    Lifespan startup used to await all of this before uvicorn accepted
    a single request: after every deploy/restart the Mini App sat on
    the auth spinner and Telegram webhook deliveries queued (and
    retried with backoff, so /start replies arrived minutes late)
    while ~126 sequential DDL round-trips ran against the remote DB.
    Serve immediately; schema already exists in production, and the
    schema-version fast path makes this a single query anyway.
    """
    # Init must not latch on failure: retry with backoff until it
    # succeeds (e.g. DB still waking after a deploy). Serving and
    # auth proceed meanwhile; they never hard-fail on init state.
    # Publish the command menu first: it must not wait behind DB
    # init (a failing init loop previously delayed /app forever).
    for publish_attempt in range(3):
        try:
            await _publish_bot_commands()
            break
        except Exception:
            logger.exception(
                "Publishing bot commands failed (attempt %s)",
                publish_attempt + 1)
            if publish_attempt < 2:
                await asyncio.sleep(2 ** publish_attempt)
    attempt = 0
    while True:
        try:
            await run_in_threadpool(init_db)
            break
        except Exception:
            attempt += 1
            delay = min(2 ** attempt, 30)
            logger.exception(
                "Startup DB init failed (attempt %s); retrying in %ss",
                attempt, delay,
            )
            await asyncio.sleep(delay)
    try:
        await run_in_threadpool(cleanup_old_logs)
    except Exception:
        logger.exception("Startup cleanup failed")
    try:
        await _recover_orphaned_jobs()
    except Exception:
        logger.exception("Startup job recovery failed")


@asynccontextmanager
async def _lifespan(_app):
    global _collective_quiz_timeout_worker_task
    asyncio.create_task(_startup_background())
    if BOT_TOKEN and (
        _collective_quiz_timeout_worker_task is None
        or _collective_quiz_timeout_worker_task.done()
    ):
        _collective_quiz_timeout_worker_task = asyncio.create_task(
            _collective_quiz_timeout_worker()
        )
    try:
        yield
    finally:
        task = _collective_quiz_timeout_worker_task
        _collective_quiz_timeout_worker_task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for job_task in list(_background_job_tasks):
            job_task.cancel()


app = FastAPI(title="Quiz Management & Governance System", lifespan=_lifespan)
_APP_STARTED_AT = time.monotonic()

try:
    from api.health import router as health_router
except ImportError:
    from src.api.health import router as health_router

app.include_router(health_router)
# Compress JSON/HTML payloads (question lists are ~1MB raw). Level 6
# balances CPU vs size; small responses are left alone.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


@app.middleware("http")
async def add_server_timing(request: Request, call_next):
    started_at = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - started_at) * 1000
    response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.2f}"
    return response


@app.exception_handler(psycopg2.OperationalError)
@app.exception_handler(psycopg2.InterfaceError)
async def handle_database_connection_error(request: Request, exc: Exception):
    logger.exception("Database connection failed while handling %s", request.url.path)
    return JSONResponse(
        status_code=503,
        content={"detail": "قاعدة البيانات غير متاحة مؤقتًا. حاول مرة أخرى بعد قليل."},
    )


db_pool: Optional[pool.ThreadedConnectionPool] = None
_db_initialized = False
_cleanup_last_run = 0.0
_cleanup_lock = threading.Lock()
_pool_lock = threading.Lock()
# Last-return timestamps per pooled connection (by id) so checkout
# validation (SELECT 1) only runs after a connection sat idle, instead
# of adding a DB round-trip to every single query block.
_conn_last_used: Dict[int, Tuple[float, Any]] = {}  # id -> (time, conn ref)
_CONN_VALIDATE_IDLE_SECONDS = 60.0
_conn_timeouts_applied: Dict[int, Any] = {}
_POOL_WAIT_SECONDS = 5.0
_db_init_lock = threading.Lock()
CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60
# Short-TTL actor cache: verify_actor runs on every API request and used
# to cost 2 DB round-trips (config owner + admin row) each time. 15s TTL,
# invalidated immediately on admin create/update/delete.
_ACTOR_CACHE_TTL_SECONDS = 15.0
_student_actor_cache: Dict[int, Any] = {}
_actor_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}
_actor_cache_lock = threading.Lock()


def _invalidate_actor_cache(user_id: Optional[int] = None):
    with _actor_cache_lock:
        if user_id is None:
            _actor_cache.clear()
        else:
            _actor_cache.pop(int(user_id), None)

_job_controls: Dict[int, str] = {}
_job_controls_lock = threading.Lock()


def _set_job_control(job_id: int, state: str):
    with _job_controls_lock:
        _job_controls[job_id] = state


def _get_job_control(job_id: int) -> str:
    with _job_controls_lock:
        return _job_controls.get(job_id, "running")


def _clear_job_control(job_id: int):
    with _job_controls_lock:
        _job_controls.pop(job_id, None)


def _claim_telegram_update(update_id) -> str:
    """Bounded in-memory webhook dedupe.

    Returns "new" (caller must process, then _complete/_release),
    "duplicate" (already fully processed; safe to ack), or
    "in_progress" (a concurrent/retry delivery while the first attempt
    is still running; caller should return 503 so Telegram retries
    later instead of acking and losing the update if the first attempt
    dies). Previously every first delivery was acked as processed even
    when the handler failed silently, so /start could vanish with no
    reply and no Telegram retry.
    """
    try:
        uid = int(update_id)
    except (TypeError, ValueError):
        return "new"
    global _dedupe_last_prune
    now = time.monotonic()
    with _processed_update_lock:
        # Pruning scanned both dicts (up to 10k entries) on every
        # webhook; once a minute is plenty for a 1h TTL.
        if now - _dedupe_last_prune > 60:
            _dedupe_last_prune = now
            for store in (_processed_update_ids, _inflight_update_ids):
                expired = [k for k, ts in store.items()
                           if now - ts > _UPDATE_DEDUPE_TTL_SECONDS]
                for k in expired:
                    store.pop(k, None)
        if uid in _processed_update_ids:
            return "duplicate"
        if uid in _inflight_update_ids:
            return "in_progress"
        _inflight_update_ids[uid] = now
        while len(_inflight_update_ids) > _UPDATE_DEDUPE_MAX:
            _inflight_update_ids.pop(next(iter(_inflight_update_ids)), None)
    return "new"


def _complete_telegram_update(update_id):
    try:
        uid = int(update_id)
    except (TypeError, ValueError):
        return
    with _processed_update_lock:
        _inflight_update_ids.pop(uid, None)
        _processed_update_ids[uid] = time.monotonic()
        while len(_processed_update_ids) > _UPDATE_DEDUPE_MAX:
            _processed_update_ids.pop(next(iter(_processed_update_ids)), None)


def _release_telegram_update(update_id):
    try:
        uid = int(update_id)
    except (TypeError, ValueError):
        return
    with _processed_update_lock:
        _inflight_update_ids.pop(uid, None)


def _csv_safe_cell(value) -> str:
    text = "" if value is None else str(value)
    stripped = text.lstrip(" \t\r\n")
    if text[:1] in ("\t", "\r") or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def _clean_db_url(url: str) -> str:
    if "channel_binding" not in url:
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    parts = urlsplit(url)
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"])
    return urlunsplit(parts._replace(query=query))


def _telegram_webhook_secret(bot_token: str) -> str:
    return hmac.new(bot_token.encode(), b"QuizbotTelegramWebhookSecret", hashlib.sha256).hexdigest()


def _is_valid_telegram_webhook_secret(received_secret: str, bot_token: str) -> bool:
    if not (received_secret and bot_token):
        return False
    return hmac.compare_digest(
        _telegram_webhook_secret(bot_token).encode(),
        str(received_secret).encode("utf-8", "surrogatepass"),
    )


def get_pool() -> pool.ThreadedConnectionPool:
    global db_pool
    if not DATABASE_URL:
        raise HTTPException(status_code=500, detail="متغير DATABASE_URL غير مضاف في إعدادات البيئة.")
    if db_pool is None:
        with _pool_lock:
            if db_pool is None:
                # NOTE: never pass libpq options="-c ..." here. The
                # production DATABASE_URL goes through a connection
                # pooler (Neon/PgBouncer), which rejects unknown
                # startup parameters with FATAL "unsupported startup
                # parameter: options" — every connection then fails
                # and auth reports the DB as unavailable (the
                # 2026-12-14 lockout). Timeouts are applied per
                # connection with SET in PooledConn instead, where a
                # failure is non-fatal. Pool stays small: free-tier
                # Postgres connection limits are low.
                db_pool = pool.ThreadedConnectionPool(
                    minconn=1,
                    maxconn=8,
                    dsn=_clean_db_url(DATABASE_URL),
                    sslmode="require",
                    connect_timeout=10,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3,
                )
    return db_pool


class PooledConn:
    def __init__(self, readonly: bool = False):
        self.conn = None
        self._pool = None
        self._readonly = readonly

    def __enter__(self):
        try:
            self._pool = get_pool()
        except psycopg2.Error as exc:
            logger.exception("Failed to initialize the database connection pool")
            raise HTTPException(
                status_code=503,
                detail="قاعدة البيانات غير متاحة مؤقتًا. حاول مرة أخرى بعد قليل.",
            ) from exc

        for attempt in range(2):
            try:
                # Bounded wait for a free connection instead of
                # failing instantly when the small pool is busy.
                _deadline = time.monotonic() + _POOL_WAIT_SECONDS
                while True:
                    try:
                        self.conn = self._pool.getconn()
                        break
                    except pool.PoolError:
                        if time.monotonic() >= _deadline:
                            raise
                        time.sleep(0.05)
                if self.conn.closed:
                    self._pool.putconn(self.conn, close=True)
                    self.conn = None
                    continue

                _entry = _conn_last_used.get(id(self.conn))
                last_used = _entry[0] if _entry and _entry[1] is self.conn else 0.0
                if time.monotonic() - last_used > _CONN_VALIDATE_IDLE_SECONDS:
                    previous_autocommit = self.conn.autocommit
                    self.conn.autocommit = True
                    with self.conn.cursor() as cursor:
                        cursor.execute("SELECT 1")
                    self.conn.autocommit = self._readonly or previous_autocommit
                elif self._readonly:
                    self.conn.autocommit = True
                # Apply query timeouts once per connection via SET
                # (never via startup options: the pooler rejects
                # those). Non-fatal if the pooler refuses SET.
                _applied = _conn_timeouts_applied.get(id(self.conn))
                if _applied is not self.conn:
                    _prev_autocommit = self.conn.autocommit
                    try:
                        self.conn.autocommit = True
                        with self.conn.cursor() as cursor:
                            cursor.execute(
                                "SET statement_timeout = 60000; "
                                "SET lock_timeout = 10000; "
                                "SET idle_in_transaction_session_timeout = 60000"
                            )
                        # Only mark applied after success so a failed
                        # SET is retried on the next checkout.
                        _conn_timeouts_applied[id(self.conn)] = self.conn
                    except Exception:
                        logger.warning(
                            "Could not apply DB session timeouts; continuing",
                            exc_info=True,
                        )
                        try:
                            self.conn.rollback()
                        except Exception:
                            pass
                    finally:
                        try:
                            self.conn.autocommit = _prev_autocommit
                        except Exception:
                            pass
                return self.conn
            except pool.PoolError as exc:
                logger.warning("Database connection pool is exhausted: %s", exc)
                raise HTTPException(
                    status_code=503,
                    detail="الخدمة مشغولة مؤقتًا. حاول مرة أخرى بعد قليل.",
                ) from exc
            except psycopg2.Error as exc:
                if self.conn is not None:
                    self._pool.putconn(self.conn, close=True)
                    self.conn = None
                if attempt == 1:
                    logger.exception("Database connection validation failed after retry")
                    raise HTTPException(
                        status_code=503,
                        detail="قاعدة البيانات غير متاحة مؤقتًا. حاول مرة أخرى بعد قليل.",
                    ) from exc

        raise HTTPException(
            status_code=503,
            detail="قاعدة البيانات غير متاحة مؤقتًا. حاول مرة أخرى بعد قليل.",
        )

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.conn is None:
            return
        try:
            if self.conn.closed:
                self._pool.putconn(self.conn, close=True)
                return
            if self._readonly:
                if self.conn.autocommit:
                    self.conn.autocommit = False
            elif exc_type is not None or self.conn.get_transaction_status() != TRANSACTION_STATUS_IDLE:
                self.conn.rollback()
            _conn_last_used[id(self.conn)] = (time.monotonic(), self.conn)
            self._pool.putconn(self.conn)
        except Exception:
            try:
                self._pool.putconn(self.conn, close=True)
            except Exception:
                pass


# Bump whenever init_db's DDL changes. When the stored version matches,
# startup skips all ~126 DDL statements (each a round-trip to the
# remote DB, in one transaction holding locks) and does one SELECT.
_SCHEMA_VERSION = "2026-12-19.3"


def _schema_is_current() -> bool:
    try:
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT value FROM config WHERE key = 'schema_version'")
                row = c.fetchone()
        return bool(row and row[0] == _SCHEMA_VERSION)
    except Exception:
        # Fresh DB (no config table yet) or transient failure: run the
        # full idempotent DDL below.
        return False


def _wait_for_db_init(timeout: float = 3.0):
    """Hot paths: wait briefly if startup init is in progress, then
    proceed regardless. Never run DDL inline and never hard-fail
    because init is pending/failed — the schema exists in
    production, background init retries until success, and a real
    DB failure surfaces as a retryable 503 from the query itself."""
    if _db_initialized:
        return
    if _db_init_lock.acquire(timeout=timeout):
        # No init running (not started yet, or failed and awaiting
        # background retry): proceed; do not run DDL on this path.
        _db_init_lock.release()


_ONLINE_EXAMS_DDL = (
    """
                    CREATE TABLE IF NOT EXISTS online_exams (
                        id SERIAL PRIMARY KEY,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        bank_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                        question_count INTEGER NOT NULL DEFAULT 0,
                        duration_minutes INTEGER NOT NULL DEFAULT 0,
                        question_seconds INTEGER NOT NULL DEFAULT 0,
                        shuffle_questions BOOLEAN NOT NULL DEFAULT FALSE,
                        shuffle_options BOOLEAN NOT NULL DEFAULT FALSE,
                        explanation_mode TEXT NOT NULL DEFAULT 'after_submit',
                        show_result BOOLEAN NOT NULL DEFAULT TRUE,
                        pass_percent DOUBLE PRECISION NOT NULL DEFAULT 50,
                        max_attempts INTEGER NOT NULL DEFAULT 0,
                        opens_at TIMESTAMP WITH TIME ZONE,
                        closes_at TIMESTAMP WITH TIME ZONE,
                        status TEXT NOT NULL DEFAULT 'draft',
                        allow_section_selection BOOLEAN NOT NULL DEFAULT TRUE,
                        excluded_categories JSONB NOT NULL DEFAULT '[]'::jsonb,
                        created_by BIGINT,
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
                    )
                """,
    """
                    CREATE TABLE IF NOT EXISTS online_exam_attempts (
                        id BIGSERIAL PRIMARY KEY,
                        exam_id INTEGER NOT NULL REFERENCES online_exams(id) ON DELETE CASCADE,
                        user_id BIGINT NOT NULL,
                        user_name TEXT NOT NULL DEFAULT '',
                        questions_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
                        answers JSONB NOT NULL DEFAULT '{}'::jsonb,
                        score INTEGER,
                        total_mcq INTEGER,
                        percent DOUBLE PRECISION,
                        passed BOOLEAN,
                        started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        submitted_at TIMESTAMP WITH TIME ZONE,
                        expires_at TIMESTAMP WITH TIME ZONE,
                        question_seconds INTEGER NOT NULL DEFAULT 0
                    )
                """,
    "ALTER TABLE online_exams ADD COLUMN IF NOT EXISTS allow_section_selection BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE online_exams ADD COLUMN IF NOT EXISTS excluded_categories JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE online_exams ADD COLUMN IF NOT EXISTS question_seconds INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE online_exam_attempts ADD COLUMN IF NOT EXISTS question_seconds INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE online_exam_attempts ADD COLUMN IF NOT EXISTS section_title TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE online_exam_attempts ADD COLUMN IF NOT EXISTS excluded_categories JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE online_exam_attempts ADD COLUMN IF NOT EXISTS current_index INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS saved_questions (
           id BIGSERIAL PRIMARY KEY,
           user_id BIGINT NOT NULL,
           question_id INTEGER NOT NULL,
           bank_id INTEGER,
           bank_name TEXT NOT NULL DEFAULT '',
           snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
           created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
           UNIQUE (user_id, question_id)
       )""",
    "CREATE INDEX IF NOT EXISTS idx_saved_questions_user ON saved_questions(user_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_online_exams_status_id ON online_exams(status, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_online_exam_attempts_exam_user ON online_exam_attempts(exam_id, user_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_online_exam_attempts_user ON online_exam_attempts(user_id, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_online_exam_attempts_exam_submitted ON online_exam_attempts(exam_id, submitted_at DESC)",
)
_online_exams_schema_ready = False
_online_exams_schema_lock = threading.Lock()


def _ensure_online_exam_tables(cursor) -> None:
    for statement in _ONLINE_EXAMS_DDL:
        cursor.execute(statement)


def _ensure_online_exams_schema(retryable_http: bool = True) -> None:
    """Create the online-exam tables in their own small transaction.

    The full init_db DDL is one large transaction; if it is still
    running (or fails on a lock timeout) right after a deploy, the
    exam endpoints used to 500 on the missing tables and took the
    whole dashboard load down with them. Ensuring just these tables
    first, separately committed, makes the feature self-healing.
    """
    global _online_exams_schema_ready
    if _online_exams_schema_ready:
        return
    with _online_exams_schema_lock:
        if _online_exams_schema_ready:
            return
        _ensure_online_exams_schema_locked(retryable_http)


def _ensure_online_exams_schema_locked(retryable_http: bool = True) -> None:
    global _online_exams_schema_ready
    try:
        with PooledConn() as conn:
            with conn.cursor() as c:
                _ensure_online_exam_tables(c)
            conn.commit()
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to ensure online exam tables")
        if not retryable_http:
            raise
        raise HTTPException(
            status_code=503,
            detail="الاختبارات الإلكترونية غير متاحة مؤقتًا. حاول مرة أخرى بعد قليل.",
        ) from exc
    _online_exams_schema_ready = True


_admin_permission_schema_ready = False
_admin_permission_schema_lock = threading.Lock()


def _ensure_admin_permission_schema() -> None:
    """Self-heal admins.can_manage_online_exams outside full init_db.

    PR #24 added this column to init_db's DDL without bumping
    _SCHEMA_VERSION, so production (already on .2) took the schema
    fast path and never created it. The owner returns before the
    admins SELECT and entered fine, while every non-owner auth
    (regular user or admin) died on UndefinedColumn -> HTTP 500 ->
    the Mini App sat retrying /api/me. Ensuring just this column in
    its own small transaction makes auth self-healing even while
    the full DDL is still running after a deploy.
    """
    global _admin_permission_schema_ready
    if _admin_permission_schema_ready:
        return
    with _admin_permission_schema_lock:
        if _admin_permission_schema_ready:
            return
        try:
            with PooledConn() as conn:
                with conn.cursor() as c:
                    c.execute(
                        "ALTER TABLE admins ADD COLUMN IF NOT EXISTS "
                        "can_manage_online_exams BOOLEAN"
                    )
                    c.execute(
                        "UPDATE admins SET can_manage_online_exams = "
                        "COALESCE(can_manage_collective_quizzes, FALSE) "
                        "WHERE can_manage_online_exams IS NULL"
                    )
                    c.execute(
                        "ALTER TABLE admins ALTER COLUMN "
                        "can_manage_online_exams SET DEFAULT FALSE"
                    )
                conn.commit()
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to ensure admin permission column")
            raise HTTPException(
                status_code=503,
                detail="تعذر التحقق من الحساب مؤقتًا. حاول مرة أخرى بعد قليل.",
            ) from exc
        _admin_permission_schema_ready = True


def init_db(blocking: bool = True):
    global _db_initialized
    if _db_initialized:
        return
    if not _db_init_lock.acquire(blocking=blocking):
        # Another thread is initializing (e.g. startup background task).
        # Hot paths (auth, /start) must not queue behind DDL: the schema
        # already exists in production, so proceed immediately.
        return
    try:
        if _db_initialized:
            return
        if _schema_is_current():
            # Version is written in the same transaction as the DDL,
            # so a current version guarantees the tables exist.
            globals()["_online_exams_schema_ready"] = True
            globals()["_admin_permission_schema_ready"] = True
            _db_initialized = True
            return
        # Exams tables first, in their own transaction, so a slow or
        # failed full-DDL run can never leave the feature 500ing.
        _ensure_online_exams_schema(retryable_http=False)
        with PooledConn() as conn:
            with conn.cursor() as c:
                c.execute("CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT)")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS admins (
                        user_id BIGINT PRIMARY KEY,
                        name TEXT,
                        tag TEXT DEFAULT 'مشرف',
                        can_create_bank BOOLEAN DEFAULT TRUE,
                        can_edit_others_banks BOOLEAN DEFAULT FALSE,
                        can_delete BOOLEAN DEFAULT FALSE,
                        can_publish BOOLEAN DEFAULT TRUE,
                        can_manage_admins BOOLEAN DEFAULT FALSE,
                        can_view_diagnostics BOOLEAN DEFAULT FALSE,
                        can_manage_destinations BOOLEAN DEFAULT FALSE,
                        can_manage_collective_quizzes BOOLEAN DEFAULT FALSE,
                        can_manage_online_exams BOOLEAN DEFAULT FALSE
                    )
                """)
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS tag TEXT DEFAULT 'مشرف'")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_create_bank BOOLEAN DEFAULT TRUE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_edit_others_banks BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_delete BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_publish BOOLEAN DEFAULT TRUE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_manage_admins BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_view_diagnostics BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_manage_destinations BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_manage_collective_quizzes BOOLEAN DEFAULT FALSE")
                # Independent online-exams permission. Existing admins
                # inherit their collective-quizzes value once (NULL rows
                # only), so nobody silently gains or loses access; new
                # admins default to FALSE and the owner grants it.
                c.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS can_manage_online_exams BOOLEAN")
                c.execute("UPDATE admins SET can_manage_online_exams = COALESCE(can_manage_collective_quizzes, FALSE) WHERE can_manage_online_exams IS NULL")
                c.execute("ALTER TABLE admins ALTER COLUMN can_manage_online_exams SET DEFAULT FALSE")

                c.execute("""
                    CREATE TABLE IF NOT EXISTS banks (
                        id SERIAL PRIMARY KEY,
                        name TEXT UNIQUE,
                        owner_id BIGINT DEFAULT NULL,
                        owner_name TEXT DEFAULT 'المالك'
                    )
                """)
                c.execute("ALTER TABLE banks ADD COLUMN IF NOT EXISTS owner_id BIGINT DEFAULT NULL")
                c.execute("ALTER TABLE banks ADD COLUMN IF NOT EXISTS owner_name TEXT DEFAULT 'المالك'")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS csv_import_requests (
                        actor_id BIGINT NOT NULL,
                        request_id TEXT NOT NULL,
                        result JSONB,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (actor_id, request_id)
                    )
                """)

                c.execute("""
                    CREATE TABLE IF NOT EXISTS questions (
                        id SERIAL PRIMARY KEY,
                        bank_id INTEGER REFERENCES banks(id) ON DELETE CASCADE,
                        question TEXT,
                        opt1 TEXT, opt2 TEXT, opt3 TEXT, opt4 TEXT,
                        options_json JSONB DEFAULT NULL,
                        correct_idx INTEGER DEFAULT 0,
                        explanation TEXT DEFAULT '',
                        q_type TEXT DEFAULT 'mcq',
                        category TEXT DEFAULT '',
                        written_answer TEXT DEFAULT ''
                    )
                """)
                c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS options_json JSONB DEFAULT NULL")
                c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS q_type TEXT DEFAULT 'mcq'")
                c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS category TEXT DEFAULT ''")
                c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS written_answer TEXT DEFAULT ''")
                c.execute("CREATE SEQUENCE IF NOT EXISTS question_order_seq")
                c.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS position BIGINT")
                c.execute("UPDATE questions SET position = id WHERE position IS NULL")
                c.execute(
                    """SELECT setval(
                           'question_order_seq',
                           COALESCE(MAX(position), 1),
                           MAX(position) IS NOT NULL
                       ) FROM questions"""
                )
                c.execute(
                    "ALTER TABLE questions ALTER COLUMN position SET DEFAULT nextval('question_order_seq')"
                )
                c.execute("ALTER TABLE questions ALTER COLUMN position SET NOT NULL")
                c.execute(
                    """CREATE INDEX IF NOT EXISTS questions_bank_position_idx
                       ON questions (bank_id, position, id)"""
                )

                c.execute("""
                    CREATE TABLE IF NOT EXISTS communities (
                        id SERIAL PRIMARY KEY,
                        title TEXT,
                        chat_id TEXT,
                        topic_id INTEGER DEFAULT NULL
                    )
                """)
                c.execute("""
                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id SERIAL PRIMARY KEY,
                        actor_id BIGINT,
                        actor_name TEXT,
                        actor_role TEXT,
                        actor_tag TEXT,
                        action_type TEXT,
                        description TEXT,
                        payload JSONB DEFAULT NULL,
                        undone BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                    )
                """)
                c.execute("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS payload JSONB DEFAULT NULL")
                c.execute("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS undone BOOLEAN DEFAULT FALSE")

                c.execute("""
                    CREATE TABLE IF NOT EXISTS publish_jobs (
                        id SERIAL PRIMARY KEY,
                        actor_id BIGINT,
                        actor_name TEXT,
                        actor_tag TEXT,
                        bank_id INTEGER,
                        target_type TEXT,
                        comm_id INTEGER,
                        target_label TEXT,
                        quiz_title TEXT DEFAULT '',
                        total_count INTEGER DEFAULT 0,
                        sent_count INTEGER DEFAULT 0,
                        failed_count INTEGER DEFAULT 0,
                        failed_question_ids JSONB DEFAULT '[]'::jsonb,
                        uncertain_count INTEGER NOT NULL DEFAULT 0,
                        uncertain_question_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                        delay_sec REAL DEFAULT 0.0,
                        shuffle_options BOOLEAN DEFAULT FALSE,
                        shuffle_questions BOOLEAN DEFAULT FALSE,
                        is_anonymous BOOLEAN DEFAULT TRUE,
                        track_responses BOOLEAN NOT NULL DEFAULT FALSE,
                        open_period INTEGER DEFAULT NULL,
                        status TEXT DEFAULT 'queued',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                        completed_at TIMESTAMP WITH TIME ZONE DEFAULT NULL
                    )
                """)
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS shuffle_questions BOOLEAN DEFAULT FALSE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS uncertain_count INTEGER NOT NULL DEFAULT 0")
                c.execute(
                    """ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS
                       uncertain_question_ids JSONB NOT NULL DEFAULT '[]'::jsonb"""
                )
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS is_anonymous BOOLEAN DEFAULT TRUE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS track_responses BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS show_question_category BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS show_section_counts BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS send_titles BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute(
                    """ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS
                       written_delivery_method TEXT NOT NULL DEFAULT 'classic'"""
                )
                c.execute("""
                    CREATE TABLE IF NOT EXISTS publish_job_polls (
                        poll_id TEXT PRIMARY KEY,
                        job_id INTEGER NOT NULL REFERENCES publish_jobs(id) ON DELETE CASCADE,
                        question_id INTEGER NOT NULL,
                        question TEXT NOT NULL,
                        options JSONB NOT NULL,
                        q_type TEXT NOT NULL DEFAULT 'mcq',
                        correct_option INTEGER,
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
                    )
                """)
                c.execute("ALTER TABLE publish_job_polls ADD COLUMN IF NOT EXISTS correct_option INTEGER")
                c.execute("ALTER TABLE publish_job_polls ADD COLUMN IF NOT EXISTS telegram_chat_id TEXT")
                c.execute("ALTER TABLE publish_job_polls ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT")
                c.execute("ALTER TABLE publish_job_polls ADD COLUMN IF NOT EXISTS telegram_thread_id BIGINT")
                c.execute("ALTER TABLE publish_job_polls ADD COLUMN IF NOT EXISTS reference_answer TEXT")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS publish_job_responses (
                        poll_id TEXT NOT NULL REFERENCES publish_job_polls(poll_id) ON DELETE CASCADE,
                        user_id BIGINT NOT NULL,
                        participant_name TEXT NOT NULL,
                        username TEXT NOT NULL DEFAULT '',
                        selected_option INTEGER NOT NULL,
                        answered_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (poll_id, user_id)
                    )
                """)
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_job_polls_job ON publish_job_polls(job_id, question_id)")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS publish_job_written_answers (
                        job_id INTEGER NOT NULL REFERENCES publish_jobs(id) ON DELETE CASCADE,
                        question_id INTEGER NOT NULL,
                        answer TEXT NOT NULL DEFAULT '',
                        chat_id BIGINT NOT NULL,
                        message_id BIGINT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (job_id, question_id)
                    )
                """)

                c.execute("""
                    CREATE TABLE IF NOT EXISTS message_templates (
                        id SERIAL PRIMARY KEY,
                        name TEXT NOT NULL,
                        category TEXT DEFAULT 'عام',
                        body_html TEXT NOT NULL DEFAULT '',
                        buttons_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        disable_preview BOOLEAN DEFAULT TRUE,
                        created_by BIGINT,
                        owner_name TEXT DEFAULT 'المالك',
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                    )
                """)
                c.execute("""
                    CREATE TABLE IF NOT EXISTS system_diagnostic_runs (
                        id BIGSERIAL PRIMARY KEY,
                        actor_id BIGINT,
                        status TEXT NOT NULL,
                        results JSONB NOT NULL DEFAULT '[]'::jsonb,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                    )
                """)
                c.execute("""
                    CREATE TABLE IF NOT EXISTS pdf_export_jobs (
                        id BIGSERIAL PRIMARY KEY,
                        actor_id BIGINT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'queued',
                        stage TEXT NOT NULL DEFAULT 'queued',
                        progress INTEGER NOT NULL DEFAULT 0,
                        message TEXT NOT NULL DEFAULT '',
                        exported_count INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                        completed_at TIMESTAMP WITH TIME ZONE DEFAULT NULL
                    )
                """)
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quizzes (
                        id SERIAL PRIMARY KEY,
                        token TEXT NOT NULL UNIQUE,
                        share_url TEXT NOT NULL,
                        title TEXT NOT NULL,
                        bank_id INTEGER NOT NULL,
                        bank_name TEXT NOT NULL,
                        delay_sec REAL NOT NULL DEFAULT 0,
                        question_timer INTEGER NOT NULL DEFAULT 60,
                        written_delivery_method TEXT NOT NULL DEFAULT 'classic',
                        shuffle_questions BOOLEAN NOT NULL DEFAULT FALSE,
                        shuffle_options BOOLEAN NOT NULL DEFAULT FALSE,
                        track_responses BOOLEAN NOT NULL DEFAULT TRUE,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_by BIGINT NOT NULL,
                        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
                    )
                """)
                c.execute("ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS track_responses BOOLEAN NOT NULL DEFAULT TRUE")
                c.execute(
                    """ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS
                       written_delivery_method TEXT NOT NULL DEFAULT 'classic'"""
                )
                c.execute(
                    """ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS
                       participant_selects_topics BOOLEAN NOT NULL DEFAULT FALSE"""
                )
                c.execute(
                    """ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS
                       participant_configures_timing BOOLEAN NOT NULL DEFAULT FALSE"""
                )
                c.execute("ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS show_in_start BOOLEAN NOT NULL DEFAULT TRUE")
                c.execute("ALTER TABLE collective_quizzes ADD COLUMN IF NOT EXISTS show_question_category BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_settings (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        show_start_catalog BOOLEAN NOT NULL DEFAULT TRUE
                    )
                """)
                c.execute(
                    """INSERT INTO collective_quiz_settings (id, show_start_catalog)
                       VALUES (1, TRUE) ON CONFLICT (id) DO NOTHING"""
                )
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_questions (
                        quiz_id INTEGER NOT NULL REFERENCES collective_quizzes(id) ON DELETE CASCADE,
                        position INTEGER NOT NULL,
                        source_question_id INTEGER NOT NULL,
                        question TEXT NOT NULL,
                        options JSONB NOT NULL,
                        correct_idx INTEGER NOT NULL,
                        explanation TEXT NOT NULL DEFAULT '',
                        q_type TEXT NOT NULL DEFAULT 'mcq',
                        written_answer TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (quiz_id, position)
                    )
                """)
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS q_type TEXT NOT NULL DEFAULT 'mcq'")
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS written_answer TEXT NOT NULL DEFAULT ''")
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS section_id BIGINT NOT NULL DEFAULT 0")
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS section_title TEXT NOT NULL DEFAULT 'بدون عنوان'")
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT ''")
                c.execute("ALTER TABLE collective_quiz_questions ADD COLUMN IF NOT EXISTS participant_visible BOOLEAN NOT NULL DEFAULT TRUE")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_setup_sessions (
                        quiz_id INTEGER NOT NULL REFERENCES collective_quizzes(id) ON DELETE CASCADE,
                        telegram_user_id BIGINT NOT NULL,
                        message_id BIGINT NOT NULL,
                        section_id BIGINT NOT NULL,
                        selected_categories JSONB NOT NULL DEFAULT '[]'::jsonb,
                        question_timer INTEGER NOT NULL DEFAULT 60,
                        delay_sec REAL NOT NULL DEFAULT 0,
                        updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (quiz_id, telegram_user_id)
                    )
                """)
                c.execute("ALTER TABLE collective_quiz_setup_sessions ADD COLUMN IF NOT EXISTS question_timer INTEGER NOT NULL DEFAULT 60")
                c.execute("ALTER TABLE collective_quiz_setup_sessions ADD COLUMN IF NOT EXISTS delay_sec REAL NOT NULL DEFAULT 0")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_attempts (
                        id BIGSERIAL PRIMARY KEY,
                        quiz_id INTEGER NOT NULL REFERENCES collective_quizzes(id) ON DELETE CASCADE,
                        telegram_user_id BIGINT NOT NULL,
                        participant_name TEXT NOT NULL,
                        username TEXT NOT NULL DEFAULT '',
                        quiz_title TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'started',
                        question_count INTEGER NOT NULL,
                        question_timer INTEGER NOT NULL,
                        delay_sec REAL NOT NULL,
                        current_position INTEGER NOT NULL DEFAULT 0,
                        current_poll_id TEXT,
                        current_message_id BIGINT,
                        correct_count INTEGER NOT NULL DEFAULT 0,
                        wrong_count INTEGER NOT NULL DEFAULT 0,
                        skipped_count INTEGER NOT NULL DEFAULT 0,
                        started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        completed_at TIMESTAMP WITH TIME ZONE
                    )
                """)
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS quiz_title TEXT NOT NULL DEFAULT ''")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS question_timer INTEGER NOT NULL DEFAULT 60")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS delay_sec REAL NOT NULL DEFAULT 0")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS section_id BIGINT NOT NULL DEFAULT 0")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS section_title TEXT NOT NULL DEFAULT ''")
                c.execute(
                    """ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS
                       current_question_expires_at TIMESTAMP WITH TIME ZONE"""
                )
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET current_question_expires_at =
                           NOW() + ((question_timer + 3) * INTERVAL '1 second')
                       WHERE status = 'started' AND question_timer > 0
                         AND current_poll_id IS NOT NULL
                         AND current_question_expires_at IS NULL"""
                )
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_attempt_questions (
                        attempt_id BIGINT NOT NULL REFERENCES collective_quiz_attempts(id) ON DELETE CASCADE,
                        position INTEGER NOT NULL,
                        question TEXT NOT NULL,
                        options JSONB NOT NULL,
                        correct_idx INTEGER NOT NULL,
                        explanation TEXT NOT NULL DEFAULT '',
                        q_type TEXT NOT NULL DEFAULT 'mcq',
                        written_answer TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (attempt_id, position)
                    )
                """)
                c.execute("ALTER TABLE collective_quiz_attempt_questions ADD COLUMN IF NOT EXISTS q_type TEXT NOT NULL DEFAULT 'mcq'")
                c.execute("ALTER TABLE collective_quiz_attempt_questions ADD COLUMN IF NOT EXISTS written_answer TEXT NOT NULL DEFAULT ''")
                c.execute("ALTER TABLE collective_quiz_attempt_questions ADD COLUMN IF NOT EXISTS written_delivery_method TEXT NOT NULL DEFAULT 'classic'")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS collective_quiz_answers (
                        attempt_id BIGINT NOT NULL REFERENCES collective_quiz_attempts(id) ON DELETE CASCADE,
                        question_position INTEGER NOT NULL,
                        selected_option INTEGER,
                        is_correct BOOLEAN NOT NULL DEFAULT FALSE,
                        answered_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                        PRIMARY KEY (attempt_id, question_position)
                    )
                """)
                # --- Idempotent migrations for job recovery / claims / ownership ---
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS job_payload JSONB")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS sent_question_ids JSONB NOT NULL DEFAULT '[]'::jsonb")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS source_job_id BIGINT")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS retry_job_id BIGINT")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS worker_id TEXT")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP WITH TIME ZONE")
                c.execute("ALTER TABLE publish_jobs ADD COLUMN IF NOT EXISTS recovery_attempts INTEGER NOT NULL DEFAULT 0")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS job_payload JSONB")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS solved_sent BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS unsolved_sent BOOLEAN NOT NULL DEFAULT FALSE")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS worker_id TEXT")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP WITH TIME ZONE")
                c.execute("ALTER TABLE pdf_export_jobs ADD COLUMN IF NOT EXISTS recovery_attempts INTEGER NOT NULL DEFAULT 0")
                c.execute("ALTER TABLE message_templates ADD COLUMN IF NOT EXISTS created_by BIGINT")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS delivery_claim_token TEXT")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS delivery_claim_position INTEGER")
                c.execute("ALTER TABLE collective_quiz_attempts ADD COLUMN IF NOT EXISTS delivery_claimed_at TIMESTAMP WITH TIME ZONE")
                # Untracked collective answers are stored with NULL detail.
                c.execute("ALTER TABLE collective_quiz_answers ALTER COLUMN is_correct DROP NOT NULL")
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_jobs_status_heartbeat ON publish_jobs(status, heartbeat_at)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_pdf_export_jobs_status_heartbeat ON pdf_export_jobs(status, heartbeat_at)")
                # Legacy unowned banks belong to the configured/stored owner.
                c.execute("SELECT value FROM config WHERE key = 'owner_id'")
                _owner_row = c.fetchone()
                _backfill_owner = _parse_owner_id_value(_owner_row[0]) if _owner_row else None
                if _backfill_owner is None:
                    _backfill_owner = _configured_owner_id()
                if _backfill_owner is not None:
                    c.execute(
                        "UPDATE banks SET owner_id = %s WHERE owner_id IS NULL",
                        (_backfill_owner,),
                    )
                c.execute("CREATE INDEX IF NOT EXISTS idx_questions_bank_id ON questions(bank_id)")
                # Composite indexes for the hot list/count/order paths.
                c.execute("CREATE INDEX IF NOT EXISTS idx_questions_bank_type ON questions(bank_id, q_type)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_quiz_questions_quiz_pos ON collective_quiz_questions(quiz_id, position)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_quiz_answers_attempt ON collective_quiz_answers(attempt_id, position)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_job_responses_job ON publish_job_responses(job_id, question_id)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_job_polls_poll ON publish_job_polls(poll_id)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_templates_created_by ON message_templates(created_by, id DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_attempts_user_status ON collective_quiz_attempts(telegram_user_id, status, started_at DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_actor_id_id ON audit_logs(actor_id, id DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_jobs_actor ON publish_jobs(actor_id, id DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_publish_jobs_created_at ON publish_jobs(created_at)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_templates_id ON message_templates(id DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_system_diagnostics_created_at ON system_diagnostic_runs(created_at DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_pdf_export_jobs_actor ON pdf_export_jobs(actor_id, id DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_quiz_attempts_quiz ON collective_quiz_attempts(quiz_id, status)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_quiz_attempts_user ON collective_quiz_attempts(quiz_id, telegram_user_id, started_at DESC)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_collective_quiz_attempts_poll ON collective_quiz_attempts(current_poll_id) WHERE current_poll_id IS NOT NULL")
                c.execute(
                    """CREATE INDEX IF NOT EXISTS idx_collective_quiz_attempts_expiry
                       ON collective_quiz_attempts(current_question_expires_at)
                       WHERE current_question_expires_at IS NOT NULL"""
                )
                _ensure_online_exam_tables(c)
                c.execute(
                    """INSERT INTO config (key, value) VALUES ('schema_version', %s)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                    (_SCHEMA_VERSION,),
                )
            conn.commit()
        _db_initialized = True
    finally:
        _db_init_lock.release()


def cleanup_old_logs(force: bool = False):
    global _cleanup_last_run
    now = time.monotonic()
    if not force and now - _cleanup_last_run < CLEANUP_INTERVAL_SECONDS:
        return
    with _cleanup_lock:
        now = time.monotonic()
        if not force and now - _cleanup_last_run < CLEANUP_INTERVAL_SECONDS:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        with PooledConn() as conn:
            with conn.cursor() as c:
                c.execute("DELETE FROM audit_logs WHERE created_at < %s", (cutoff,))
                c.execute("DELETE FROM publish_jobs WHERE created_at < %s AND status = ANY(%s)", (cutoff, list(_TERMINAL_PUBLISH_STATUSES)))
            conn.commit()
        _cleanup_last_run = time.monotonic()


def normalize_options_list(
    options: Optional[List[str]] = None,
    opt1: str = "",
    opt2: str = "",
    opt3: str = "",
    opt4: str = "",
) -> List[str]:
    if options and isinstance(options, list):
        cleaned = [str(x).strip() for x in options if x is not None and str(x).strip() not in ("", "-")]
    else:
        raw = [opt1, opt2, opt3, opt4]
        cleaned = [str(x).strip() for x in raw if x is not None and str(x).strip() != "" and str(x).strip() != "-"]
    return cleaned[:10]


def unpack_row_options(row_tuple) -> List[str]:
    o1, o2, o3, o4, opts_json = row_tuple
    if opts_json:
        try:
            parsed = opts_json if isinstance(opts_json, list) else json.loads(opts_json)
        except (ValueError, TypeError):
            parsed = []
        if not isinstance(parsed, list):
            parsed = []
        cleaned = [str(x).strip() for x in parsed if x is not None and str(x).strip() and str(x).strip() != "-"]
        if len(cleaned) >= 2:
            # No silent truncation: >10 options must surface to the
            # callers' explicit validation (Telegram poll limit).
            return cleaned
    fallback = [str(x).strip() for x in (o1, o2, o3, o4) if x is not None and str(x).strip() not in ("", "-")]
    if len(fallback) >= 2:
        return fallback
    return []


def legacy_four_cols(opts: List[str]):
    padded = list(opts[:4])
    while len(padded) < 4:
        padded.append("-")
    return padded[0], padded[1], padded[2], padded[3]


def _parse_owner_id_value(value) -> Optional[int]:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        if value not in (None, ""):
            logger.error("Stored owner_id %r is not a valid Telegram user id; ignoring it.", value)
        return None
    return parsed if parsed > 0 else None


def get_owner_id() -> Optional[int]:
    # A valid stored owner_id takes precedence over the OWNER_ID env var
    # (sticky owner); an invalid stored value falls back to the env var
    # instead of crashing.
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT value FROM config WHERE key = 'owner_id'")
            row = c.fetchone()
    if row:
        stored = _parse_owner_id_value(row[0])
        if stored is not None:
            return stored
    return _configured_owner_id()


def _configured_owner_id() -> Optional[int]:
    if not OWNER_ID:
        return None
    parsed = _parse_owner_id_value(OWNER_ID)
    if parsed is None:
        logger.error("OWNER_ID environment variable is not a valid Telegram user id.")
    return parsed


def format_display_name(user_info: dict) -> str:
    def _s(v):
        return v.strip() if isinstance(v, str) else ""
    first = _s(user_info.get("first_name"))
    last = _s(user_info.get("last_name"))
    username = _s(user_info.get("username"))
    full_name = f"{first} {last}".strip()
    if full_name:
        return full_name
    if username:
        return f"@{username}"
    return "مستخدم"


def get_actor_profile(
    user_id: int,
    fallback_name: str = "مستخدم",
    owner_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    owner = get_owner_id() if owner_id is None else owner_id
    if owner is None:
        return None
    if user_id == owner:
        return {
            "user_id": user_id,
            "name": fallback_name,
            "role": "owner",
            "role_label": "المالك",
            "tag": "المالك",
            "can_create_bank": True,
            "can_edit_others_banks": True,
            "can_delete": True,
            "can_publish": True,
            "can_manage_admins": True,
            "can_view_diagnostics": True,
            "can_manage_destinations": True,
            "can_manage_collective_quizzes": True,
            "can_manage_online_exams": True,
        }
    _ensure_admin_permission_schema()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT user_id, name, tag, can_create_bank, can_edit_others_banks, can_delete, can_publish, can_manage_admins, can_view_diagnostics, can_manage_destinations, can_manage_collective_quizzes, can_manage_online_exams
                   FROM admins WHERE user_id = %s""",
                (user_id,),
            )
            row = c.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "name": row[1] or fallback_name,
        "role": "admin",
        "role_label": "مشرف",
        "tag": row[2] or "مشرف",
        "can_create_bank": bool(row[3]),
        "can_edit_others_banks": bool(row[4]),
        "can_delete": bool(row[5]),
        "can_publish": bool(row[6]),
        "can_manage_admins": bool(row[7]),
        "can_view_diagnostics": bool(row[8]),
        "can_manage_destinations": bool(row[9]),
        "can_manage_collective_quizzes": bool(row[10]),
        "can_manage_online_exams": bool(row[11]) if len(row) > 11 else False,
    }


def write_audit_log(
    actor: Dict[str, Any],
    action_type: str,
    description: str,
    payload: Optional[Dict[str, Any]] = None,
):
    cleanup_old_logs()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO audit_logs (actor_id, actor_name, actor_role, actor_tag, action_type, description, payload, undone)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, FALSE)""",
                (
                    actor.get("user_id"),
                    actor.get("name", "مستخدم"),
                    actor.get("role", "admin"),
                    actor.get("tag", "مشرف"),
                    action_type,
                    _tr_en(description),
                    json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                ),
            )
        conn.commit()


def _validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    now: Optional[int] = None,
) -> Dict[str, str]:
    if not init_data or not init_data.strip():
        raise ValueError("غير مصرح: يجب فتح التطبيق من داخل تيليجرام.")
    if len(init_data) > 8192:
        raise ValueError("بيانات هوية تيليجرام غير صالحة.")

    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise ValueError("بيانات هوية تيليجرام غير صالحة.") from exc

    parsed: Dict[str, str] = {}
    for key, value in pairs:
        if key in parsed:
            raise ValueError("بيانات هوية تيليجرام غير صالحة.")
        parsed[key] = value
    hash_val = parsed.pop("hash", None)
    if not hash_val or not re.fullmatch(r"[0-9a-f]{64}", hash_val):
        raise ValueError("توقيع تيليجرام مفقود أو غير صالح.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, hash_val):
        raise ValueError("فشل التحقق الأمني من هوية تيليجرام.")

    try:
        auth_date = int(parsed["auth_date"])
    except (KeyError, ValueError) as exc:
        raise ValueError("بيانات هوية تيليجرام منتهية أو غير صالحة.") from exc
    current_time = int(time.time()) if now is None else now
    if (
        auth_date > current_time + TELEGRAM_INIT_DATA_FUTURE_TOLERANCE_SECONDS
        or current_time - auth_date > TELEGRAM_INIT_DATA_MAX_AGE_SECONDS
    ):
        raise ValueError("انتهت صلاحية بيانات هوية تيليجرام. أعد فتح التطبيق.")
    return parsed


def _verify_telegram_user(init_data: str, allow_student: bool = False) -> Dict[str, Any]:
    if not BOT_TOKEN:
        raise HTTPException(status_code=500, detail="متغير BOT_TOKEN غير مضاف في إعدادات البيئة.")
    # Never queue auth behind startup DDL; bounded wait only.
    _wait_for_db_init()
    try:
        parsed = _validate_telegram_init_data(init_data, BOT_TOKEN)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    try:
        user_info = json.loads(parsed.get("user", "{}"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=403, detail="تعذر قراءة بيانات مستخدم تيليجرام.") from exc
    if not isinstance(user_info, dict):
        raise HTTPException(status_code=403, detail="تعذر قراءة بيانات مستخدم تيليجرام.")
    user_id = user_info.get("id")
    display_name = format_display_name(user_info)
    if not user_id:
        raise HTTPException(status_code=403, detail="تعذر قراءة معرف المستخدم.")

    try:
        user_id = int(user_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=403, detail="تعذر قراءة معرف المستخدم.") from exc
    if user_id <= 0:
        raise HTTPException(status_code=403, detail="تعذر قراءة معرف المستخدم.")
    with _actor_cache_lock:
        _cached = _actor_cache.get(user_id)
        _cached_student = _student_actor_cache.get(user_id) if allow_student else None
    if _cached and time.monotonic() - _cached[0] < _ACTOR_CACHE_TTL_SECONDS:
        return dict(_cached[1])
    if _cached_student and time.monotonic() - _cached_student[0] < _ACTOR_CACHE_TTL_SECONDS:
        return dict(_cached_student[1])
    _ensure_admin_permission_schema()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT value FROM config WHERE key = 'owner_id'")
            owner_row = c.fetchone()
            owner_id = _parse_owner_id_value(owner_row[0]) if owner_row else None
            if owner_id is None:
                owner_id = _configured_owner_id()

            if owner_id is None:
                raise HTTPException(
                    status_code=503,
                    detail="مالك البوت غير مهيأ. أضف OWNER_ID في إعدادات التشغيل قبل فتح اللوحة.",
                )

            if not owner_row or _parse_owner_id_value(owner_row[0]) is None:
                if owner_row:
                    # Repair a corrupt stored owner from the env var.
                    c.execute(
                        "UPDATE config SET value = %s WHERE key = 'owner_id' AND value = %s",
                        (str(owner_id), owner_row[0]),
                    )
                c.execute(
                    """INSERT INTO config (key, value)
                       VALUES ('owner_id', %s)
                       ON CONFLICT (key) DO NOTHING""",
                    (str(owner_id),),
                )
                c.execute("SELECT value FROM config WHERE key = 'owner_id'")
                owner_row = c.fetchone()
                owner_id = _parse_owner_id_value(owner_row[0]) if owner_row else None

                if owner_id != _configured_owner_id():
                    raise HTTPException(status_code=503, detail="تعذر تهيئة مالك البوت من OWNER_ID.")
                c.execute(
                    """INSERT INTO admins
                       (user_id, name, tag, can_create_bank, can_edit_others_banks,
                        can_delete, can_publish, can_manage_admins, can_view_diagnostics,
                        can_manage_destinations, can_manage_collective_quizzes,
                        can_manage_online_exams)
                       VALUES (%s, 'المالك', 'المالك', TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE)
                       ON CONFLICT (user_id) DO UPDATE SET
                         tag = 'المالك', can_create_bank = TRUE,
                         can_edit_others_banks = TRUE, can_delete = TRUE,
                         can_publish = TRUE, can_manage_admins = TRUE,
                         can_view_diagnostics = TRUE, can_manage_destinations = TRUE,
                         can_manage_collective_quizzes = TRUE,
                         can_manage_online_exams = TRUE""",
                    (owner_id,),
                )
                conn.commit()

            if owner_id == user_id:
                _owner_actor = {
                    "user_id": user_id,
                    "name": display_name,
                    "role": "owner",
                    "role_label": "المالك",
                    "tag": "المالك",
                    "can_create_bank": True,
                    "can_edit_others_banks": True,
                    "can_delete": True,
                    "can_publish": True,
                    "can_manage_admins": True,
                    "can_view_diagnostics": True,
                    "can_manage_destinations": True,
                    "can_manage_collective_quizzes": True,
                    "can_manage_online_exams": True,
                }
                with _actor_cache_lock:
                    _actor_cache[user_id] = (time.monotonic(), dict(_owner_actor))
                return _owner_actor

            c.execute(
                """SELECT user_id, name, tag, can_create_bank, can_edit_others_banks,
                          can_delete, can_publish, can_manage_admins, can_view_diagnostics,
                          can_manage_destinations, can_manage_collective_quizzes, can_manage_online_exams
                   FROM admins WHERE user_id = %s""",
                (user_id,),
            )
            profile_row = c.fetchone()

    if not profile_row:
        if allow_student:
            # Students use a separate short cache that verify_actor
            # never reads, so a cached student cannot satisfy admin
            # auth; promotion is picked up within the TTL.
            _student_actor = {
                "user_id": user_id,
                "name": display_name,
                "role": "student",
                "role_label": "زائر",
                "tag": "زائر",
                "can_create_bank": False,
                "can_edit_others_banks": False,
                "can_delete": False,
                "can_publish": False,
                "can_manage_admins": False,
                "can_view_diagnostics": False,
                "can_manage_destinations": False,
                "can_manage_collective_quizzes": False,
                "can_manage_online_exams": False,
            }
            with _actor_cache_lock:
                _student_actor_cache[user_id] = (time.monotonic(), dict(_student_actor))
            return _student_actor
        raise HTTPException(status_code=403, detail="عذراً، أنت لست مشرفاً في البوت.")

    _admin_actor = {
        "user_id": profile_row[0],
        "name": profile_row[1] or display_name,
        "role": "admin",
        "role_label": "مشرف",
        "tag": profile_row[2] or "مشرف",
        "can_create_bank": bool(profile_row[3]),
        "can_edit_others_banks": bool(profile_row[4]),
        "can_delete": bool(profile_row[5]),
        "can_publish": bool(profile_row[6]),
        "can_manage_admins": bool(profile_row[7]),
        "can_view_diagnostics": bool(profile_row[8]),
        "can_manage_destinations": bool(profile_row[9]),
        "can_manage_collective_quizzes": bool(profile_row[10]),
        "can_manage_online_exams": bool(profile_row[11]) if len(profile_row) > 11 else False,
    }
    with _actor_cache_lock:
        _actor_cache[user_id] = (time.monotonic(), dict(_admin_actor))
    return _admin_actor


def verify_actor(init_data: str) -> Dict[str, Any]:
    """Admin-only auth for every management API (unchanged contract)."""
    return _verify_telegram_user(init_data, allow_student=False)


def verify_user(init_data: str) -> Dict[str, Any]:
    """Any signed Telegram user: owner/admin as-is, else a student
    profile with every can_* permission False."""
    return _verify_telegram_user(init_data, allow_student=True)


def require_perm(actor: Dict[str, Any], perm_key: str, error_msg: str):
    if actor.get("role") == "owner":
        return
    if not actor.get(perm_key, False):
        raise HTTPException(status_code=403, detail=error_msg)


def _can_control_publish_job(
    actor: Optional[Dict[str, Any]],
    job: Dict[str, Any],
    action: str,
) -> bool:
    if not actor:
        return False
    is_owner = actor.get("role") == "owner"
    can_manage_all_jobs = is_owner or actor.get("can_manage_admins", False)
    owns_job = int(job["actor_id"]) == int(actor["user_id"])
    if action == "refresh":
        return can_manage_all_jobs or owns_job
    if action not in ("pause", "resume", "cancel"):
        return False
    return (is_owner or actor.get("can_publish", False)) and (can_manage_all_jobs or owns_job)


def get_bank_record(bank_id: int, cursor=None) -> Optional[Dict[str, Any]]:
    if cursor is not None:
        # Reuse the caller's connection/transaction (avoids holding one pooled
        # connection while grabbing a second) and lock the bank row.
        cursor.execute(
            "SELECT id, name, owner_id, owner_name FROM banks WHERE id = %s FOR UPDATE",
            (bank_id,),
        )
        row = cursor.fetchone()
    else:
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT id, name, owner_id, owner_name FROM banks WHERE id = %s", (bank_id,))
                row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "name": row[1], "owner_id": row[2], "owner_name": row[3] or "المالك"}


def require_bank_edit_access(actor: Dict[str, Any], bank: Dict[str, Any]):
    if actor.get("role") == "owner":
        return
    bank_owner_id = bank.get("owner_id")
    if bank_owner_id is None:
        # Legacy unowned banks are owner-only (init_db backfills owner_id).
        raise HTTPException(
            status_code=403,
            detail="هذا البنك غير مرتبط بمالك؛ التعديل عليه متاح لمالك البوت فقط.",
        )
    if int(bank_owner_id) == int(actor.get("user_id")):
        return
    if not actor.get("can_edit_others_banks", False):
        owner_label = bank.get("owner_name") or "مشرف آخر"
        raise HTTPException(
            status_code=403,
            detail=f"لا تملك صلاحية التعديل على بنك أنشأه ({owner_label}).",
        )


def _insert_questions_into_bank(
    actor: Dict[str, Any],
    rows_to_insert: list,
    bank_name: str = "",
    bank_id: Optional[int] = None,
    import_request_id: str = "",
    import_result: Optional[Dict[str, Any]] = None,
    audit_description: Optional[str] = None,
) -> Dict[str, Any]:
    actor_label = f"{actor['name']} ({actor['tag']})" if actor["role"] == "admin" else "المالك"
    with PooledConn() as conn:
        try:
            with conn.cursor() as c:
                if import_request_id:
                    c.execute(
                        """INSERT INTO csv_import_requests (actor_id, request_id)
                           VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING request_id""",
                        (actor["user_id"], import_request_id),
                    )
                    if not c.fetchone():
                        c.execute(
                            """SELECT result FROM csv_import_requests
                               WHERE actor_id = %s AND request_id = %s""",
                            (actor["user_id"], import_request_id),
                        )
                        existing_result = c.fetchone()
                        if not existing_result or not existing_result[0]:
                            raise HTTPException(status_code=409, detail="طلب استيراد CSV قيد التنفيذ، حاول بعد لحظات.")
                        conn.commit()
                        result = existing_result[0]
                        return json.loads(result) if isinstance(result, str) else result
                if bank_id is not None:
                    existing_bank = get_bank_record(bank_id, cursor=c)
                    if not existing_bank:
                        raise HTTPException(status_code=404, detail="البنك المستهدف غير موجود.")
                    require_bank_edit_access(actor, existing_bank)
                    target_bank_id = bank_id
                    target_bank_name = existing_bank["name"]
                else:
                    require_perm(actor, "can_create_bank", "لا تملك صلاحية إنشاء بنوك جديدة.")
                    clean_bank = (bank_name or "").strip()
                    if not clean_bank:
                        raise HTTPException(status_code=400, detail="يرجى إدخال اسم البنك.")
                    c.execute(
                        """INSERT INTO banks (name, owner_id, owner_name)
                           VALUES (%s, %s, %s) ON CONFLICT (name) DO NOTHING
                           RETURNING id, name""",
                        (clean_bank, actor["user_id"], actor_label),
                    )
                    b_row = c.fetchone()
                    if not b_row:
                        raise HTTPException(
                            status_code=409,
                            detail="اسم البنك موجود بالفعل. لدمج الأسئلة في البنك الموجود، استخدم زر «دمج» من قائمة البنوك.",
                        )
                    target_bank_id, target_bank_name = b_row[0], b_row[1]

                question_rows = []
                for item in rows_to_insert:
                    if isinstance(item, dict):
                        q_text = item.get("question", "")
                        opts_list = item.get("options") or []
                        c_idx = int(item.get("correct_idx") or 0)
                        expl = item.get("explanation") or ""
                        q_type = (item.get("q_type") or "mcq").strip().lower()
                        category = (item.get("category") or "").strip()
                        written_answer = (item.get("written_answer") or "").strip()
                    elif len(item) == 4:
                        q_text, opts_list, c_idx, expl = item
                        q_type, category, written_answer = "mcq", "", ""
                    else:
                        q_text, o1, o2, o3, o4, c_idx, expl = item
                        opts_list = normalize_options_list(opt1=o1, opt2=o2, opt3=o3, opt4=o4)
                        q_type, category, written_answer = "mcq", "", ""

                    if q_type == "mcq":
                        if not 2 <= len(opts_list) <= 10:
                            raise HTTPException(
                                status_code=400,
                                detail="يجب أن يحتوي سؤال الاختيار من متعدد على خيارين إلى 10 خيارات.",
                            )
                        if not isinstance(c_idx, int) or not 0 <= c_idx < len(opts_list):
                            raise HTTPException(
                                status_code=400,
                                detail="رقم الخيار الصحيح خارج نطاق الخيارات.",
                            )
                    o1, o2, o3, o4 = legacy_four_cols(opts_list)
                    question_rows.append((
                            target_bank_id,
                            q_text,
                            o1,
                            o2,
                            o3,
                            o4,
                            json.dumps(opts_list, ensure_ascii=False),
                            c_idx,
                            expl,
                            q_type,
                            category,
                            written_answer,
                        ))
                execute_values(
                    c,
                    """INSERT INTO questions
                       (bank_id, question, opt1, opt2, opt3, opt4, options_json, correct_idx,
                        explanation, q_type, category, written_answer)
                       VALUES %s""",
                    question_rows,
                    template="(%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)",
                    page_size=500,
                )
                result = {
                    "bank_id": target_bank_id,
                    "bank_name": target_bank_name,
                    "added": len(rows_to_insert),
                    **(import_result or {}),
                }
                if import_request_id:
                    c.execute(
                        """UPDATE csv_import_requests SET result = %s::jsonb
                           WHERE actor_id = %s AND request_id = %s""",
                        (json.dumps(result, ensure_ascii=False), actor["user_id"], import_request_id),
                    )
                if audit_description:
                    c.execute(
                        """INSERT INTO audit_logs
                           (actor_id, actor_name, actor_role, actor_tag, action_type, description, payload, undone)
                           VALUES (%s, %s, %s, %s, 'import_csv', %s, NULL, FALSE)""",
                        (
                            actor.get("user_id"),
                            actor.get("name", "مستخدم"),
                            actor.get("role", "admin"),
                            actor.get("tag", "مشرف"),
                            f"{audit_description} إلى بنك «{target_bank_name}».",
                        ),
                    )
            conn.commit()
            return result
        except HTTPException:
            conn.rollback()
            raise
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"تعذر حفظ الأسئلة: {str(e)}")


def _configured_base_url() -> str:
    app_url = os.environ.get("APP_BASE_URL", "").strip()
    if app_url:
        return app_url.rstrip("/")
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if render_url:
        return render_url.rstrip("/")
    azure_hostname = os.environ.get("WEBSITE_HOSTNAME", "").strip()
    if azure_hostname:
        return f"https://{azure_hostname.removeprefix('https://').rstrip('/')}"
    vercel_url = os.environ.get("VERCEL_URL", "").strip()
    if vercel_url:
        return f"https://{vercel_url.removeprefix('https://').rstrip('/')}"
    return ""


def get_base_url(request: Request) -> str:
    configured_url = _configured_base_url()
    if not configured_url:
        raise HTTPException(
            status_code=503,
            detail="عنوان التطبيق غير مهيأ. اضبط APP_BASE_URL قبل تشغيل ميزات تيليجرام.",
        )
    try:
        parsed_url = urllib.parse.urlsplit(configured_url)
        _ = parsed_url.port
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="قيمة APP_BASE_URL غير صالحة.") from exc
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise HTTPException(status_code=503, detail="قيمة APP_BASE_URL غير صالحة.")
    return configured_url


_home_cache: Dict[str, Any] = {}
_home_cache_lock = threading.Lock()


def _load_home_page():
    """Read index.html once per process (re-read only if mtime/size
    change), pre-compress it, and derive a strong ETag. Serving the
    Mini App used to re-read ~350KB from disk on every open."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "public", "index.html"),
        os.path.join(here, "..", "public", "index.html"),
        os.path.join(here, "index.html"),
    ]
    for path in candidates:
        try:
            stat = os.stat(path)
        except OSError:
            continue
        key = (path, stat.st_mtime_ns, stat.st_size)
        with _home_cache_lock:
            if _home_cache.get("key") == key:
                return _home_cache
            with open(path, "rb") as f:
                raw = f.read()
            # Inject the language files so the Mini App reads the same
            # api/locales/*.json dictionaries as the bot (no copy in HTML).
            marker = b"/*__QUIZBOT_LOCALES__*/null"
            if marker in raw:
                payload = json.dumps(_LOCALES, ensure_ascii=False).encode("utf-8")
                raw = raw.replace(marker, payload, 1)
            entry = {
                "key": key,
                "raw": raw,
                "gzip": _gzip.compress(raw, compresslevel=6),
                "etag": '"' + hashlib.sha256(raw).hexdigest()[:24] + '"',
            }
            _home_cache.clear()
            _home_cache.update(entry)
            return entry
    return None


@app.get("/", response_class=HTMLResponse)
def serve_home(request: Request = None):
    entry = _load_home_page()
    if entry is None:
        return "<h1>التطبيق جاهز. افتح لوحة الإدارة في تيليجرام لإعداد اتصال البوت.</h1>"
    headers = {
        "ETag": entry["etag"],
        # Revalidate every open (304 when unchanged = instant), never
        # serve a stale Mini App after a deploy.
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Vary": "Accept-Encoding",
    }
    if request is not None:
        if_none_match = request.headers.get("if-none-match", "")
        # RFC 9110 weak comparison: W/ prefix ignored, lists and "*"
        # (any current representation) all match for GET.
        candidates = [tag.strip() for tag in if_none_match.split(",")]
        def _weak(tag: str) -> str:
            return tag[2:].strip() if tag.startswith("W/") else tag
        if any(tag == "*" or _weak(tag) == _weak(entry["etag"])
               for tag in candidates if tag):
            return Response(status_code=304, headers=headers)
        # Parse Accept-Encoding tokens with q-values (case-insensitive);
        # "gzip;q=0" is an explicit refusal, "xgzip" is not gzip.
        accepted = {}
        for part in request.headers.get("accept-encoding", "").split(","):
            bits = [b.strip() for b in part.split(";")]
            if not bits or not bits[0]:
                continue
            q_value = 1.0
            for param in bits[1:]:
                if param.lower().startswith("q="):
                    try:
                        q_value = float(param[2:])
                    except ValueError:
                        q_value = 0.0
            accepted[bits[0].lower()] = q_value
        gzip_ok = accepted.get("gzip", accepted.get("*", 0.0)) > 0
        if gzip_ok:
            headers["Content-Encoding"] = "gzip"
            return Response(
                content=entry["gzip"], media_type="text/html; charset=utf-8",
                headers=headers,
            )
    return Response(
        content=entry["raw"], media_type="text/html; charset=utf-8",
        headers=headers,
    )


class QuestionUpdate(BaseModel):
    question: str
    q_type: Optional[str] = "mcq"
    category: Optional[str] = ""
    written_answer: Optional[str] = ""
    options: Optional[List[str]] = None
    opt1: Optional[str] = ""
    opt2: Optional[str] = ""
    opt3: Optional[str] = ""
    opt4: Optional[str] = ""
    correct_idx: int = 0
    explanation: Optional[str] = ""


class QuestionCreate(QuestionUpdate):
    bank_id: int
    insert_after_id: Optional[int] = None


class QuestionOrderUpdate(BaseModel):
    question_ids: List[int]


class TransferQuestionReq(BaseModel):
    target_bank_id: int


class BankRenameReq(BaseModel):
    name: str


class ExportCsvReq(BaseModel):
    bank_id: int
    question_ids: Optional[List[int]] = None


class ExportPdfReq(BaseModel):
    bank_id: int
    question_ids: Optional[List[int]] = None
    ordered_question_ids: Optional[List[int]] = None
    shuffle_questions: bool = False
    include_unsolved_copy: bool = True
    settings: Optional[Dict[str, Any]] = None
    lang: str = "en"


class CommunityCreateReq(BaseModel):
    title: str
    chat_id: str
    topic_id: Optional[int] = Field(default=None, ge=0)

    @field_validator("chat_id", mode="before")
    @classmethod
    def _validate_chat_id(cls, value):
        # Blank stays blank so the endpoint returns its Arabic 400;
        # anything else must be a numeric chat id or an @username.
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and not re.fullmatch(r"@[A-Za-z0-9_]{3,}|-?\d+", stripped):
                raise ValueError("chat_id must be a numeric id or @username")
        return value


class CommunityTestReq(BaseModel):
    comm_id: int


class BatchPublishReq(BaseModel):
    bank_id: Optional[int] = None
    question_ids: List[int] = Field(..., min_length=1, max_length=500)
    target_type: str
    comm_id: Optional[int] = None
    delay_sec: float = Field(default=0.0, ge=0, le=60, allow_inf_nan=False)
    shuffle_options: bool = False
    shuffle_questions: bool = False
    is_anonymous: bool = True
    track_responses: bool = False
    open_period: Optional[int] = Field(default=None, ge=5, le=600)
    limit_count: Optional[int] = Field(default=None, ge=1, le=500)
    quiz_title: Optional[str] = Field(default=None, max_length=500)
    send_titles: bool = False
    show_question_category: bool = False
    show_section_counts: bool = False
    written_delivery_method: Literal["classic", "reveal"] = "classic"


class JobControlReq(BaseModel):
    job_id: int
    action: str


class RetryFailedReq(BaseModel):
    job_id: int


class AdminUpsertReq(BaseModel):
    user_id: int = Field(..., gt=0)

    @field_validator("user_id", mode="before")
    @classmethod
    def _reject_bool_user_id(cls, value):
        if isinstance(value, bool):
            raise ValueError("user_id must be a positive Telegram user id")
        return value
    name: Optional[str] = "مشرف"
    tag: Optional[str] = "مشرف"
    can_create_bank: bool = True
    can_edit_others_banks: bool = False
    can_delete: bool = False
    can_publish: bool = True
    can_manage_admins: bool = False
    can_view_diagnostics: bool = False
    can_manage_destinations: bool = False
    can_manage_collective_quizzes: bool = False
    can_manage_online_exams: bool = False


class CollectiveQuizSaveReq(BaseModel):
    title: str
    bank_id: int
    question_ids: List[int]
    participant_selects_topics: bool = False
    participant_question_ids: List[int] = Field(default_factory=list)
    participant_configures_timing: bool = False
    show_in_start: bool = True
    show_question_category: bool = False
    delay_sec: float = 0
    question_timer: int = 60
    shuffle_questions: bool = False
    shuffle_options: bool = False
    track_responses: bool = False
    is_active: bool = True
    written_delivery_method: Literal["classic", "reveal"] = "classic"


class CollectiveQuizStatusReq(BaseModel):
    is_active: bool


class CollectiveQuizSettingsReq(BaseModel):
    show_start_catalog: bool = True


class OnlineExamSaveReq(BaseModel):
    title: str
    description: Optional[str] = ""
    bank_ids: List[int] = Field(default_factory=list)
    question_count: Optional[int] = 0
    duration_minutes: int = 0
    question_seconds: int = 0
    shuffle_questions: bool = False
    shuffle_options: bool = False
    explanation_mode: str = "after_submit"
    show_result: bool = True
    pass_percent: float = 50
    max_attempts: int = 0
    opens_at: Optional[datetime] = None
    closes_at: Optional[datetime] = None
    status: str = "draft"
    allow_section_selection: bool = True
    excluded_categories: List[str] = Field(default_factory=list)

    @field_validator(
        "bank_ids", "question_count", "duration_minutes", "question_seconds",
        "pass_percent", "max_attempts", mode="before",
    )
    @classmethod
    def _reject_bool_numbers(cls, value):
        if isinstance(value, bool):
            raise ValueError("numeric exam fields must not be booleans")
        if isinstance(value, list) and any(isinstance(v, bool) for v in value):
            raise ValueError("bank_ids must be integers")
        return value

    @field_validator("bank_ids", mode="before")
    @classmethod
    def _empty_bank_ids(cls, value):
        return [] if value is None else value

    @field_validator("question_count", mode="before")
    @classmethod
    def _empty_question_count_means_all(cls, value):
        # Empty / zero / non-positive means: use every question in
        # the selected bank(s).
        if value is None or (isinstance(value, str) and not value.strip()):
            return 0
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and value <= 0:
            return 0
        return value

    @field_validator("opens_at", "closes_at", mode="before")
    @classmethod
    def _empty_datetime(cls, value):
        # The Mini App form sends "" for an unset open/close time.
        if isinstance(value, str) and not value.strip():
            return None
        return value


class ExamStartReq(BaseModel):
    # Student-chosen duration for this attempt; None = exam default,
    # 0 = no timer.
    duration_minutes: Optional[int] = None
    # Seconds allowed per question for this attempt; None = exam
    # default, 0 = no per-question limit.
    question_seconds: Optional[int] = None
    # "bank_id:title_id" chosen by the user, or None for all sections.
    section_key: Optional[str] = None
    excluded_categories: List[str] = Field(default_factory=list)


class OnlineExamStatusReq(BaseModel):
    status: str


class ExamAnswerItem(BaseModel):
    question_id: int
    selected_index: Optional[int] = None
    text: Optional[str] = None

    @field_validator("question_id", "selected_index", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, value):
        if isinstance(value, bool):
            raise ValueError("question_id/selected_index must be integers")
        return value


class ExamSubmitReq(BaseModel):
    answers: List[ExamAnswerItem] = Field(default_factory=list)
    include_review: bool = False


class ExamAnswersBatchReq(BaseModel):
    answers: List[ExamAnswerItem] = Field(default_factory=list, max_length=5000)


class BroadcastButtonItem(BaseModel):
    text: str
    url: str


class BroadcastSendReq(BaseModel):
    target_type: str = "saved_comm"
    comm_id: Optional[int] = None
    body_html: str
    buttons: List[List[BroadcastButtonItem]] = []
    disable_preview: bool = True
    silent: bool = False
    pin_message: bool = False
    template_name: Optional[str] = None


class TemplateUpsertReq(BaseModel):
    name: str
    category: Optional[str] = "عام"
    body_html: str = ""
    buttons: List[List[BroadcastButtonItem]] = []
    disable_preview: bool = True


def _sanitize_button_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="كل زر رابط يجب أن يحتوي على رابط صالح.")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https", "tg"):
        raise HTTPException(
            status_code=400,
            detail=f"الرابط «{clean}» غير مدعوم. يُسمح فقط بروابط https:// أو http:// أو tg://",
        )
    return clean


def _build_url_keyboard(buttons_grid: List[List[BroadcastButtonItem]]) -> Optional[InlineKeyboardMarkup]:
    rows: List[List[InlineKeyboardButton]] = []
    for row in (buttons_grid or [])[:12]:
        kb_row: List[InlineKeyboardButton] = []
        for btn in (row or [])[:4]:
            label = (btn.text or "").strip()
            if not label:
                continue
            safe_url = _sanitize_button_url(btn.url)
            kb_row.append(InlineKeyboardButton(text=label[:64], url=safe_url))
        if kb_row:
            rows.append(kb_row)
    return InlineKeyboardMarkup(rows) if rows else None


def _normalize_buttons_payload(buttons_grid: List[List[BroadcastButtonItem]]) -> List[List[Dict[str, str]]]:
    normalized: List[List[Dict[str, str]]] = []
    for row in (buttons_grid or [])[:12]:
        clean_row = []
        for btn in (row or [])[:4]:
            label = (btn.text or "").strip()
            if not label:
                continue
            safe_url = _sanitize_button_url(btn.url)
            clean_row.append({"text": label[:64], "url": safe_url})
        if clean_row:
            normalized.append(clean_row)
    return normalized


def _format_live_job_card(
    job_id: int,
    target_label: str,
    quiz_title: str,
    sent_count: int,
    failed_count: int,
    total_count: int,
    status: str,
    shuffle_questions: bool,
    shuffle_options: bool,
    is_anonymous: bool,
    open_period: Optional[int],
    delay_sec: float,
    elapsed_sec: float,
    uncertain_count: int = 0,
) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    done_count = sent_count + failed_count + uncertain_count
    pct = round((done_count / total_count) * 100, 1) if total_count > 0 else 0.0
    filled = int(round((pct / 100.0) * 10))
    bar = ("■" * max(0, min(10, filled))) + ("□" * max(0, 10 - max(0, min(10, filled))))

    status_map = {
        "queued": "في الانتظار",
        "running": "قيد الإرسال الآن",
        "paused": "متوقف مؤقتاً",
        "cancelled": "ملغي",
        "completed": "مكتمل بنجاح",
        "partial_failed": "مكتمل مع أسئلة متعذرة",
        "partial_uncertain": "اكتمل مع نتائج غير مؤكدة",
        "uncertain": "تعذر تأكيد نتيجة الإرسال",
        "failed": "فشل الإرسال",
    }
    status_ar = html.escape(str(status_map.get(status, status)))
    title_line = f"<b>{html.escape(quiz_title)}</b>\n" if quiz_title else ""
    safe_target_label = html.escape(target_label or "المحادثة الخاصة")
    anon_label = "مجهول" if is_anonymous else "ظاهر (من يجاوب يظهر)"
    timer_label = f"{open_period}ث" if open_period else "بدون مؤقت"
    shuffle_q_lbl = "نعم" if shuffle_questions else "لا"
    shuffle_o_lbl = "نعم" if shuffle_options else "لا"

    text = (
        f"📡 <b>متابعة عملية إرسال الاختبار #{job_id}</b>\n"
        f"{title_line}"
        f"• الحالة: <b>{status_ar}</b>\n"
        f"• الوجهة: <b>{safe_target_label}</b>\n"
        f"• التقدم: <code>[{bar}]</code> <b>{pct}%</b> ({done_count}/{total_count})\n"
        f"• تم إرسالها: <b>{sent_count}</b> | متعذرة: <b>{failed_count}</b>\n"
        f"• نتيجة غير مؤكدة: <b>{uncertain_count}</b>\n"
        f"• الوقت المنقضي: <code>{int(elapsed_sec)}s</code> | التأخير: <code>{delay_sec}s</code>\n"
        f"• نوع الاختبار: <b>{anon_label}</b> | المؤقت: <b>{timer_label}</b>\n"
        f"• خلط الأسئلة: <b>{shuffle_q_lbl}</b> | خلط الخيارات: <b>{shuffle_o_lbl}</b>"
    )

    if status in ("queued", "running"):
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⏸ إيقاف مؤقت", callback_data=f"job:pause:{job_id}"),
                InlineKeyboardButton("⏹ إلغاء العملية", callback_data=f"job:cancel:{job_id}"),
            ],
            [InlineKeyboardButton("🔄 تحديث الآن", callback_data=f"job:refresh:{job_id}")],
        ])
    elif status == "paused":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("▶️ استئناف الإرسال", callback_data=f"job:resume:{job_id}"),
                InlineKeyboardButton("⏹ إلغاء العملية", callback_data=f"job:cancel:{job_id}"),
            ],
            [InlineKeyboardButton("🔄 تحديث الآن", callback_data=f"job:refresh:{job_id}")],
        ])
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 تحديث الحالة النهائية", callback_data=f"job:refresh:{job_id}")],
        ])

    return text, kb


def _read_job_snapshot(job_id: int) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, actor_id, target_label, quiz_title, total_count, sent_count,
                          failed_count, uncertain_count, status, shuffle_questions, shuffle_options,
                          is_anonymous, open_period, delay_sec, created_at
                   FROM publish_jobs WHERE id = %s""",
                (job_id,),
            )
            r = c.fetchone()
    if not r:
        return None
    created_at = r[14]
    elapsed = (datetime.now(timezone.utc) - created_at).total_seconds() if created_at else 0.0
    return {
        "id": r[0],
        "actor_id": r[1],
        "target_label": r[2] or "المحادثة الخاصة",
        "quiz_title": r[3] or "",
        "total_count": r[4] or 0,
        "sent_count": r[5] or 0,
        "failed_count": r[6] or 0,
        "uncertain_count": r[7] or 0,
        "status": r[8] or "queued",
        "shuffle_questions": bool(r[9]),
        "shuffle_options": bool(r[10]),
        "is_anonymous": bool(r[11]) if r[11] is not None else True,
        "open_period": r[12],
        "delay_sec": float(r[13] or 0.0),
        "elapsed_sec": max(0.0, elapsed),
    }


def _written_answer_callback_signature(scope: str, primary_id: int, secondary_id: int) -> str:
    payload = f"{scope}:{int(primary_id)}:{int(secondary_id)}".encode()
    return hmac.new(BOT_TOKEN.encode(), payload, hashlib.sha256).hexdigest()[:12]


def _save_publish_job_written_answer(job_id: int, question_id: int, answer: str, chat_id: int, message_id: int):
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO publish_job_written_answers (job_id, question_id, answer, chat_id, message_id)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (job_id, question_id) DO UPDATE SET
                     answer = EXCLUDED.answer, chat_id = EXCLUDED.chat_id, message_id = EXCLUDED.message_id""",
                (job_id, question_id, answer or "", chat_id, message_id),
            )
        conn.commit()


def _get_publish_job_written_answer(job_id: int, question_id: int, chat_id: int, message_id: int) -> Optional[str]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT a.answer FROM publish_job_written_answers a
                   JOIN publish_jobs j ON j.id = a.job_id
                   WHERE a.job_id = %s AND a.question_id = %s
                     AND a.chat_id = %s AND a.message_id = %s""",
                (job_id, question_id, chat_id, message_id),
            )
            row = c.fetchone()
    return row[0] if row else None


def _get_collective_written_answer(
    attempt_id: int,
    position: int,
    user_id: int,
    message_id: int,
) -> Optional[str]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT aq.written_answer FROM collective_quiz_attempt_questions aq
                   JOIN collective_quiz_attempts a ON a.id = aq.attempt_id
                   WHERE aq.attempt_id = %s AND aq.position = %s
                     AND a.telegram_user_id = %s AND a.status = 'started'
                     AND a.current_position = %s AND a.current_message_id = %s
                     AND aq.q_type = 'written' AND aq.written_delivery_method = 'reveal'""",
                (attempt_id, position, user_id, position, message_id),
            )
            row = c.fetchone()
    return row[0] if row else None


def _collective_quiz_start_info(token: str) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT q.id, q.title, q.is_active, q.participant_selects_topics,
                          (SELECT COUNT(*) FROM collective_quiz_questions
                           WHERE quiz_id = q.id AND participant_visible = TRUE)
                   FROM collective_quizzes q WHERE q.token = %s""",
                (token,),
            )
            row = c.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "title": row[1],
        "is_active": bool(row[2]),
        "participant_selects_topics": bool(row[3]),
        "question_count": row[4],
    }


def _collective_start_catalog() -> Dict[str, Any]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT show_start_catalog FROM collective_quiz_settings WHERE id = 1"
            )
            setting = c.fetchone()
            enabled = bool(setting[0]) if setting else True
            if not enabled:
                return {"enabled": False, "quizzes": []}
            c.execute(
                """SELECT q.title, q.share_url,
                          (SELECT COUNT(*) FROM collective_quiz_questions qq
                           WHERE qq.quiz_id = q.id AND qq.participant_visible = TRUE)
                   FROM collective_quizzes q
                   WHERE q.is_active = TRUE AND q.show_in_start = TRUE
                     AND q.participant_selects_topics = TRUE
                   ORDER BY q.id DESC"""
            )
            rows = c.fetchall()
    return {
        "enabled": True,
        "quizzes": [
            {"title": row[0], "share_url": row[1], "question_count": row[2]}
            for row in rows
            if row[2] > 0
        ],
    }


def _collective_quiz_sections(token: str) -> List[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT qq.section_id, qq.section_title, MIN(qq.position), COUNT(*)
                   FROM collective_quiz_questions qq
                   JOIN collective_quizzes q ON q.id = qq.quiz_id
                   WHERE q.token = %s AND qq.participant_visible = TRUE
                   GROUP BY qq.section_id, qq.section_title
                   ORDER BY MIN(qq.position)""",
                (token,),
            )
            rows = c.fetchall()
    return [
        {"id": row[0], "title": row[1], "question_count": row[3]}
        for row in rows
    ]


def _collective_title_keyboard(token: str, sections: List[Dict[str, Any]], page: int = 0):
    page_size = 10
    page_count = max(1, (len(sections) + page_size - 1) // page_size)
    page = max(0, min(page, page_count - 1))
    current = sections[page * page_size:(page + 1) * page_size]
    buttons = [
        InlineKeyboardButton(
            f"{section['question_count']} سؤال | {section['title'][:32]}",
            callback_data=f"cq:title:{token}:{section['id']}",
        )
        for section in current
    ]
    rows = [[button] for button in buttons]
    if page_count > 1:
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton("⬅️ السابق", callback_data=f"cq:titles_page:{token}:{page - 1}")
            )
        if page + 1 < page_count:
            navigation.append(
                InlineKeyboardButton("التالي ➡️", callback_data=f"cq:titles_page:{token}:{page + 1}")
            )
        if navigation:
            rows.append(navigation)
    return InlineKeyboardMarkup(rows)


def _collective_tag_keyboard(
    token: str,
    section_id: int,
    state: Dict[str, Any],
    page: int = 0,
):
    page_size = 10
    categories = state["categories"]
    page_count = max(1, (len(categories) + page_size - 1) // page_size)
    page = max(0, min(page, page_count - 1))
    selected = set(state["selected_categories"])
    current = categories[page * page_size:(page + 1) * page_size]
    buttons = []
    for index, category in enumerate(categories):
        if not page * page_size <= index < (page + 1) * page_size:
            continue
        is_on = category in selected
        label = (category or "بدون وسم")[:48]
        buttons.append(
            InlineKeyboardButton(
                f"{'✅' if is_on else '▫️'} {label}: {'ON' if is_on else 'OFF'}",
                callback_data=f"cq:tag:{token}:{section_id}:{index}",
            )
        )
    rows = [[button] for button in buttons]
    rows.append([
        InlineKeyboardButton(
            "التالي: الوقت ⏱️" if state["participant_configures_timing"] else "ابدأ الاختبار 🚀",
            callback_data=(
                f"cq:timing:{token}:{section_id}"
                if state["participant_configures_timing"]
                else f"cq:begin:{token}:{section_id}"
            ),
        )
    ])
    if page_count > 1:
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton(
                    "⬅️ السابق",
                    callback_data=f"cq:tags_page:{token}:{section_id}:{page - 1}",
                )
            )
        if page + 1 < page_count:
            navigation.append(
                InlineKeyboardButton(
                    "التالي ➡️",
                    callback_data=f"cq:tags_page:{token}:{section_id}:{page + 1}",
                )
            )
        if navigation:
            rows.append(navigation)
    rows.append([
        InlineKeyboardButton("اختيار محاضرة أخرى", callback_data=f"cq:back:{token}")
    ])
    return InlineKeyboardMarkup(rows)


def _collective_timing_keyboard(token: str, section_id: int, state: Dict[str, Any]):
    timers = [0, 15, 30, 45, 60, 90, 120, 300]
    delays = [0, 1, 2, 3, 5]
    timer_buttons = [
        InlineKeyboardButton(
            f"{'✅ ' if state['question_timer'] == seconds else ''}"
            f"{'بدون مؤقت' if seconds == 0 else f'{seconds} ثانية'}",
            callback_data=f"cq:timer:{token}:{section_id}:{index}",
        )
        for index, seconds in enumerate(timers)
    ]
    delay_buttons = [
        InlineKeyboardButton(
            f"{'✅ ' if state['delay_sec'] == seconds else ''}"
            f"{'بدون فاصل' if seconds == 0 else f'{seconds} ثانية'}",
            callback_data=f"cq:delay:{token}:{section_id}:{index}",
        )
        for index, seconds in enumerate(delays)
    ]
    rows = [timer_buttons[index:index + 2] for index in range(0, len(timer_buttons), 2)]
    rows.append([InlineKeyboardButton("الفاصل بين الأسئلة:", callback_data=f"cq:timing:{token}:{section_id}")])
    rows.extend(delay_buttons[index:index + 2] for index in range(0, len(delay_buttons), 2))
    rows.append([
        InlineKeyboardButton("ابدأ الاختبار 🚀", callback_data=f"cq:begin:{token}:{section_id}"),
        InlineKeyboardButton("رجوع للوسوم", callback_data=f"cq:tags_page:{token}:{section_id}:0"),
    ])
    return InlineKeyboardMarkup(rows)


def _collective_quiz_setup_state(
    token: str,
    user_id: int,
    message_id: int,
) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT q.id, s.section_id, s.selected_categories, s.message_id,
                          (SELECT section_title FROM collective_quiz_questions
                           WHERE quiz_id = q.id AND section_id = s.section_id
                             AND participant_visible = TRUE ORDER BY position LIMIT 1),
                          s.question_timer, s.delay_sec, q.participant_configures_timing
                   FROM collective_quiz_setup_sessions s
                   JOIN collective_quizzes q ON q.id = s.quiz_id
                   WHERE q.token = %s AND q.is_active = TRUE
                     AND q.participant_selects_topics = TRUE
                     AND s.telegram_user_id = %s""",
                (token, user_id),
            )
            row = c.fetchone()
            if not row or int(row[3]) != int(message_id):
                return None
            c.execute(
                """SELECT DISTINCT category FROM collective_quiz_questions
                   WHERE quiz_id = %s AND section_id = %s AND participant_visible = TRUE
                   ORDER BY category""",
                (row[0], row[1]),
            )
            categories = [category[0] or "" for category in c.fetchall()]
    selected = row[2] if isinstance(row[2], list) else json.loads(row[2] or "[]")
    return {
        "quiz_id": row[0],
        "section_id": row[1],
        "section_title": row[4] or "بدون عنوان",
        "selected_categories": [str(category) for category in selected],
        "categories": categories,
        "question_timer": row[5],
        "delay_sec": float(row[6]),
        "participant_configures_timing": bool(row[7]),
    }


def _set_collective_quiz_setup_section(
    token: str,
    user_id: int,
    message_id: int,
    section_id: int,
) -> Optional[Dict[str, Any]]:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, question_timer, delay_sec, participant_configures_timing
                   FROM collective_quizzes
                   WHERE token = %s AND is_active = TRUE
                     AND participant_selects_topics = TRUE""",
                (token,),
            )
            quiz = c.fetchone()
            if not quiz:
                return None
            quiz_id = quiz[0]
            c.execute(
                """SELECT DISTINCT category FROM collective_quiz_questions
                   WHERE quiz_id = %s AND section_id = %s AND participant_visible = TRUE
                   ORDER BY category""",
                (quiz_id, section_id),
            )
            categories = [row[0] or "" for row in c.fetchall()]
            if not categories:
                return None
            c.execute(
                """SELECT section_title FROM collective_quiz_questions
                   WHERE quiz_id = %s AND section_id = %s AND participant_visible = TRUE
                   ORDER BY position LIMIT 1""",
                (quiz_id, section_id),
            )
            section_title_row = c.fetchone()
            c.execute(
                """INSERT INTO collective_quiz_setup_sessions
                   (quiz_id, telegram_user_id, message_id, section_id, selected_categories,
                    question_timer, delay_sec, updated_at)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, NOW())
                   ON CONFLICT (quiz_id, telegram_user_id) DO UPDATE SET
                       message_id = EXCLUDED.message_id,
                       section_id = EXCLUDED.section_id,
                       selected_categories = EXCLUDED.selected_categories,
                       question_timer = EXCLUDED.question_timer,
                       delay_sec = EXCLUDED.delay_sec,
                       updated_at = NOW()""",
                (
                    quiz_id,
                    user_id,
                    message_id,
                    section_id,
                    json.dumps(categories, ensure_ascii=False),
                    quiz[1],
                    quiz[2],
                ),
            )
        conn.commit()
    return {
        "quiz_id": quiz_id,
        "section_id": section_id,
        "section_title": section_title_row[0] if section_title_row else "بدون عنوان",
        "selected_categories": categories,
        "categories": categories,
        "question_timer": quiz[1],
        "delay_sec": float(quiz[2]),
        "participant_configures_timing": bool(quiz[3]),
    }


def _toggle_collective_quiz_setup_category(
    token: str,
    user_id: int,
    message_id: int,
    section_id: int,
    category_index: int,
) -> Optional[Dict[str, Any]]:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT q.id, s.selected_categories,
                          (SELECT section_title FROM collective_quiz_questions
                           WHERE quiz_id = q.id AND section_id = s.section_id
                             AND participant_visible = TRUE ORDER BY position LIMIT 1),
                          s.question_timer, s.delay_sec, q.participant_configures_timing
                   FROM collective_quiz_setup_sessions s
                   JOIN collective_quizzes q ON q.id = s.quiz_id
                   WHERE q.token = %s AND q.is_active = TRUE
                     AND q.participant_selects_topics = TRUE
                     AND s.telegram_user_id = %s AND s.message_id = %s
                     AND s.section_id = %s
                   FOR UPDATE OF s""",
                (token, user_id, message_id, section_id),
            )
            session = c.fetchone()
            if not session:
                return None
            c.execute(
                """SELECT DISTINCT category FROM collective_quiz_questions
                   WHERE quiz_id = %s AND section_id = %s AND participant_visible = TRUE
                   ORDER BY category""",
                (session[0], section_id),
            )
            categories = [row[0] or "" for row in c.fetchall()]
            if not 0 <= category_index < len(categories):
                return None
            selected = (
                session[1]
                if isinstance(session[1], list)
                else json.loads(session[1] or "[]")
            )
            selected = [str(category) for category in selected]
            category = categories[category_index]
            if category in selected:
                selected.remove(category)
            else:
                selected.append(category)
            c.execute(
                """UPDATE collective_quiz_setup_sessions
                   SET selected_categories = %s::jsonb, updated_at = NOW()
                   WHERE quiz_id = %s AND telegram_user_id = %s""",
                (json.dumps(selected, ensure_ascii=False), session[0], user_id),
            )
        conn.commit()
    return {
        "quiz_id": session[0],
        "section_id": section_id,
        "section_title": session[2] or "بدون عنوان",
        "selected_categories": selected,
        "categories": categories,
        "question_timer": session[3],
        "delay_sec": float(session[4]),
        "participant_configures_timing": bool(session[5]),
    }


def _update_collective_quiz_setup_timing(
    token: str,
    user_id: int,
    message_id: int,
    section_id: int,
    setting: str,
    value_index: int,
) -> Optional[Dict[str, Any]]:
    allowed_values = {
        "timer": [0, 15, 30, 45, 60, 90, 120, 300],
        "delay": [0, 1, 2, 3, 5],
    }
    if setting not in allowed_values or not 0 <= value_index < len(allowed_values[setting]):
        return None
    value = allowed_values[setting][value_index]
    column = "question_timer" if setting == "timer" else "delay_sec"
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                f"""SELECT q.id FROM collective_quiz_setup_sessions s
                    JOIN collective_quizzes q ON q.id = s.quiz_id
                    WHERE q.token = %s AND q.is_active = TRUE
                      AND q.participant_selects_topics = TRUE
                      AND q.participant_configures_timing = TRUE
                      AND s.telegram_user_id = %s AND s.message_id = %s
                      AND s.section_id = %s
                    FOR UPDATE OF s""",
                (token, user_id, message_id, section_id),
            )
            session = c.fetchone()
            if not session:
                return None
            c.execute(
                f"""UPDATE collective_quiz_setup_sessions SET {column} = %s, updated_at = NOW()
                    WHERE quiz_id = %s AND telegram_user_id = %s""",
                (value, session[0], user_id),
            )
        conn.commit()
    return _collective_quiz_setup_state(token, user_id, message_id)


def _clear_collective_quiz_setup(token: str, user_id: int, message_id: int) -> bool:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """DELETE FROM collective_quiz_setup_sessions s
                   USING collective_quizzes q
                   WHERE s.quiz_id = q.id AND q.token = %s
                     AND s.telegram_user_id = %s AND s.message_id = %s""",
                (token, user_id, message_id),
            )
            deleted = c.rowcount > 0
        conn.commit()
    return deleted


def _prepare_collective_attempt_questions(
    questions: List[Dict[str, Any]],
    shuffle_questions: bool,
    shuffle_options: bool,
) -> List[Dict[str, Any]]:
    prepared = [dict(question, options=list(question["options"])) for question in questions]
    if shuffle_questions:
        random.shuffle(prepared)
    if shuffle_options:
        for question in prepared:
            if question["q_type"] != "mcq":
                continue
            indexed_options = list(enumerate(question["options"]))
            random.shuffle(indexed_options)
            question["options"] = [option for _, option in indexed_options]
            question["correct_idx"] = next(
                index for index, (original_index, _) in enumerate(indexed_options)
                if original_index == question["correct_idx"]
            )
    return prepared


def _create_collective_quiz_attempt(
    token: str,
    user: Any,
    setup_message_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    user_id = int(user.id)
    user_name = format_display_name({
        "first_name": getattr(user, "first_name", ""),
        "last_name": getattr(user, "last_name", ""),
        "username": getattr(user, "username", ""),
    })[:128]
    username = (getattr(user, "username", "") or "")[:64]
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (token, str(user_id)))
            c.execute(
                """SELECT id, title, question_timer, delay_sec, shuffle_questions,
                          shuffle_options, is_active, written_delivery_method,
                          participant_selects_topics, participant_configures_timing,
                          show_question_category
                   FROM collective_quizzes WHERE token = %s FOR SHARE""",
                (token,),
            )
            quiz = c.fetchone()
            if not quiz or not quiz[6]:
                return None
            c.execute(
                """SELECT id, current_position, current_poll_id, current_message_id,
                          question_timer, delay_sec, quiz_title, section_id, section_title
                   FROM collective_quiz_attempts
                   WHERE quiz_id = %s AND telegram_user_id = %s AND status = 'started'
                   ORDER BY started_at DESC LIMIT 1 FOR UPDATE""",
                (quiz[0], user_id),
            )
            active_attempt = c.fetchone()
            if active_attempt:
                conn.commit()
                return {
                    "attempt_id": active_attempt[0],
                    "position": active_attempt[1],
                    "previous_poll_id": active_attempt[2],
                    "previous_message_id": active_attempt[3],
                    "user_id": user_id,
                    "question_timer": active_attempt[4],
                    "delay_sec": float(active_attempt[5]),
                    "quiz_title": active_attempt[6],
                    "section_id": active_attempt[7],
                    "section_title": active_attempt[8],
                    "resumed": True,
                }

            section_id = 0
            section_title = quiz[1]
            question_timer = quiz[2]
            delay_sec = quiz[3]
            if quiz[8]:
                if setup_message_id is None:
                    return None
                c.execute(
                    """SELECT section_id, selected_categories, question_timer, delay_sec,
                              (SELECT section_title FROM collective_quiz_questions
                               WHERE quiz_id = %s AND section_id = collective_quiz_setup_sessions.section_id
                                 AND participant_visible = TRUE ORDER BY position LIMIT 1)
                       FROM collective_quiz_setup_sessions
                       WHERE quiz_id = %s AND telegram_user_id = %s AND message_id = %s
                       FOR UPDATE""",
                    (quiz[0], quiz[0], user_id, setup_message_id),
                )
                setup = c.fetchone()
                if not setup:
                    return None
                section_id = setup[0]
                section_title = setup[4] or "بدون عنوان"
                if quiz[9]:
                    question_timer = setup[2]
                    delay_sec = float(setup[3])
                selected_categories = (
                    setup[1]
                    if isinstance(setup[1], list)
                    else json.loads(setup[1] or "[]")
                )
                selected_categories = [str(category) for category in selected_categories]
                if not selected_categories:
                    return None
                c.execute(
                    """SELECT DISTINCT category FROM collective_quiz_questions
                       WHERE quiz_id = %s AND section_id = %s AND participant_visible = TRUE""",
                    (quiz[0], setup[0]),
                )
                available_categories = {row[0] or "" for row in c.fetchall()}
                if not set(selected_categories).issubset(available_categories):
                    return None
                c.execute(
                    """SELECT question, options, correct_idx, explanation, q_type,
                              written_answer, COALESCE(category, '')
                       FROM collective_quiz_questions
                       WHERE quiz_id = %s AND section_id = %s
                         AND participant_visible = TRUE AND category = ANY(%s)
                       ORDER BY position""",
                    (quiz[0], setup[0], selected_categories),
                )
            else:
                c.execute(
                    """SELECT question, options, correct_idx, explanation, q_type,
                              written_answer, COALESCE(category, '')
                       FROM collective_quiz_questions
                       WHERE quiz_id = %s AND participant_visible = TRUE
                       ORDER BY position""",
                    (quiz[0],),
                )
            questions = []
            for row in c.fetchall():
                options = row[1] if isinstance(row[1], list) else json.loads(row[1])
                question_text = row[0]
                category = (row[6] or "").strip()
                if quiz[10] and category:
                    question_text = f"[{category}] {question_text}"
                questions.append({
                    "question": question_text,
                    "options": list(options),
                    "correct_idx": row[2],
                    "explanation": row[3] or "",
                    "q_type": row[4] or "mcq",
                    "written_answer": row[5] or "",
                    "written_delivery_method": quiz[7] or "classic",
                })
            if not questions:
                return None
            questions = _prepare_collective_attempt_questions(questions, quiz[4], quiz[5])
            for question in questions:
                if question["q_type"] == "written":
                    question["options"] = ["Yes, I solved it", "No, I did not"]

            c.execute(
                """INSERT INTO collective_quiz_attempts
                   (quiz_id, telegram_user_id, participant_name, username, quiz_title,
                question_count, question_timer, delay_sec, section_id, section_title)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (
                quiz[0], user_id, user_name, username,
                f"{quiz[1]} — {section_title}" if quiz[8] else quiz[1],
                len(questions), question_timer, delay_sec, section_id, section_title,
                ),
            )
            attempt_id = c.fetchone()[0]
            attempt_questions = [
                (
                    attempt_id,
                    position,
                    question["question"],
                    json.dumps(question["options"], ensure_ascii=False),
                    question["correct_idx"],
                    question["explanation"],
                    question["q_type"],
                    question["written_answer"],
                    question.get("written_delivery_method", "classic"),
                )
                for position, question in enumerate(questions)
            ]
            execute_values(
                c,
                """INSERT INTO collective_quiz_attempt_questions
                   (attempt_id, position, question, options, correct_idx, explanation,
                    q_type, written_answer, written_delivery_method)
                   VALUES %s""",
                attempt_questions,
                template="(%s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)",
                page_size=200,
            )
            if quiz[8]:
                c.execute(
                    """DELETE FROM collective_quiz_setup_sessions
                       WHERE quiz_id = %s AND telegram_user_id = %s""",
                    (quiz[0], user_id),
                )
        conn.commit()
    return {
        "attempt_id": attempt_id,
        "position": 0,
        "previous_poll_id": None,
        "previous_message_id": None,
        "user_id": user_id,
        "question_timer": question_timer,
        "delay_sec": delay_sec,
        "quiz_title": f"{quiz[1]} — {section_title}" if quiz[8] else quiz[1],
        "section_id": section_id,
        "section_title": section_title,
        "resumed": False,
    }


def _advance_collective_quiz_attempt(
    poll_id: Optional[str],
    selected_option: Optional[int],
    attempt_id: Optional[int] = None,
    expected_position: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    with PooledConn() as conn:
        with conn.cursor() as c:
            if attempt_id is not None and expected_position is not None:
                c.execute(
                    """SELECT a.id, a.quiz_id, a.telegram_user_id, a.current_position,
                              a.question_count, a.current_message_id, q.is_active,
                              q.track_responses
                       FROM collective_quiz_attempts a
                       JOIN collective_quizzes q ON q.id = a.quiz_id
                       WHERE a.id = %s AND a.current_position = %s AND a.status = 'started'
                         AND a.delivery_claim_token IS NULL
                       FOR UPDATE OF a""",
                    (attempt_id, expected_position),
                )
            else:
                c.execute(
                    """SELECT a.id, a.quiz_id, a.telegram_user_id, a.current_position,
                              a.question_count, a.current_message_id, q.is_active,
                              q.track_responses
                       FROM collective_quiz_attempts a
                       JOIN collective_quizzes q ON q.id = a.quiz_id
                       WHERE a.current_poll_id = %s AND a.status = 'started'
                       FOR UPDATE OF a""",
                    (str(poll_id),),
                )
            attempt = c.fetchone()
            if not attempt:
                return None
            attempt_id, quiz_id, user_id, position, question_count, message_id = attempt[:6]
            quiz_is_active = bool(attempt[6]) if len(attempt) > 6 else True
            track_responses = bool(attempt[7]) if len(attempt) > 7 else True
            if not quiz_is_active:
                # Deactivated quiz: end the attempt gracefully instead of
                # advancing it (consistent with /start being blocked).
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET status = 'stopped', current_poll_id = NULL,
                           current_message_id = NULL, current_question_expires_at = NULL,
                           delivery_claim_token = NULL, delivery_claim_position = NULL,
                           delivery_claimed_at = NULL
                       WHERE id = %s AND status = 'started'""",
                    (attempt_id,),
                )
                conn.commit()
                return {
                    "attempt_id": attempt_id,
                    "quiz_id": quiz_id,
                    "user_id": user_id,
                    "message_id": message_id,
                    "position": position,
                    "is_complete": False,
                    "deactivated": True,
                    "delay_sec": 0,
                }
            c.execute(
                """SELECT correct_idx, options FROM collective_quiz_attempt_questions
                   WHERE attempt_id = %s AND position = %s""",
                (attempt_id, position),
            )
            question = c.fetchone()
            if not question:
                return None
            options = question[1] if isinstance(question[1], list) else json.loads(question[1])
            if selected_option is not None and not 0 <= selected_option < len(options):
                return None
            is_skipped = selected_option is None
            is_correct = not is_skipped and selected_option == question[0]
            # When tracking is off, store no per-answer detail (NULLs) so
            # toggling tracking on later cannot retroactively expose it.
            # Scoring counts below are computed independently of this row.
            stored_selected = selected_option if track_responses else None
            stored_correct = is_correct if track_responses else None
            c.execute(
                """INSERT INTO collective_quiz_answers
                   (attempt_id, question_position, selected_option, is_correct)
                   VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (attempt_id, position, stored_selected, stored_correct),
            )
            if c.rowcount != 1:
                return None
            next_position = position + 1
            is_complete = next_position >= question_count
            c.execute(
                """UPDATE collective_quiz_attempts
                   SET correct_count = correct_count + %s,
                       wrong_count = wrong_count + %s,
                       skipped_count = skipped_count + %s,
                       current_position = %s,
                       current_poll_id = NULL,
                       current_message_id = NULL,
                       current_question_expires_at = NULL,
                       delivery_claim_token = NULL,
                       delivery_claim_position = NULL,
                       delivery_claimed_at = NULL,
                       status = %s,
                       completed_at = CASE WHEN %s THEN NOW() ELSE completed_at END
                   WHERE id = %s""",
                (
                    int(is_correct), int(not is_correct and not is_skipped), int(is_skipped),
                    next_position, "completed" if is_complete else "started", is_complete, attempt_id,
                ),
            )
        conn.commit()
    return {
        "attempt_id": attempt_id,
        "quiz_id": quiz_id,
        "user_id": user_id,
        "message_id": message_id,
        "position": next_position,
        "is_complete": is_complete,
        "delay_sec": 0,
    }


def _mark_collective_quiz_attempt_failed(attempt_id: int, claim_token: Optional[str] = None):
    with PooledConn() as conn:
        with conn.cursor() as c:
            if claim_token:
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET status = 'failed', current_poll_id = NULL, current_message_id = NULL,
                           current_question_expires_at = NULL, delivery_claim_token = NULL,
                           delivery_claim_position = NULL, delivery_claimed_at = NULL
                       WHERE id = %s AND status = 'started' AND delivery_claim_token = %s""",
                    (attempt_id, claim_token),
                )
            else:
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET status = 'failed', current_poll_id = NULL, current_message_id = NULL,
                           current_question_expires_at = NULL, delivery_claim_token = NULL,
                           delivery_claim_position = NULL, delivery_claimed_at = NULL
                       WHERE id = %s AND status = 'started'""",
                    (attempt_id,),
                )
        conn.commit()


def _clear_collective_current_poll(attempt_id: int, poll_id: str) -> bool:
    """Atomically detach the current poll before stopping it on resume, so a
    racing closed-poll update cannot record a skip. Only one resumer wins."""
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE collective_quiz_attempts
                   SET current_poll_id = NULL, current_message_id = NULL,
                       current_question_expires_at = NULL, delivery_claim_token = NULL,
                       delivery_claim_position = NULL, delivery_claimed_at = NULL
                   WHERE id = %s AND status = 'started' AND current_poll_id = %s""",
                (attempt_id, str(poll_id)),
            )
            cleared = getattr(c, "rowcount", 1) == 1
        conn.commit()
    return cleared


def _collective_attempt_still_active(attempt_id: int, position: int, claim_token=None) -> bool:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE collective_quiz_attempts a
                   SET delivery_claimed_at = NOW()
                   FROM collective_quizzes q
                   WHERE q.id = a.quiz_id AND q.is_active = TRUE
                     AND a.id = %s AND a.status = 'started' AND a.current_position = %s
                     AND (%s::text IS NULL OR a.delivery_claim_token = %s)""",
                (attempt_id, position, claim_token, claim_token),
            )
            active = getattr(c, "rowcount", 1) == 1
        conn.commit()
    return active


def _stop_latest_collective_quiz_attempt(user_id: int) -> Optional[Dict[str, Any]]:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, quiz_title, current_message_id, current_poll_id
                   FROM collective_quiz_attempts
                   WHERE telegram_user_id = %s AND status = 'started'
                   ORDER BY started_at DESC, id DESC
                   LIMIT 1 FOR UPDATE""",
                (user_id,),
            )
            attempt = c.fetchone()
            if not attempt:
                return None
            c.execute(
                """UPDATE collective_quiz_attempts
                   SET status = 'stopped', current_poll_id = NULL, current_message_id = NULL,
                       current_question_expires_at = NULL, delivery_claim_token = NULL,
                       delivery_claim_position = NULL, delivery_claimed_at = NULL
                   WHERE id = %s AND status = 'started'""",
                (attempt[0],),
            )
            if c.rowcount != 1:
                return None
        conn.commit()
    return {
        "attempt_id": attempt[0],
        "quiz_title": attempt[1],
        "message_id": attempt[2],
        "poll_id": attempt[3],
    }


def _latest_collective_quiz_poll(user_id: int) -> Optional[str]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT current_poll_id FROM collective_quiz_attempts
                   WHERE telegram_user_id = %s AND status = 'started'
                     AND current_poll_id IS NOT NULL
                   ORDER BY started_at DESC, id DESC LIMIT 1""",
                (user_id,),
            )
            row = c.fetchone()
    return str(row[0]) if row else None


def _load_collective_quiz_attempt_question(attempt_id: int, position: int) -> Optional[tuple]:
    """Atomically claim delivery of (attempt, position) and load the question.

    Only one deliverer wins: a concurrent double-start/resume for the same
    position gets None. A claim older than 90s is considered abandoned.
    The claim token is appended as a 12th element of the returned row.
    """
    claim_token = uuid.uuid4().hex
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE collective_quiz_attempts a
                   SET delivery_claim_token = %s, delivery_claim_position = %s,
                       delivery_claimed_at = NOW()
                   FROM collective_quizzes q
                   WHERE q.id = a.quiz_id AND q.is_active = TRUE
                     AND a.id = %s AND a.current_position = %s AND a.status = 'started'
                     AND (a.delivery_claim_token IS NULL
                          OR a.delivery_claim_position IS DISTINCT FROM %s
                          OR a.delivery_claimed_at < NOW() - INTERVAL '90 seconds')""",
                (claim_token, position, attempt_id, position, position),
            )
            if getattr(c, "rowcount", 1) != 1:
                conn.rollback()
                return None
            c.execute(
                """SELECT a.telegram_user_id, a.quiz_title, a.question_timer, a.delay_sec,
                          aq.question, aq.options, aq.correct_idx, aq.explanation,
                          aq.q_type, aq.written_answer, aq.written_delivery_method
                   FROM collective_quiz_attempts a
                   JOIN collective_quizzes q ON q.id = a.quiz_id
                   JOIN collective_quiz_attempt_questions aq ON aq.attempt_id = a.id
                   WHERE a.id = %s AND a.current_position = %s AND a.status = 'started'
                     AND q.is_active = TRUE AND aq.position = %s""",
                (attempt_id, position, position),
            )
            row = c.fetchone()
            if not row:
                conn.rollback()
                return None
        conn.commit()
    return tuple(row) + (claim_token,)


def _save_collective_quiz_poll(
    attempt_id: int,
    position: int,
    poll_id: str,
    message_id: int,
    question_timer: int,
    claim_token: Optional[str] = None,
) -> bool:
    with PooledConn() as conn:
        with conn.cursor() as c:
            if claim_token:
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET current_poll_id = %s, current_message_id = %s,
                           delivery_claim_token = NULL, delivery_claim_position = NULL,
                           delivery_claimed_at = NULL,
                           current_question_expires_at = CASE
                               WHEN %s > 0 THEN NOW() + (%s * INTERVAL '1 second')
                               ELSE NULL
                           END
                       WHERE id = %s AND status = 'started' AND current_position = %s
                         AND delivery_claim_token = %s""",
                    (poll_id, message_id, question_timer, question_timer + 3,
                     attempt_id, position, claim_token),
                )
            else:
                c.execute(
                    """UPDATE collective_quiz_attempts
                       SET current_poll_id = %s, current_message_id = %s,
                           delivery_claim_token = NULL, delivery_claim_position = NULL,
                           delivery_claimed_at = NULL,
                           current_question_expires_at = CASE
                               WHEN %s > 0 THEN NOW() + (%s * INTERVAL '1 second')
                               ELSE NULL
                           END
                       WHERE id = %s AND status = 'started' AND current_position = %s""",
                    (poll_id, message_id, question_timer, question_timer + 3, attempt_id, position),
                )
            saved = getattr(c, "rowcount", 1) == 1
        conn.commit()
    return saved


def _register_publish_job_poll(
    job_id: int,
    question_id: int,
    poll_id: str,
    question: str,
    options: List[str],
    q_type: str,
    correct_option: Optional[int] = None,
    telegram_chat_id: Optional[str] = None,
    telegram_message_id: Optional[int] = None,
    telegram_thread_id: Optional[int] = None,
    reference_answer: Optional[str] = None,
):
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO publish_job_polls
                   (poll_id, job_id, question_id, question, options, q_type, correct_option,
                    telegram_chat_id, telegram_message_id, telegram_thread_id, reference_answer)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)""",
                (
                    str(poll_id), job_id, question_id, question,
                    json.dumps(options, ensure_ascii=False), q_type, correct_option,
                    str(telegram_chat_id) if telegram_chat_id is not None else None,
                    telegram_message_id, telegram_thread_id, reference_answer,
                ),
            )
        conn.commit()


def _record_publish_job_poll_answer(poll_id: str, user: Any, option_ids: List[int]) -> bool:
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT j.track_responses, j.written_delivery_method
                   FROM publish_job_polls p JOIN publish_jobs j ON j.id = p.job_id
                   WHERE p.poll_id = %s""",
                (str(poll_id),),
            )
            job_row = c.fetchone()
            if not job_row:
                return False
            if not job_row[0] and (len(job_row) < 2 or (job_row[1] or "classic") != "reveal"):
                # Tracking off: acknowledge as a publish poll but store nothing.
                return True
            user_id = int(user.id)
            if not option_ids:
                c.execute(
                    "DELETE FROM publish_job_responses WHERE poll_id = %s AND user_id = %s",
                    (str(poll_id), user_id),
                )
            else:
                participant_name = format_display_name({
                    "first_name": getattr(user, "first_name", ""),
                    "last_name": getattr(user, "last_name", ""),
                    "username": getattr(user, "username", ""),
                })[:128]
                username = (getattr(user, "username", "") or "")[:64]
                c.execute(
                    """INSERT INTO publish_job_responses
                       (poll_id, user_id, participant_name, username, selected_option)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (poll_id, user_id) DO UPDATE SET
                         participant_name = EXCLUDED.participant_name,
                         username = EXCLUDED.username,
                         selected_option = EXCLUDED.selected_option,
                         answered_at = NOW()""",
                    (str(poll_id), user_id, participant_name, username, option_ids[0]),
                )
        conn.commit()
    return True


def _load_publish_written_callback(poll_id: str) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT p.question_id, p.question, p.options, p.telegram_chat_id,
                          p.telegram_message_id, p.telegram_thread_id
                   FROM publish_job_polls p
                   JOIN publish_jobs j ON j.id = p.job_id
                   WHERE p.poll_id = %s AND p.q_type = 'written'""",
                (poll_id,),
            )
            row = c.fetchone()
    if not row:
        return None
    return {
        "question_id": row[0],
        "question": row[1],
        "options": row[2] if isinstance(row[2], list) else json.loads(row[2]),
        "chat_id": str(row[3]) if row[3] is not None else None,
        "message_id": row[4],
        "thread_id": row[5],
    }


def _load_collective_written_callback(token: str) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT a.id, a.current_position, a.telegram_user_id, a.current_message_id,
                          aq.question, aq.options, aq.written_answer
                   FROM collective_quiz_attempts a
                   JOIN collective_quiz_attempt_questions aq
                     ON aq.attempt_id = a.id AND aq.position = a.current_position
                   WHERE a.current_poll_id = %s AND a.status = 'started'
                     AND aq.q_type = 'written'""",
                (f"cqcb_{token}",),
            )
            row = c.fetchone()
    if not row:
        return None
    return {
        "attempt_id": row[0],
        "position": row[1],
        "user_id": row[2],
        "message_id": row[3],
        "question": row[4],
        "options": row[5] if isinstance(row[5], list) else json.loads(row[5]),
        "answer": row[6] or "",
    }


async def _telegram_call_with_retry(method, **kwargs):
    for attempt in range(3):
        try:
            return await method(**kwargs)
        except RetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(float(exc.retry_after) + 0.5)


def _collective_quiz_completion(attempt_id: int) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT a.quiz_id, a.quiz_title, a.correct_count, a.wrong_count, a.skipped_count,
                          a.question_count, a.telegram_user_id
                   FROM collective_quiz_attempts a
                   WHERE a.id = %s AND a.status = 'completed'""",
                (attempt_id,),
            )
            attempt = c.fetchone()
            if not attempt:
                return None
            c.execute(
                """WITH ranked AS (
                       SELECT telegram_user_id, correct_count, question_count,
                              ROW_NUMBER() OVER (
                                  PARTITION BY telegram_user_id
                                  ORDER BY correct_count::numeric / NULLIF(question_count, 0) DESC,
                                           started_at DESC, id DESC
                              ) AS attempt_rank
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s AND status = 'completed'
                   ),
                   best AS (
                       SELECT * FROM ranked WHERE attempt_rank = 1
                   )
                   SELECT
                       (SELECT COUNT(DISTINCT telegram_user_id) FROM collective_quiz_attempts WHERE quiz_id = %s),
                       (SELECT COUNT(*) FROM collective_quiz_attempts WHERE quiz_id = %s AND status = 'completed'),
                       (SELECT COUNT(*) FROM best),
                       (SELECT COUNT(*) FROM best WHERE correct_count = question_count),
                       (SELECT AVG(correct_count::float / NULLIF(question_count, 0)) FROM best)
                   """,
                (attempt[0], attempt[0], attempt[0]),
            )
            stats = c.fetchone()
    return {
        "quiz_id": attempt[0],
        "title": attempt[1],
        "correct": attempt[2],
        "wrong": attempt[3],
        "skipped": attempt[4],
        "total": attempt[5],
        "participants": stats[0],
        "attempts_completed": stats[1],
        "participants_completed": stats[2],
        "perfect_scores": stats[3],
        "average_best_score": stats[4] or 0,
        "user_id": attempt[6],
    }


async def _send_collective_quiz_question(
    bot,
    attempt_id: int,
    position: int,
    delay_before: bool = False,
):
    row = await run_in_threadpool(_load_collective_quiz_attempt_question, attempt_id, position)
    if not row:
        return
    claim_token = row[11] if len(row) > 11 else None
    (
        user_id, title, timer, delay_sec, question, options, correct_idx,
        explanation, q_type, written_answer, written_delivery_method,
    ) = row[:11]
    options = options if isinstance(options, list) else json.loads(options)
    if delay_before and delay_sec:
        await asyncio.sleep(delay_sec)
        # /stop (or deactivation, or a newer delivery) during the delay must
        # not still send the question.
        still_active = await run_in_threadpool(
            _collective_attempt_still_active, attempt_id, position, claim_token
        )
        if not still_active:
            return
    poll_message = None
    question_details_message = None
    try:
        if q_type == "written":
            poll_question, long_question_message = _written_poll_question(question, position + 1)
            poll_options = ["Yes, I solved it", "No, I did not"]
            answer_index = 0
            poll_description, long_answer_message = _written_poll_description(written_answer)
            if long_question_message:
                for chunk in _split_telegram_message(long_question_message):
                    question_details_message = await _telegram_call_with_retry(
                        bot.send_message,
                        chat_id=user_id,
                        text=chunk,
                    )
        else:
            poll_question = question or ""
            poll_options = [str(option) for option in options[:10]]
            has_long_options = any(len(option) > 100 for option in poll_options)
            if has_long_options:
                details = [
                    f"Question {position + 1}:\n{poll_question}",
                    "",
                    "Options:",
                    *[
                        f"{chr(ord('A') + index)}. {option}"
                        for index, option in enumerate(poll_options)
                    ],
                ]
                details_text = "\n".join(details)
                for chunk in _split_telegram_message(details_text):
                    question_details_message = await _telegram_call_with_retry(
                        bot.send_message,
                        chat_id=user_id,
                        text=chunk,
                    )
                poll_options = [chr(ord("A") + index) for index in range(len(poll_options))]
                poll_question = f"Question {position + 1}: choose an answer"
            elif len(poll_question) > 300:
                question_details_message = await _telegram_call_with_retry(
                    bot.send_message,
                    chat_id=user_id,
                    text=poll_question,
                )
                poll_question = f"Question {position + 1}: choose an answer"
            answer_index = correct_idx
        poll_kwargs = {
            "chat_id": user_id,
            "question": poll_question,
            "options": poll_options,
            "type": Poll.QUIZ,
            "correct_option_id": answer_index,
            "is_anonymous": False,
        }
        if q_type == "written" and poll_description:
            poll_kwargs["description"] = poll_description
            poll_kwargs["description_parse_mode"] = ParseMode.HTML
        if question_details_message and getattr(question_details_message, "message_id", None):
            poll_kwargs["reply_to_message_id"] = question_details_message.message_id
        if timer:
            poll_kwargs["open_period"] = timer
        if q_type != "written" and explanation:
            poll_kwargs["explanation"] = explanation[:200]
        poll_message = await _telegram_call_with_retry(bot.send_poll, **poll_kwargs)
        if claim_token:
            saved = await run_in_threadpool(
                _save_collective_quiz_poll,
                attempt_id,
                position,
                poll_message.poll.id,
                poll_message.message_id,
                timer or 0,
                claim_token,
            )
        else:
            saved = await run_in_threadpool(
                _save_collective_quiz_poll,
                attempt_id,
                position,
                poll_message.poll.id,
                poll_message.message_id,
                timer or 0,
            )
        if saved is False:
            # Attempt was stopped/superseded while sending; close the orphan
            # poll instead of tracking it.
            try:
                await bot.stop_poll(chat_id=user_id, message_id=poll_message.message_id)
            except Exception:
                logger.info("Superseded collective quiz poll was already closed")
            return
        if q_type == "written" and long_answer_message:
            # Auxiliary follow-up: the poll is already saved, so a failure
            # here must not fail the whole attempt.
            try:
                await _telegram_call_with_retry(
                    bot.send_message,
                    chat_id=user_id,
                    text=_format_written_answer_message(long_answer_message),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                logger.exception(
                    "Failed to send long written answer follow-up for attempt %s", attempt_id
                )
    except Exception:
        logger.exception("Failed to deliver collective quiz question %s for attempt %s", position, attempt_id)
        if poll_message:
            try:
                await bot.stop_poll(chat_id=user_id, message_id=poll_message.message_id)
            except Exception:
                logger.exception("Failed to close an untracked collective quiz poll")
        if claim_token:
            await run_in_threadpool(_mark_collective_quiz_attempt_failed, attempt_id, claim_token)
        else:
            await run_in_threadpool(_mark_collective_quiz_attempt_failed, attempt_id)
        try:
            await bot.send_message(
                chat_id=user_id,
                text="تعذّر إرسال السؤال التالي. حُفظت المحاولة؛ يمكنك بدء محاولة جديدة من رابط الاختبار.",
            )
        except Exception:
            logger.exception("Failed to notify participant about a collective quiz delivery failure")


async def _finish_collective_quiz(bot, attempt_id: int):
    result = await run_in_threadpool(_collective_quiz_completion, attempt_id)
    if not result:
        return
    percentage = round(result["correct"] * 100 / result["total"])
    average_percentage = round(result["average_best_score"] * 100, 1)
    message = (
        f"🏁 <b>اكتمل الاختبار: {html.escape(result['title'])}</b>\n\n"
        f"📊 <b>نتيجتك: {result['correct']} من {result['total']} ({percentage}٪)</b>\n"
        f"✅ الإجابات الصحيحة: <b>{result['correct']}</b>\n"
        f"❌ الإجابات غير الصحيحة: <b>{result['wrong']}</b>\n"
        f"⏭ الأسئلة التي لم تُجب عنها: <b>{result['skipped']}</b>\n\n"
        f"👥 عدد المشاركين: <b>{result['participants']}</b>\n"
        f"✅ المشاركون الذين أكملوا الاختبار: <b>{result['participants_completed']}</b> "
        f"({result['attempts_completed']} محاولة)\n"
        f"🏆 المشاركون الحاصلون على الدرجة الكاملة: <b>{result['perfect_scores']}</b>\n"
        f"📈 متوسط أفضل نتيجة: <b>{average_percentage}٪</b>\n\n"
        "شكراً لمشاركتك!"
    )
    try:
        await bot.send_message(chat_id=result["user_id"] if "user_id" in result else 0, text=message, parse_mode=ParseMode.HTML)
    except Exception:
        logger.exception("Failed to send collective quiz completion summary")


async def _handle_collective_quiz_poll(
    bot,
    poll_id: str,
    selected_option: Optional[int],
    callback_query=None,
    attempt_id: Optional[int] = None,
    expected_position: Optional[int] = None,
):
    advanced = await run_in_threadpool(
        _advance_collective_quiz_attempt,
        poll_id,
        selected_option,
        attempt_id,
        expected_position,
    )
    if not advanced:
        if callback_query:
            await callback_query.answer("هذا السؤال انتهى أو تمت الإجابة عنه.", show_alert=True)
        return False
    if advanced.get("deactivated"):
        if callback_query:
            await callback_query.answer("أُوقف هذا الاختبار من الإدارة.", show_alert=True)
        if advanced.get("message_id") and not poll_id.startswith("cqcb_"):
            try:
                await bot.stop_poll(chat_id=advanced["user_id"], message_id=advanced["message_id"])
            except Exception:
                logger.info("Deactivated quiz poll %s was already closed", poll_id)
        try:
            await bot.send_message(
                chat_id=advanced["user_id"],
                text="أُوقف هذا الاختبار من الإدارة، لذا انتهت محاولتك هنا. شكراً لمشاركتك!",
            )
        except Exception:
            logger.exception("Failed to notify participant about deactivated quiz")
        return True
    if callback_query:
        await callback_query.answer("تم تسجيل إجابتك.")
    if poll_id.startswith("cqcb_") and advanced["message_id"]:
        try:
            await bot.edit_message_reply_markup(
                chat_id=advanced["user_id"],
                message_id=advanced["message_id"],
                reply_markup=None,
            )
        except Exception:
            logger.info("Collective written question buttons were already removed")
    if selected_option is None and advanced["message_id"] and not poll_id.startswith("cqcb_"):
        try:
            await bot.stop_poll(chat_id=advanced["user_id"], message_id=advanced["message_id"])
        except Exception:
            logger.info("Collective quiz poll %s was already closed", poll_id)
    elif selected_option is not None and advanced["message_id"] and not poll_id.startswith("cqcb_"):
        try:
            await bot.stop_poll(chat_id=advanced["user_id"], message_id=advanced["message_id"])
        except Exception:
            logger.info("Collective quiz poll %s was already closed", poll_id)
    if advanced["is_complete"]:
        await _finish_collective_quiz(bot, advanced["attempt_id"])
    else:
        await _send_collective_quiz_question(
            bot,
            advanced["attempt_id"],
            advanced["position"],
            delay_before=True,
        )
    return True


def _split_telegram_message(text: str, max_length: int = 3900) -> List[str]:
    remaining = text
    chunks = []
    while len(remaining) > max_length:
        split_at = remaining.rfind("\n", 0, max_length)
        if split_at <= 0:
            split_at = max_length
        else:
            split_at += 1
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    if remaining:
        chunks.append(remaining)
    return chunks


def _get_expired_collective_quiz_questions(limit: int = 25) -> List[tuple]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, current_position, current_poll_id
                   FROM collective_quiz_attempts
                   WHERE status = 'started' AND current_poll_id IS NOT NULL
                     AND current_question_expires_at <= NOW()
                   ORDER BY current_question_expires_at, id
                   LIMIT %s""",
                (limit,),
            )
            return c.fetchall()


async def _process_expired_collective_quiz_questions(
    bot,
    expired: Optional[List[tuple]] = None,
) -> int:
    if expired is None:
        expired = await run_in_threadpool(_get_expired_collective_quiz_questions)
    for attempt_id, position, poll_id in expired:
        try:
            await _handle_collective_quiz_poll(
                bot,
                str(poll_id),
                None,
                attempt_id=attempt_id,
                expected_position=position,
            )
        except Exception:
            logger.exception(
                "Failed to advance expired collective quiz question %s for attempt %s",
                position,
                attempt_id,
            )
    return len(expired)


async def _collective_quiz_timeout_worker():
    while True:
        try:
            expired = await run_in_threadpool(_get_expired_collective_quiz_questions)
            if expired:
                bot_app = await _get_shared_bot_app()
                await _process_expired_collective_quiz_questions(
                    bot_app.bot,
                    expired,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Collective quiz timeout worker iteration failed")
        await asyncio.sleep(2)


async def _answer_written_callback(query, context, answer: str):
    answer = answer or "لم تُسجل إجابة مرجعية لهذا السؤال."
    if len(answer) <= 200:
        await query.answer(answer, show_alert=True)
        return

    await query.answer("الإجابة طويلة؛ جارٍ إرسالها لك في رسالة خاصة.", show_alert=True)
    try:
        for start in range(0, len(answer), 4000):
            await context.bot.send_message(
                chat_id=query.from_user.id,
                text=answer[start:start + 4000],
            )
    except Exception:
        logger.exception("Could not send long written answer privately to user %s", query.from_user.id)


def _online_exams_webapp_url(webapp_url: str = "") -> str:
    base = (webapp_url or _configured_base_url() or "").rstrip("/")
    if not base.startswith("https://"):
        return ""
    return f"{base}/?tab=exams&v=2026-12-19.3"


def build_bot_app(webapp_url: str = ""):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not configured.")
    application = Application.builder().token(BOT_TOKEN).build()

    async def _send_online_exams_invite(update: Update):
        msg = update.effective_message
        if not msg:
            return
        url = _online_exams_webapp_url(webapp_url)
        text = (
            "مرحبًا بك.\n\n"
            "يمكنك من هنا الدخول إلى <b>الاختبارات الإلكترونية</b> واختيار الاختبار المتاح، "
            "وبدء الحل مباشرة داخل التطبيق. نتمنى لك التوفيق."
        )
        keyboard = None
        if url:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "فتح الاختبارات الإلكترونية",
                    web_app=WebAppInfo(url=url),
                )
            ]])
        else:
            text += "\n\nرابط التطبيق غير مهيأ حالياً، حاول مرة أخرى بعد قليل."
        await msg.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=keyboard,
        )

    async def language_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        user = update.effective_user
        if not msg or not user:
            return
        current = _get_user_lang(user.id)
        new_lang = "ar" if current == "en" else "en"
        _set_user_lang(user.id, new_lang)
        _set_user_lang(msg.chat_id, new_lang)
        if new_lang == "ar":
            await msg.reply_text("تم التبديل إلى العربية. أرسل /language للعودة إلى الإنجليزية.")
        else:
            await msg.reply_text("Switched to English. Send /language to switch back to Arabic.")

    async def app_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await _send_online_exams_invite(update)

    async def written_answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not query:
            return
        if not query.data or not query.from_user:
            await query.answer("زر الإجابة غير صالح.", show_alert=True)
            return
        parts = query.data.split(":")
        try:
            if len(parts) != 5 or parts[0] != "wa":
                raise ValueError
            scope = parts[1]
            primary_id, secondary_id = int(parts[2]), int(parts[3])
            supplied_sig = parts[4]
        except (ValueError, TypeError):
            await query.answer("زر الإجابة غير صالح.", show_alert=True)
            return
        expected_sig = _written_answer_callback_signature(scope, primary_id, secondary_id)
        if not hmac.compare_digest(expected_sig, supplied_sig):
            await query.answer("تعذر التحقق من هذا الزر.", show_alert=True)
            return
        message = query.message
        if not message:
            await query.answer("تعذر تحديد رسالة السؤال.", show_alert=True)
            return
        try:
            if scope == "j":
                answer = await run_in_threadpool(
                    _get_publish_job_written_answer,
                    primary_id, secondary_id, message.chat_id, message.message_id,
                )
            elif scope == "c":
                if message.chat.type != "private":
                    answer = None
                else:
                    answer = await run_in_threadpool(
                        _get_collective_written_answer,
                        primary_id, secondary_id, query.from_user.id, message.message_id,
                    )
                    if message.chat_id != query.from_user.id:
                        answer = None
            else:
                answer = None
        except Exception:
            logger.exception("Failed to retrieve a written quiz answer")
            await query.answer("تعذر تحميل الإجابة الآن. حاول مرة أخرى.", show_alert=True)
            return
        if answer is None:
            await query.answer("الإجابة غير متاحة أو أن هذا السؤال لم يعد نشطاً.", show_alert=True)
            return
        await _answer_written_callback(query, context, answer)

    async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        # /start must ALWAYS reply. DB/catalog/profile failures degrade
        # to a plain welcome (with the Mini App button when possible)
        # instead of raising into PTB, which logs and swallows handler
        # exceptions, leaving the user with silence.
        try:
            await run_in_threadpool(_wait_for_db_init)
        except Exception:
            logger.exception("init_db failed during /start; continuing with fallback")
        start_payload = context.args[0] if context.args else ""
        if start_payload == "exams":
            await _send_online_exams_invite(update)
            return
        quiz_match = re.fullmatch(r"cq_([A-Za-z0-9_-]{10,50})", start_payload)
        if quiz_match:
            msg = update.effective_message
            if not msg:
                return
            try:
                quiz_info = await run_in_threadpool(_collective_quiz_start_info, quiz_match.group(1))
            except Exception:
                logger.exception("deep-link quiz lookup failed during /start")
                await msg.reply_text(
                    "تعذر تحميل هذا الاختبار مؤقتاً. حاول إرسال الرابط مرة أخرى بعد قليل.")
                return
            if not quiz_info or not quiz_info["is_active"] or quiz_info["question_count"] < 1:
                await msg.reply_text("هذا الاختبار غير متاح حالياً.")
                return
            if quiz_info["participant_selects_topics"]:
                try:
                    sections = await run_in_threadpool(_collective_quiz_sections, quiz_match.group(1))
                except Exception:
                    logger.exception("deep-link quiz sections failed during /start")
                    await msg.reply_text(
                        "تعذر تحميل هذا الاختبار مؤقتاً. حاول إرسال الرابط مرة أخرى بعد قليل.")
                    return
                if not sections:
                    await msg.reply_text("لا توجد عناوين أو أسئلة متاحة حالياً في هذا الاختبار.")
                    return
                await msg.reply_text(
                    f"🎯 <b>{html.escape(quiz_info['title'])}</b>\n\n"
                    f"اختر المحاضرة أو العنوان الذي تريد الاختبار عليه. يظهر عدد الأسئلة المتاحة بجانب كل عنوان، "
                    "وتُسجَّل نتيجة كل عنوان كاختبار مستقل. بعد اختيار العنوان ستحدد الوسوم التي تريد تضمينها:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_collective_title_keyboard(quiz_match.group(1), sections),
                )
                return
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "ابدأ الاختبار 🚀",
                    callback_data=f"cq:start:{quiz_match.group(1)}",
                )
            ]])
            await msg.reply_text(
                f"🎯 <b>دعوة إلى اختبار جماعي</b>\n\n"
                f"<b>{html.escape(quiz_info['title'])}</b>\n"
                f"عدد الأسئلة: <b>{quiz_info['question_count']}</b>\n\n"
                "يظهر السؤال التالي بعد إجابتك. إذا انتهى الوقت دون إجابة، يُسجَّل السؤال ضمن الأسئلة التي لم تُجب عنها، ثم ينتقل الاختبار إلى السؤال التالي. "
                "من دون مؤقت، يظل السؤال متاحاً حتى تجيب؛ أرسل /skip لتخطي سؤال دون إجابة، أو /stop لإنهاء الاختبار.\n"
                "أرسل /stop في أي وقت لإنهاء الاختبار؛ لن تصلك أسئلة أخرى بعد ذلك.\n\n"
                "هل أنت مستعد؟",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            return

        user = update.effective_user
        display_name = format_display_name({
            "first_name": getattr(user, "first_name", ""),
            "last_name": getattr(user, "last_name", ""),
            "username": getattr(user, "username", ""),
        })

        # Profile + catalog are independent: fetch in parallel instead
        # of paying two sequential remote-DB round-trips before replying.
        _profile_res, _catalog_res = await asyncio.gather(
            run_in_threadpool(get_actor_profile, user.id, display_name),
            run_in_threadpool(_collective_start_catalog),
            return_exceptions=True,
        )
        if isinstance(_profile_res, Exception):
            logger.exception("get_actor_profile failed during /start", exc_info=_profile_res)
            profile = None
        else:
            profile = _profile_res
        catalog_error = False
        if isinstance(_catalog_res, Exception):
            # A failed catalog query must never look like "no quizzes
            # exist" (2026-12-14: DB outage made /start claim the
            # catalog was empty). Retry once, then report a
            # temporary error instead of the empty state.
            logger.exception("start catalog failed during /start; retrying",
                             exc_info=_catalog_res)
            await asyncio.sleep(0.5)
            try:
                catalog = await run_in_threadpool(_collective_start_catalog)
            except Exception:
                logger.exception("start catalog retry failed during /start")
                catalog = {"enabled": False, "quizzes": []}
                catalog_error = True
        else:
            catalog = _catalog_res
        quiz_buttons = [
            [
                InlineKeyboardButton(
                    f"{str(quiz.get('title') or 'اختبار')[:45]} • {quiz.get('question_count', 0)} سؤال",
                    url=quiz["share_url"],
                )
            ]
            for quiz in catalog.get("quizzes", [])
            if isinstance(quiz.get("share_url"), str)
            and quiz["share_url"].startswith(("https://", "http://"))
        ]
        catalog = {"enabled": bool(catalog.get("enabled")),
                   "quizzes": quiz_buttons}
        if not profile:
            intro = "مرحبًا بك في الاختبارات الجماعية.\n\n"
            if catalog["quizzes"]:
                intro += "اختر الاختبار الذي تريد البدء به. ستختار المحاضرة والوسوم من داخل الاختبار:"
            elif catalog_error:
                intro += "تعذر تحميل قائمة الاختبارات مؤقتاً. حاول إرسال /start مرة أخرى بعد قليل."
            elif catalog["enabled"]:
                intro += "لا توجد اختبارات جماعية متاحة حالياً. حاول مرة أخرى لاحقاً."
            else:
                intro += "لا توجد اختبارات متاحة حالياً."
            await update.effective_message.reply_text(
                intro,
                reply_markup=InlineKeyboardMarkup(quiz_buttons) if quiz_buttons else None,
            )
            return

        url = webapp_url or _configured_base_url()
        keyboard = []
        if url and url.startswith("https://"):
            keyboard.append([InlineKeyboardButton(
                "فتح لوحة إدارة الاختبارات", web_app=WebAppInfo(url=url))])
        keyboard.extend(quiz_buttons)
        try:
            await update.effective_message.reply_text(
                f"مرحباً <b>{html.escape(display_name)}</b> ({html.escape(str(profile.get('tag') or 'مشرف'))}).\n"
                "اضغط على الزر لفتح لوحة الإدارة، أو اختر اختباراً جماعياً للبدء."
                + ("\nتعذر تحميل قائمة الاختبارات مؤقتاً، حاول /start مرة أخرى بعد قليل."
                   if catalog_error else ""),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
            )
        except Exception:
            logger.exception("rich /start reply failed; sending plain fallback")
            await update.effective_message.reply_text(
                f"مرحبًا {display_name}. مرحبًا بك في لوحة إدارة الاختبارات."
            )

    async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if not msg or not chat:
            return

        chat_title = (getattr(chat, "title", None) or "").strip()
        lines = []
        if chat.type in ("group", "supergroup", "channel"):
            lines.append(f"اسم المجموعة / القناة: <b>{html.escape(chat_title or 'بدون اسم')}</b>")
            lines.append(f"معرّف المجموعة / القناة (Chat ID): <code>{chat.id}</code>")
            topic_id = getattr(msg, "message_thread_id", None)
            if topic_id:
                lines.append(f"رقم الموضوع (Topic ID): <code>{topic_id}</code>")
            else:
                lines.append("رقم الموضوع (Topic ID): <i>لا يوجد؛ هذه رسالة عامة</i>")
        else:
            lines.append(f"معرّف المحادثة (Chat ID): <code>{chat.id}</code>")

        if user:
            lines.append(f"معرّف المستخدم (User ID): <code>{user.id}</code>")

        reply_kwargs = {
            "text": "\n".join(lines),
            "parse_mode": ParseMode.HTML,
        }
        if getattr(msg, "message_thread_id", None):
            reply_kwargs["message_thread_id"] = msg.message_thread_id

        await msg.reply_text(**reply_kwargs)

    async def job_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not query or not query.data:
            return
        parts = query.data.split(":")
        if len(parts) != 3 or parts[0] != "job":
            return

        action = parts[1]
        try:
            job_id = int(parts[2])
        except ValueError:
            await query.answer("معرّف العملية غير صالح.", show_alert=False)
            return

        snap = await run_in_threadpool(_read_job_snapshot, job_id)
        if not snap:
            await query.answer("عملية النشر غير موجودة.", show_alert=False)
            return

        caller_id = query.from_user.id if query.from_user else 0
        actor = await run_in_threadpool(get_actor_profile, caller_id)
        if not _can_control_publish_job(actor, snap, action):
            await query.answer("لا تملك صلاحية التحكم في عملية النشر هذه.", show_alert=True)
            return

        if action in ("pause", "resume", "cancel"):
            payload = None
            if action == "resume" and snap["status"] in ("paused", "running"):
                with _active_jobs_lock:
                    worker_active = job_id in _active_publish_jobs
                if not worker_active:
                    payload = await run_in_threadpool(_load_publish_job_payload, job_id)
                    if not payload:
                        await query.answer(
                            "تعذر استئناف هذه العملية القديمة بعد إعادة التشغيل؛ ألغها ثم أعد الإرسال.",
                            show_alert=True,
                        )
                        payload = False
            if payload is not False:
                ok, _status = await run_in_threadpool(
                    _transition_publish_job, job_id, action
                )
                if not ok:
                    await query.answer("لا يمكن تنفيذ الإجراء على عملية منتهية. 🔄", show_alert=True)
                elif action == "pause":
                    await query.answer("أُوقفت عملية النشر مؤقتاً. ⏸")
                elif action == "resume":
                    if payload:
                        _schedule_publish_job(job_id, payload)
                    await query.answer("استؤنف النشر. ▶️")
                else:
                    await query.answer("أُلغيت عملية النشر. ⏹")
        else:
            await query.answer("تم تحديث الحالة. 🔄")

        fresh = await run_in_threadpool(_read_job_snapshot, job_id) or snap
        card_text, card_kb = _format_live_job_card(
            job_id=fresh["id"],
            target_label=fresh["target_label"],
            quiz_title=fresh["quiz_title"],
            sent_count=fresh["sent_count"],
            failed_count=fresh["failed_count"],
            uncertain_count=fresh["uncertain_count"],
            total_count=fresh["total_count"],
            status=fresh["status"],
            shuffle_questions=fresh["shuffle_questions"],
            shuffle_options=fresh["shuffle_options"],
            is_anonymous=fresh["is_anonymous"],
            open_period=fresh["open_period"],
            delay_sec=fresh["delay_sec"],
            elapsed_sec=fresh["elapsed_sec"],
        )
        try:
            await query.edit_message_text(text=card_text, parse_mode=ParseMode.HTML, reply_markup=card_kb)
        except Exception:
            pass

    async def deliver_collective_attempt(query, context, attempt):
        timer_text = (
            "بدون مؤقت"
            if attempt["question_timer"] == 0
            else f"{attempt['question_timer']} ثانية لكل سؤال"
        )
        delay_text = (
            "بدون فاصل"
            if attempt["delay_sec"] == 0
            else f"{attempt['delay_sec']:g} ثانية بين الأسئلة"
        )
        if attempt["previous_poll_id"]:
            # Detach in DB first: a racing closed-poll update then finds no
            # current poll and cannot record a skip. If another resumer
            # already detached it, that resumer owns delivery.
            cleared = await run_in_threadpool(
                _clear_collective_current_poll,
                attempt["attempt_id"],
                str(attempt["previous_poll_id"]),
            )
            if not cleared:
                return
            if attempt["previous_message_id"]:
                try:
                    if str(attempt["previous_poll_id"]).startswith("cqcb_"):
                        await context.bot.edit_message_reply_markup(
                            chat_id=attempt["user_id"],
                            message_id=attempt["previous_message_id"],
                            reply_markup=None,
                        )
                    else:
                        await context.bot.stop_poll(
                            chat_id=attempt["user_id"],
                            message_id=attempt["previous_message_id"],
                        )
                except Exception:
                    logger.info("Previous participant question was already closed")
        try:
            await query.edit_message_text(
                "🚀 بدأ الاختبار! أجب عن كل سؤال للانتقال إلى السؤال التالي.\n"
                f"⏱️ {timer_text} • ⏳ {delay_text}\n"
                "إذا انتهى المؤقت دون إجابة، ينتقل الاختبار تلقائياً ويُسجّل السؤال كتخطٍّ. "
                "من دون مؤقت، أرسل /skip لتجاوز السؤال. أرسل /stop لإنهاء المحاولة."
            )
        except Exception:
            logger.exception("Failed to update the collective quiz selection message")
        await _send_collective_quiz_question(
            context.bot,
            attempt["attempt_id"],
            attempt["position"],
        )

    async def edit_collective_title_menu(query, token: str, title: str, sections, page: int = 0):
        page_count = max(1, (len(sections) + 9) // 10)
        safe_page = max(0, min(page, page_count - 1))
        try:
            await query.edit_message_text(
                f"🎯 <b>{html.escape(title)}</b>\n\n"
                f"اختر المحاضرة أو العنوان الذي تريد الاختبار عليه "
                f"({safe_page + 1}/{page_count}):",
                parse_mode=ParseMode.HTML,
                reply_markup=_collective_title_keyboard(token, sections, safe_page),
            )
        except Exception:
            logger.exception("Failed to update collective quiz title options")

    async def edit_collective_tag_menu(query, token: str, state: Dict[str, Any], page: int = 0):
        selected = set(state["selected_categories"])
        page_count = max(1, (len(state["categories"]) + 9) // 10)
        safe_page = max(0, min(page, page_count - 1))
        try:
            await query.edit_message_text(
                f"📘 <b>{html.escape(state['section_title'])}</b>\n\n"
                "فعّل الوسوم التي تريد تضمين أسئلتها. "
                "<b>ON</b> يعني أن الأسئلة ستدخل الاختبار، و<b>OFF</b> يستبعدها.\n"
                f"الوسوم المفعّلة: <b>{len(selected)} من {len(state['categories'])}</b> "
                f"• صفحة <b>{safe_page + 1}/{page_count}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=_collective_tag_keyboard(
                    token,
                    state["section_id"],
                    state,
                    safe_page,
                ),
            )
        except Exception:
            logger.exception("Failed to update collective quiz tag options")

    async def edit_collective_timing_menu(query, token: str, state: Dict[str, Any]):
        timer_text = "بدون مؤقت" if state["question_timer"] == 0 else f"{state['question_timer']} ثانية"
        delay_text = "بدون فاصل" if state["delay_sec"] == 0 else f"{state['delay_sec']:g} ثانية"
        try:
            await query.edit_message_text(
                f"⏱️ <b>إعدادات اختبار {html.escape(state['section_title'])}</b>\n\n"
                f"مدة السؤال: <b>{timer_text}</b>\n"
                f"الفاصل بين الأسئلة: <b>{delay_text}</b>\n\n"
                "اختر المدة والفاصل المناسبين، أو ابدأ بالقيم المحددة بعلامة ✅. "
                "عند انتهاء المؤقت ينتقل الاختبار تلقائياً؛ ومع خيار «بدون مؤقت» استخدم /skip لتجاوز سؤال.",
                parse_mode=ParseMode.HTML,
                reply_markup=_collective_timing_keyboard(token, state["section_id"], state),
            )
        except Exception:
            logger.exception("Failed to update collective quiz timing options")

    async def collective_quiz_start_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not query or not query.data or not query.from_user:
            return
        token = query.data.split(":", 2)[-1]
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,50}", token):
            await query.answer("رابط الاختبار غير صالح.", show_alert=True)
            return
        if (
            not query.message
            or query.message.chat.type != "private"
            or query.message.chat_id != query.from_user.id
        ):
            await query.answer("افتح رابط الاختبار في محادثة خاصة مع البوت.", show_alert=True)
            return
        quiz_info = await run_in_threadpool(_collective_quiz_start_info, token)
        if not quiz_info or not quiz_info["is_active"] or quiz_info["participant_selects_topics"]:
            await query.answer("هذا الاختبار غير متاح بهذه الطريقة. افتح رابط المشاركة من جديد.", show_alert=True)
            return
        await query.answer("جارٍ تجهيز السؤال الأول...")
        attempt = await run_in_threadpool(_create_collective_quiz_attempt, token, query.from_user)
        if not attempt:
            try:
                await query.edit_message_text("هذا الاختبار غير متاح حالياً أو أُوقف استقبال المشاركين فيه.")
            except Exception:
                logger.exception("Failed to update the quiz start message")
            return
        await deliver_collective_attempt(query, context, attempt)

    async def collective_quiz_selection_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        message = query.message if query else None
        user = query.from_user if query else None
        if not query or not query.data or not message or not user:
            if query:
                await query.answer("الاختيار غير صالح.", show_alert=True)
            return
        if message.chat.type != "private" or message.chat_id != user.id:
            await query.answer("افتح الاختبار في محادثتك الخاصة مع البوت.", show_alert=True)
            return

        parts = query.data.split(":")
        action = parts[1] if len(parts) > 1 and parts[0] == "cq" else ""
        if action not in {
            "title", "tag", "begin", "back", "titles_page", "tags_page",
            "timing", "timer", "delay",
        }:
            await query.answer("زر الاختيار غير صالح.", show_alert=True)
            return
        token = parts[2] if len(parts) > 2 else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,50}", token):
            await query.answer("رابط الاختبار غير صالح.", show_alert=True)
            return
        quiz_info = await run_in_threadpool(_collective_quiz_start_info, token)
        if not quiz_info or not quiz_info["is_active"] or not quiz_info["participant_selects_topics"]:
            await query.answer("هذا الاختبار لم يعد متاحاً لاختيار العناوين والوسوم.", show_alert=True)
            return

        try:
            if action in ("title", "titles_page"):
                page = int(parts[3]) if action == "titles_page" and len(parts) == 4 else 0
                if action == "title":
                    if len(parts) != 4:
                        raise ValueError
                    section_id = int(parts[3])
                    sections = await run_in_threadpool(_collective_quiz_sections, token)
                    if not any(section["id"] == section_id for section in sections):
                        await query.answer("هذا العنوان غير متاح في الاختبار.", show_alert=True)
                        return
                    state = await run_in_threadpool(
                        _set_collective_quiz_setup_section,
                        token,
                        user.id,
                        message.message_id,
                        section_id,
                    )
                    if not state:
                        await query.answer("لا توجد أسئلة متاحة تحت هذا العنوان.", show_alert=True)
                        return
                    await query.answer()
                    await edit_collective_tag_menu(query, token, state)
                    return

                if len(parts) != 4:
                    raise ValueError
                sections = await run_in_threadpool(_collective_quiz_sections, token)
                await query.answer()
                await edit_collective_title_menu(query, token, quiz_info["title"], sections, page)
                return

            if action in ("tag", "tags_page", "timing", "timer", "delay"):
                if action == "tag":
                    if len(parts) != 5:
                        raise ValueError
                    section_id, category_index = int(parts[3]), int(parts[4])
                    state = await run_in_threadpool(
                        _toggle_collective_quiz_setup_category,
                        token,
                        user.id,
                        message.message_id,
                        section_id,
                        category_index,
                    )
                    if not state:
                        await query.answer("انتهت صلاحية الاختيارات؛ افتح الرابط من جديد.", show_alert=True)
                        return
                    await query.answer("تم تحديث حالة الوسم.")
                    await edit_collective_tag_menu(query, token, state)
                    return

                if len(parts) != 5:
                    if action != "timing" or len(parts) != 4:
                        raise ValueError
                section_id = int(parts[3])
                state = await run_in_threadpool(
                    _collective_quiz_setup_state,
                    token,
                    user.id,
                    message.message_id,
                )
                if not state or state["section_id"] != section_id:
                    await query.answer("انتهت صلاحية الاختيارات؛ اختر العنوان من جديد.", show_alert=True)
                    return
                if action == "tags_page":
                    page = int(parts[4])
                    await query.answer()
                    await edit_collective_tag_menu(query, token, state, page)
                    return
                if action == "timing":
                    if not state["participant_configures_timing"]:
                        await query.answer("إعداد الوقت محدد من إدارة الاختبار.", show_alert=True)
                        return
                    await query.answer()
                    await edit_collective_timing_menu(query, token, state)
                    return
                if action in ("timer", "delay"):
                    if len(parts) != 5 or not state["participant_configures_timing"]:
                        await query.answer("إعداد الوقت غير متاح لهذا الاختبار.", show_alert=True)
                        return
                    state = await run_in_threadpool(
                        _update_collective_quiz_setup_timing,
                        token,
                        user.id,
                        message.message_id,
                        section_id,
                        action,
                        int(parts[4]),
                    )
                    if not state:
                        await query.answer("انتهت صلاحية إعدادات الوقت.", show_alert=True)
                        return
                    await query.answer("تم تحديث الإعداد.")
                    await edit_collective_timing_menu(query, token, state)
                    return

            if action == "back":
                if len(parts) != 3:
                    raise ValueError
                await run_in_threadpool(
                    _clear_collective_quiz_setup,
                    token,
                    user.id,
                    message.message_id,
                )
                sections = await run_in_threadpool(_collective_quiz_sections, token)
                await query.answer()
                await edit_collective_title_menu(query, token, quiz_info["title"], sections)
                return

            if action == "begin":
                if len(parts) != 4:
                    raise ValueError
                section_id = int(parts[3])
                state = await run_in_threadpool(
                    _collective_quiz_setup_state,
                    token,
                    user.id,
                    message.message_id,
                )
                if not state or state["section_id"] != section_id:
                    await query.answer("انتهت صلاحية الاختيارات؛ اختر العنوان من جديد.", show_alert=True)
                    return
                if not state["selected_categories"]:
                    await query.answer("فعّل وسمًا واحدًا على الأقل قبل البدء.", show_alert=True)
                    return
                attempt = await run_in_threadpool(
                    _create_collective_quiz_attempt,
                    token,
                    user,
                    message.message_id,
                )
                if not attempt:
                    await query.answer("لا توجد أسئلة متاحة بهذه الاختيارات.", show_alert=True)
                    await edit_collective_tag_menu(query, token, state)
                    return
                await query.answer("جارٍ تجهيز أسئلة الاختبار...")
                await deliver_collective_attempt(query, context, attempt)
                return
        except (ValueError, TypeError):
            await query.answer("بيانات الاختيار غير صالحة.", show_alert=True)
        except Exception:
            logger.exception("Failed to process a collective quiz selection callback")
            try:
                await query.answer("تعذر معالجة اختيارك الآن. حاول مرة أخرى.", show_alert=True)
            except Exception:
                logger.debug("Collective quiz callback was already acknowledged")


    async def stop_collective_quiz_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if not msg or not user or not chat:
            return
        if chat.type != "private":
            await msg.reply_text("أرسل /stop في محادثتك الخاصة مع البوت لإيقاف الاختبار.")
            return

        stopped = await run_in_threadpool(_stop_latest_collective_quiz_attempt, user.id)
        if not stopped:
            await msg.reply_text("لا توجد محاولة اختبار جارية لإيقافها.")
            return
        if stopped["message_id"]:
            try:
                if str(stopped["poll_id"] or "").startswith("cqcb_"):
                    await context.bot.edit_message_reply_markup(
                        chat_id=user.id,
                        message_id=stopped["message_id"],
                        reply_markup=None,
                    )
                else:
                    await context.bot.stop_poll(chat_id=user.id, message_id=stopped["message_id"])
            except Exception:
                logger.exception("Could not close the current poll after /stop")
        await msg.reply_text(
            f"تم إيقاف اختبار «{stopped['quiz_title']}». لن تُرسل أسئلة أخرى. "
            "إذا ظل الاستطلاع ظاهراً، تجاهله. "
            "يمكنك بدء محاولة جديدة من رابط الاختبار."
        )

    async def skip_collective_quiz_question_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if not msg or not user or not chat:
            return
        if chat.type != "private":
            await msg.reply_text("أرسل /skip في محادثتك الخاصة مع البوت لتخطي السؤال الحالي.")
            return
        poll_id = await run_in_threadpool(_latest_collective_quiz_poll, user.id)
        if not poll_id:
            await msg.reply_text("لا يوجد سؤال جماعي مفتوح لتخطيه.")
            return
        advanced = await _handle_collective_quiz_poll(context.bot, poll_id, None)
        if advanced:
            await msg.reply_text("تم تخطي السؤال والانتقال إلى السؤال التالي.")
        else:
            await msg.reply_text("انتهى السؤال بالفعل أو تعذر تخطيه.")

    async def collective_quiz_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
        answer = update.poll_answer
        if not answer or not answer.user:
            return
        is_publish_poll = await run_in_threadpool(
            _record_publish_job_poll_answer,
            answer.poll_id,
            answer.user,
            answer.option_ids,
        )
        if is_publish_poll or not answer.option_ids:
            return
        await _handle_collective_quiz_poll(
            context.bot,
            answer.poll_id,
            answer.option_ids[0],
        )

    async def collective_quiz_poll_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
        poll = update.poll
        if poll and poll.is_closed:
            await _handle_collective_quiz_poll(context.bot, poll.id, None)

    async def written_question_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not query:
            return
        match = re.fullmatch(
            r"wq:([bc]):([A-Za-z0-9_-]{20,50}):(solved|unsolved)",
            query.data or "",
        )
        if not match or not query.from_user or not query.message:
            await query.answer("زر غير صالح أو انتهت صلاحيته.", show_alert=True)
            return

        scope, token, action = match.groups()
        message = query.message
        if scope == "b":
            poll_id = f"wqcb_{token}"
            record = await run_in_threadpool(_load_publish_written_callback, poll_id)
            if (
                not record
                or record["chat_id"] != str(message.chat.id)
                or record["message_id"] != message.message_id
                or record["thread_id"] != getattr(message, "message_thread_id", None)
            ):
                await query.answer("هذا السؤال غير متاح أو أن الزر لم يعد صالحاً.", show_alert=True)
                return
            selected = 0 if action == "solved" else 1
            recorded = await run_in_threadpool(
                _record_publish_job_poll_answer,
                poll_id,
                query.from_user,
                [selected],
            )
            if not recorded:
                await query.answer("هذا السؤال غير متاح أو انتهت صلاحيته.", show_alert=True)
                return
            await query.answer("تم تسجيل تقييمك.")
            return

        record = await run_in_threadpool(_load_collective_written_callback, token)
        if (
            not record
            or message.chat.type != "private"
            or str(message.chat.id) != str(query.from_user.id)
            or int(record["user_id"]) != int(query.from_user.id)
            or record["message_id"] != message.message_id
        ):
            await query.answer("هذا السؤال غير متاح أو أن الزر لم يعد صالحاً.", show_alert=True)
            return
        selected = 0 if action == "solved" else 1
        await _handle_collective_quiz_poll(
            context.bot,
            f"cqcb_{token}",
            selected,
            callback_query=query,
        )

    async def handle_pdf_doc(update: Update, context: ContextTypes.DEFAULT_TYPE):
        doc = update.message.document if update.message else None
        if not doc:
            return
        fname = (doc.file_name or "").lower()
        mime = (doc.mime_type or "").lower()
        if not fname.endswith(".pdf") and "pdf" not in mime:
            return
        if doc.file_size and doc.file_size > _PDF_MAX_BYTES:
            await update.message.reply_text("حجم ملف PDF يتجاوز الحد المسموح به (25 ميجابايت).")
            return

        user = update.effective_user
        display_name = format_display_name({
            "first_name": getattr(user, "first_name", ""),
            "last_name": getattr(user, "last_name", ""),
            "username": getattr(user, "username", ""),
        })
        try:
            await run_in_threadpool(init_db)
            actor = await run_in_threadpool(get_actor_profile, user.id, display_name)
        except Exception:
            logger.exception("Failed to initialize PDF import")
            await update.message.reply_text("تعذّر استيراد الملف الآن. حاول مرة أخرى بعد قليل.")
            return
        if not actor or (actor["role"] != "owner" and not actor["can_create_bank"]):
            await update.message.reply_text("عذراً، لا تملك صلاحية استيراد بنوك الأسئلة من ملفات PDF.")
            return

        try:
            tg_file = await doc.get_file()
            pdf_bytes = bytes(await tg_file.download_as_bytearray())
        except Exception:
            logger.exception("Failed to download PDF sent to the bot")
            await update.message.reply_text("تعذّر تنزيل الملف من تيليجرام. حاول إرساله مرة أخرى.")
            return
        if len(pdf_bytes) > _PDF_MAX_BYTES:
            await update.message.reply_text("حجم ملف PDF يتجاوز الحد المسموح به (25 ميجابايت).")
            return

        def _import_pdf():
            parsed = extract_pdf_mcq_rows(pdf_bytes)
            base_name = os.path.splitext(doc.file_name or "بنك PDF")[0].strip() or "بنك PDF"
            saved = _insert_questions_into_bank(actor, parsed["csv_rows"], bank_name=base_name)
            write_audit_log(
                actor,
                "import_pdf_bot",
                f"استورد {parsed['total_extracted']} سؤال اختيار من متعدد من ملف PDF عبر البوت إلى «{saved['bank_name']}» (يحتاج إلى مراجعة: {parsed['needs_review_count']}، وأسئلة مقالية معزولة: {parsed['essay_count']}).",
            )
            return parsed, saved

        try:
            parsed, saved = await run_in_threadpool(_import_pdf)
            await update.message.reply_text(
                f"تم حفظ {parsed['total_extracted']} سؤال اختيار من متعدد في بنك «{saved['bank_name']}».\n"
                f"تم التحقق تلقائياً من: {parsed['verified_count']} | تحتاج إلى مراجعة: {parsed['needs_review_count']}\n"
                f"الأسئلة المقالية التي عُزلت عن الاستيراد: {parsed['essay_count']}"
            )
        except Exception:
            logger.exception("Failed to import questions from a PDF sent to the bot")
            await update.message.reply_text("تعذّر استخراج الأسئلة من الملف. تحقّق من سلامة ملف PDF ثم حاول مجدداً.")

    async def _bot_error_handler(update, context):
        # PTB swallows handler exceptions when no error handler is
        # registered: the webhook returned 200, dedupe consumed the
        # update, and the user saw silence (the /start bug). Log and
        # always try to tell the user something went wrong.
        logger.exception("Telegram handler failed", exc_info=context.error)
        try:
            if isinstance(update, Update) and update.callback_query:
                await update.callback_query.answer(
                    "حدث خطأ مؤقت. حاول مرة أخرى بعد قليل.", show_alert=True)
            elif isinstance(update, Update) and update.effective_message:
                await update.effective_message.reply_text(
                    "حدث خطأ مؤقت أثناء تنفيذ الأمر. حاول مرة أخرى بعد قليل، "
                    "أو أرسل /start للبدء من جديد.")
        except Exception:
            logger.exception("Failed to send bot error fallback reply")

    application.add_error_handler(_bot_error_handler)
    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("app", app_cmd))
    application.add_handler(CommandHandler("language", language_cmd))
    application.add_handler(CommandHandler("stop", stop_collective_quiz_cmd))
    application.add_handler(CommandHandler("skip", skip_collective_quiz_question_cmd))
    application.add_handler(CommandHandler("id", id_cmd))
    application.add_handler(CallbackQueryHandler(written_answer_callback, pattern=r"^wa:(j|c):\d+:\d+:[a-f0-9]{12}$"))
    application.add_handler(CallbackQueryHandler(job_callback, pattern=r"^job:(pause|resume|cancel|refresh):\d+$"))
    application.add_handler(CallbackQueryHandler(collective_quiz_start_callback, pattern=r"^cq:start:[A-Za-z0-9_-]{10,50}$"))
    application.add_handler(CallbackQueryHandler(
        collective_quiz_selection_callback,
        pattern=r"^cq:(title|tag|begin|back|titles_page|tags_page|timing|timer|delay):",
    ))
    application.add_handler(CallbackQueryHandler(written_question_callback, pattern=r"^wq:"))
    application.add_handler(PollAnswerHandler(collective_quiz_poll_answer))
    application.add_handler(PollHandler(collective_quiz_poll_update))
    application.add_handler(MessageHandler(filters.Document.PDF, handle_pdf_doc))
    return application


@app.post("/api/setup_webhook")
@app.post("/setup_webhook")
async def setup_webhook(
    request: Request,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    if actor.get("role") != "owner":
        raise HTTPException(status_code=403, detail="إعداد Webhook متاح للمالك فقط.")
    base_url = get_base_url(request)
    init_db()
    webhook_url = f"{base_url}/api/webhook"

    bot_app = build_bot_app(base_url)
    async with bot_app:
        await bot_app.bot.set_webhook(
            url=webhook_url,
            secret_token=_telegram_webhook_secret(BOT_TOKEN),
            allowed_updates=Update.ALL_TYPES,
        )
        await _publish_bot_commands(bot_app.bot)
        await bot_app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="إدارة الاختبارات", web_app=WebAppInfo(url=base_url))
        )
    return {
        "status": "ok",
        "message": "تم إعداد Webhook وقائمة أوامر البوت بنجاح.",
        "app_url": base_url,
        "webhook_url": webhook_url,
    }



async def _get_shared_bot_app(webapp_url: str = ""):
    global _shared_bot_app, _shared_bot_app_lock
    if _shared_bot_app is not None:
        return _shared_bot_app
    if _shared_bot_app_lock is None:
        _shared_bot_app_lock = asyncio.Lock()
    async with _shared_bot_app_lock:
        if _shared_bot_app is None:
            app = build_bot_app(webapp_url)
            await app.initialize()
            _shared_bot_app = app
    return _shared_bot_app


@app.post("/api/webhook")
@app.post("/webhook")
async def telegram_webhook(request: Request):
    provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not _is_valid_telegram_webhook_secret(provided_secret, BOT_TOKEN):
        raise HTTPException(status_code=403, detail="توقيع طلب تيليجرام غير صالح.")
    base_url = get_base_url(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    update_id = data.get("update_id") if isinstance(data, dict) else None
    claim = _claim_telegram_update(update_id) if update_id is not None else "new"
    if claim == "duplicate":
        return {"ok": True, "duplicate": True}
    if claim == "in_progress":
        # First attempt still running (or died mid-flight): ask
        # Telegram to retry instead of acking and losing the update.
        raise HTTPException(status_code=503, detail="Update is being processed; retry.")
    # Ack Telegram immediately and process in the background. Holding
    # the webhook open while a handler waits on a slow DB made Telegram
    # time out and retry with backoff, so replies arrived minutes late
    # and duplicates piled up. The dedupe claim is held until handling
    # finishes; the global error handler replies to the user on failure.
    async def _process():
        try:
            bot_app = await _get_shared_bot_app(base_url)
            update = Update.de_json(data, bot_app.bot)
            await bot_app.process_update(update)
        except Exception:
            logger.exception("Webhook update %s failed", update_id)
            if update_id is not None:
                _release_telegram_update(update_id)
            return
        if update_id is not None:
            _complete_telegram_update(update_id)

    task = asyncio.create_task(_process())
    _background_update_tasks.add(task)
    task.add_done_callback(_background_update_tasks.discard)
    return {"ok": True}


@app.get("/api/me")
@app.get("/me")
def get_me(x_telegram_init_data: str = Header(default="")):
    return verify_user(x_telegram_init_data)


def _system_diagnostic_info(request: Request) -> Dict[str, Any]:
    if os.environ.get("WEBSITE_SITE_NAME"):
        environment = "Azure App Service"
    elif os.environ.get("RENDER_EXTERNAL_URL"):
        environment = "Render"
    else:
        environment = "غير محدد"
    return {
        "app_url": get_base_url(request),
        "environment": environment,
        "python_version": platform.python_version(),
        "uptime_seconds": int(time.monotonic() - _APP_STARTED_AT),
    }


def _run_database_diagnostic() -> Dict[str, str]:
    try:
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT current_database(), current_setting('server_version')")
                database_name, server_version = c.fetchone()
        return {
            "name": "اتصال قاعدة البيانات",
            "status": "passed",
            "message": f"الاتصال يعمل ({database_name} • PostgreSQL {server_version}).",
        }
    except Exception:
        logger.exception("System diagnostic database check failed")
        return {
            "name": "اتصال قاعدة البيانات",
            "status": "failed",
            "message": "تعذر الاتصال بقاعدة البيانات أو تنفيذ الاستعلام.",
        }


async def _run_telegram_diagnostics(webhook_url: str) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    if not BOT_TOKEN:
        return [
            {"name": "اتصال Telegram", "status": "failed", "message": "BOT_TOKEN غير مضبوط."},
            {"name": "Webhook", "status": "warning", "message": "تم تخطي الفحص لعدم ضبط BOT_TOKEN."},
        ]

    try:
        bot_app = build_bot_app()
        async with bot_app:
            bot_info = await bot_app.bot.get_me()
            username = f" (@{bot_info.username})" if bot_info.username else ""
            checks.append({
                "name": "اتصال Telegram",
                "status": "passed",
                "message": f"الاتصال يعمل{username}.",
            })
            try:
                webhook_info = await bot_app.bot.get_webhook_info()
                webhook_matches = webhook_info.url.rstrip("/") == webhook_url.rstrip("/")
                has_delivery_error = bool(webhook_info.last_error_message)
                if webhook_matches and not has_delivery_error:
                    webhook_status = "passed"
                    webhook_message = "Webhook مضبوط ويطابق عنوان التطبيق."
                else:
                    webhook_status = "warning"
                    if not webhook_info.url:
                        webhook_message = "لا يوجد Webhook مسجل؛ شغّل إعداد Webhook."
                    elif not webhook_matches:
                        webhook_message = "عنوان Webhook المسجل لا يطابق عنوان التطبيق."
                    else:
                        webhook_message = "Telegram أبلغ عن مشكلة في آخر عملية تسليم."
                webhook_message += f" التحديثات المعلقة: {webhook_info.pending_update_count}."
                checks.append({
                    "name": "إعداد Webhook",
                    "status": webhook_status,
                    "message": webhook_message,
                })
            except Exception:
                logger.exception("System diagnostic webhook check failed")
                checks.append({
                    "name": "إعداد Webhook",
                    "status": "failed",
                    "message": "تعذر قراءة حالة Webhook من Telegram.",
                })
    except Exception:
        logger.exception("System diagnostic Telegram connection check failed")
        checks.extend([
            {
                "name": "اتصال Telegram",
                "status": "failed",
                "message": "تعذر الاتصال بواجهة Telegram؛ تحقق من BOT_TOKEN واتصال الشبكة.",
            },
            {
                "name": "إعداد Webhook",
                "status": "warning",
                "message": "تم تخطي فحص Webhook لتعذر الاتصال بواجهة Telegram.",
            },
        ])
    return checks


def _diagnostic_status(checks: List[Dict[str, str]]) -> str:
    if any(check["status"] == "failed" for check in checks):
        return "failed"
    if any(check["status"] == "warning" for check in checks):
        return "warning"
    return "passed"


def _read_recent_diagnostic_runs(limit: int = 10) -> List[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, status, results, created_at
                   FROM system_diagnostic_runs
                   ORDER BY id DESC LIMIT %s""",
                (limit,),
            )
            rows = c.fetchall()
    return [
        {
            "id": row[0],
            "status": row[1],
            "checks": row[2] if isinstance(row[2], list) else json.loads(row[2] or "[]"),
            "created_at": row[3].isoformat() if row[3] else None,
        }
        for row in rows
    ]



# ---- Project test results for Diagnostics -------------------------------
# The repo's real unittest suite result, embedded at ship time in
# api/test_results.json so opening Diagnostics never runs the suite.
# "Run tests now" re-runs it on demand in a background thread
# (single-flight, hard timeout) and caches the fresh result in memory.
_TEST_RESULTS_CACHE: Dict[str, Any] = {}
_TEST_RUN_LOCK = threading.Lock()
_TEST_RUN_STATE: Dict[str, Any] = {"running": False}


def _load_embedded_test_results() -> Dict[str, Any]:
    if _TEST_RESULTS_CACHE:
        return dict(_TEST_RESULTS_CACHE)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_results.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("total"):
            return data
    except Exception:
        pass
    return {"total": 0, "passed": 0, "failed": 0, "errors": 0,
            "failed_tests": [], "ran_at": None, "duration_seconds": None,
            "source": "embedded"}


def _run_project_tests() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=root, capture_output=True, text=True, timeout=600)
        out = (proc.stderr or "") + (proc.stdout or "")
        total_match = re.search(r"Ran (\d+) tests", out)
        total = int(total_match.group(1)) if total_match else 0
        failed_names = re.findall(r"^(?:FAIL|ERROR): (\S+)", out, re.M)
        failures = len(re.findall(r"^FAIL: ", out, re.M))
        errors = len(re.findall(r"^ERROR: ", out, re.M))
        _TEST_RESULTS_CACHE.clear()
        _TEST_RESULTS_CACHE.update({
            "total": total,
            "passed": max(0, total - failures - errors),
            "failed": failures,
            "errors": errors,
            "failed_tests": failed_names[:50],
            "ran_at": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": round(time.monotonic() - started, 1),
            "source": "on_demand",
        })
    except Exception as exc:  # timeout or spawn failure: show it, never hide
        _TEST_RESULTS_CACHE.clear()
        _TEST_RESULTS_CACHE.update({
            "total": 0, "passed": 0, "failed": 0, "errors": 1,
            "failed_tests": [f"test run failed: {exc}"],
            "ran_at": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": round(time.monotonic() - started, 1),
            "source": "on_demand",
        })
    finally:
        _TEST_RUN_STATE["running"] = False


def _project_test_results() -> Dict[str, Any]:
    data = _load_embedded_test_results()
    data["running"] = bool(_TEST_RUN_STATE.get("running"))
    return data

@app.get("/api/system/diagnostics")
def get_system_diagnostics(
    request: Request,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_view_diagnostics", "مركز الفحوصات متاح للمالك والمشرفين المخولين بهذه الصلاحية.")
    return {
        "system_info": _system_diagnostic_info(request),
        "history": _read_recent_diagnostic_runs(),
        "tests": _project_test_results(),
    }


@app.post("/api/system/diagnostics/run")
async def run_system_diagnostics(
    request: Request,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_view_diagnostics", "مركز الفحوصات متاح للمالك والمشرفين المخولين بهذه الصلاحية.")

    base_url = get_base_url(request)
    checks = [
        {
            "name": "إعدادات التشغيل",
            "status": "passed" if BOT_TOKEN and DATABASE_URL else "failed",
            "message": (
                "BOT_TOKEN و DATABASE_URL مضبوطين."
                if BOT_TOKEN and DATABASE_URL
                else "تأكد من ضبط BOT_TOKEN و DATABASE_URL في بيئة التشغيل."
            ),
        },
        _run_database_diagnostic(),
    ]
    checks.extend(await _run_telegram_diagnostics(f"{base_url}/api/webhook"))
    checks.append({
        "name": "عنوان التطبيق",
        "status": "passed" if base_url.startswith("https://") and urllib.parse.urlparse(base_url).netloc else "warning",
        "message": f"العنوان الحالي: {base_url}",
    })
    overall_status = _diagnostic_status(checks)

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO system_diagnostic_runs (actor_id, status, results)
                   VALUES (%s, %s, %s::jsonb) RETURNING id, created_at""",
                (actor["user_id"], overall_status, json.dumps(checks, ensure_ascii=False)),
            )
            run_id, created_at = c.fetchone()
            c.execute(
                "DELETE FROM system_diagnostic_runs WHERE created_at < NOW() - INTERVAL '90 days'"
            )
        conn.commit()

    run = {
        "id": run_id,
        "status": overall_status,
        "checks": checks,
        "created_at": created_at.isoformat() if created_at else None,
    }
    return {
        "system_info": _system_diagnostic_info(request),
        "run": run,
        "history": _read_recent_diagnostic_runs(),
        "tests": _project_test_results(),
    }


@app.post("/api/system/diagnostics/tests/run")
def run_project_tests(
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_view_diagnostics", "مركز الفحوصات متاح للمالك والمشرفين المخولين بهذه الصلاحية.")
    if _TEST_RUN_LOCK.acquire(blocking=False):
        def _target():
            try:
                _run_project_tests()
            finally:
                _TEST_RUN_LOCK.release()
        _TEST_RUN_STATE["running"] = True
        threading.Thread(target=_target, daemon=True).start()
    return {"tests": _project_test_results()}


@app.get("/api/banks")
@app.get("/banks")
def get_banks(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("""
                SELECT b.id, b.name, b.owner_id, COALESCE(b.owner_name, 'المالك'),
                       COUNT(q.id) FILTER (WHERE COALESCE(q.q_type, 'mcq') <> 'title')::int AS q_count,
                       COUNT(q.id) FILTER (WHERE COALESCE(q.q_type, 'mcq') = 'mcq')::int AS mcq_count,
                       COUNT(q.id) FILTER (WHERE COALESCE(q.q_type, 'mcq') = 'written')::int AS written_count,
                       COUNT(q.id) FILTER (WHERE COALESCE(q.q_type, 'mcq') = 'title')::int AS title_count
                FROM banks b
                LEFT JOIN questions q ON q.bank_id = b.id
                GROUP BY b.id, b.name, b.owner_id, b.owner_name
                ORDER BY b.id DESC
            """)
            rows = c.fetchall()

    result = []
    for r in rows:
        b_owner_id = r[2]
        can_edit = (
            actor["role"] == "owner"
            or (
                b_owner_id is not None
                and (
                    int(b_owner_id) == int(actor["user_id"])
                    or actor["can_edit_others_banks"]
                )
            )
        )
        can_del = actor["role"] == "owner" or (can_edit and actor["can_delete"])
        result.append({
            "id": r[0],
            "name": r[1],
            "owner_id": b_owner_id,
            "owner_name": r[3],
            "count": r[4],
            "mcq_count": r[5],
            "written_count": r[6],
            "title_count": r[7],
            "can_edit": can_edit,
            "can_delete": can_del,
        })
    return result


@app.post("/api/banks")
@app.post("/banks")
def create_bank(req: BankRenameReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_create_bank", "لا تملك صلاحية إنشاء بنوك أسئلة جديدة.")
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم البنك.")

    actor_label = f"{actor['name']} ({actor['tag']})" if actor["role"] == "admin" else "المالك"
    with PooledConn() as conn:
        try:
            with conn.cursor() as c:
                c.execute(
                    "INSERT INTO banks (name, owner_id, owner_name) VALUES (%s, %s, %s) RETURNING id",
                    (name, actor["user_id"], actor_label),
                )
                bank_id = c.fetchone()[0]
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            raise HTTPException(status_code=400, detail="يوجد بنك مسجل بهذا الاسم مسبقاً.")

    write_audit_log(actor, "create_bank", f"أنشأ بنك الأسئلة «{name}».")
    return {"id": bank_id, "name": name}


@app.put("/api/banks/{bank_id}")
@app.put("/banks/{bank_id}")
def rename_bank(bank_id: int, req: BankRenameReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="البنك غير موجود.")
    require_bank_edit_access(actor, bank)

    new_name = req.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="الاسم الجديد لا يمكن أن يكون فارغاً.")

    old_name = bank["name"]
    with PooledConn() as conn:
        try:
            with conn.cursor() as c:
                c.execute("UPDATE banks SET name = %s WHERE id = %s", (new_name, bank_id))
                if getattr(c, "rowcount", 1) != 1:
                    raise HTTPException(status_code=404, detail="البنك غير موجود.")
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            raise HTTPException(status_code=409, detail="يوجد بنك مسجل بهذا الاسم مسبقاً.")

    write_audit_log(actor, "rename_bank", f"غيّر اسم البنك من «{old_name}» إلى «{new_name}».")
    return {"status": "ok"}


@app.delete("/api/banks/{bank_id}")
@app.delete("/banks/{bank_id}")
def delete_bank(bank_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_delete", "لا تملك صلاحية الحذف.")
    cleanup_old_logs()
    # One transaction: lock bank row, snapshot, write undo audit payload,
    # delete. Any failure rolls everything back (no bank-gone-no-undo), and
    # the row lock prevents a concurrent insert being cascade-deleted
    # outside the snapshot (insert paths lock the bank row too).
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT id, name, owner_id, owner_name FROM banks WHERE id = %s FOR UPDATE",
                (bank_id,),
            )
            bank_row = c.fetchone()
            if not bank_row:
                raise HTTPException(status_code=404, detail="البنك غير موجود.")
            bank = {
                "id": bank_row[0], "name": bank_row[1],
                "owner_id": bank_row[2], "owner_name": bank_row[3] or "المالك",
            }
            require_bank_edit_access(actor, bank)
            c.execute(
                """SELECT question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                          COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                   FROM questions WHERE bank_id = %s ORDER BY position ASC, id ASC""",
                (bank_id,),
            )
            snapshot_questions = []
            for r in c.fetchall():
                snapshot_questions.append({
                    "question": r[0],
                    "options": unpack_row_options((r[1], r[2], r[3], r[4], r[5])),
                    "opt1": r[1], "opt2": r[2], "opt3": r[3], "opt4": r[4],
                    "correct_idx": r[6], "explanation": r[7] or "",
                    "q_type": r[8], "category": r[9], "written_answer": r[10],
                })
            snapshot_payload = {
                "undo_kind": "restore_bank",
                "bank_name": bank["name"],
                "owner_id": bank["owner_id"],
                "owner_name": bank["owner_name"],
                "questions": snapshot_questions,
            }
            c.execute(
                """INSERT INTO audit_logs
                   (actor_id, actor_name, actor_role, actor_tag, action_type, description, payload, undone)
                   VALUES (%s, %s, %s, %s, 'delete_bank', %s, %s::jsonb, FALSE)""",
                (
                    actor.get("user_id"), actor.get("name", "مستخدم"),
                    actor.get("role", "admin"), actor.get("tag", "مشرف"),
                    f"حذف بنك الأسئلة «{bank['name']}» ({len(snapshot_questions)} عنصر).",
                    json.dumps(snapshot_payload, ensure_ascii=False),
                ),
            )
            c.execute("DELETE FROM banks WHERE id = %s", (bank_id,))
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=404, detail="البنك غير موجود.")
        conn.commit()
    return {"status": "ok"}


@app.post("/api/export_csv")
@app.post("/export_csv")
async def export_questions_csv(
    req: ExportCsvReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(req.bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="البنك غير موجود.")
    require_bank_edit_access(actor, bank)

    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            if req.question_ids:
                c.execute(
                    """SELECT id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                              COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                       FROM questions WHERE bank_id = %s AND id = ANY(%s)""",
                    (req.bank_id, req.question_ids),
                )
                q_map = {r[0]: r for r in c.fetchall()}
                rows = [q_map[qid] for qid in req.question_ids if qid in q_map]
            else:
                c.execute(
                    """SELECT id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                              COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                       FROM questions WHERE bank_id = %s ORDER BY position ASC, id ASC""",
                    (req.bank_id,),
                )
                rows = c.fetchall()

    if not rows:
        raise HTTPException(status_code=400, detail="لا توجد عناصر محددة للتصدير.")

    unpacked_rows = []
    max_opts_count = 5
    for r in rows:
        _, q_text, o1, o2, o3, o4, opts_json, c_idx, expl, q_type, category, written_ans = r
        q_type = (q_type or "mcq").strip().lower()
        if q_type == "title":
            unpacked_rows.append((q_text or "", [], "", expl or "", "title", category or ""))
            continue
        if q_type == "written":
            unpacked_rows.append((q_text or "", [], written_ans or "", expl or "", "written", category or ""))
            continue

        opts = unpack_row_options((o1, o2, o3, o4, opts_json))
        max_opts_count = max(max_opts_count, len(opts))
        ans_text = opts[c_idx] if isinstance(c_idx, int) and 0 <= c_idx < len(opts) else ""
        unpacked_rows.append((q_text or "", opts, ans_text, expl or "", "mcq", category or ""))

    buf = io.StringIO()
    writer = csv.writer(buf)
    opt_headers = [f"الخيار {i + 1}" for i in range(max_opts_count)]
    header = ["السؤال"] + opt_headers + ["الإجابة الصحيحة نصًا", "شرح (اختياري)", "النوع", "التصنيف"]
    writer.writerow([_csv_safe_cell(cell) for cell in header])

    for q_text, opts, ans_text, expl, q_type, category in unpacked_rows:
        padded_opts = list(opts)
        while len(padded_opts) < max_opts_count:
            padded_opts.append("")
        writer.writerow([_csv_safe_cell(cell) for cell in [q_text, *padded_opts[:max_opts_count], ans_text, expl, q_type, category]])

    csv_bytes = buf.getvalue().encode("utf-8-sig")
    safe_slug = re.sub(r"[^\w\u0600-\u06FF-]+", "_", bank["name"]).strip("_") or "bank_questions"
    filename = f"{safe_slug}.csv"

    bot_app = build_bot_app()
    async with bot_app:
        try:
            await bot_app.bot.send_document(
                chat_id=actor["user_id"],
                document=io.BytesIO(csv_bytes),
                filename=filename,
                caption=f"ملف CSV للبنك «{bank['name']}» ({len(rows)} عنصر).",
            )
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"تعذر إرسال ملف CSV إلى محادثتك الخاصة: تأكد من بدء محادثة مع البوت أولاً. ({e})",
            )

    write_audit_log(
        actor,
        "export_csv",
        f"صدّر {len(rows)} عنصر كملف CSV إلى الخاص من بنك «{bank['name']}».",
    )
    return {"status": "ok", "exported_count": len(rows), "filename": filename}


@app.post("/api/export_pdf_pair")
@app.post("/export_pdf_pair")
async def export_bank_pdf_pair(
    req: ExportPdfReq,
    background_tasks: BackgroundTasks,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(req.bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="البنك غير موجود.")
    require_bank_edit_access(actor, bank)

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """DELETE FROM pdf_export_jobs
                   WHERE created_at < NOW() - INTERVAL '30 days'
                     AND status IN ('completed', 'failed', 'cancelled')"""
            )
            job_payload = {
                "request": req.model_dump() if hasattr(req, "model_dump") else dict(req),
                "actor": {k: actor.get(k) for k in ("user_id", "name", "tag", "role")},
                "bank": {"id": bank["id"], "name": bank["name"]},
            }
            c.execute(
                """INSERT INTO pdf_export_jobs (actor_id, status, stage, progress, message, job_payload)
                   VALUES (%s, 'queued', 'queued', 0, %s, %s::jsonb)
                   RETURNING id""",
                (actor["user_id"], "تم بدء طلب التصدير.", json.dumps(job_payload, ensure_ascii=False)),
            )
            job_id = c.fetchone()[0]
        conn.commit()

    background_tasks.add_task(_execute_pdf_export_job, job_id, req, actor, bank)
    return {"job_id": job_id, "status": "queued"}


def _update_pdf_export_job(
    job_id: int,
    status: str,
    stage: str,
    progress: int,
    message: str,
    exported_count: int = 0,
    error_message: str = "",
    solved_sent: bool = False,
    unsolved_sent: bool = False,
):
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE pdf_export_jobs
                   SET status = %s, stage = %s, progress = %s, message = %s,
                       exported_count = %s, error_message = %s, updated_at = NOW(),
                       heartbeat_at = NOW(),
                       solved_sent = solved_sent OR %s,
                       unsolved_sent = unsolved_sent OR %s,
                       completed_at = CASE WHEN %s IN ('completed', 'failed') THEN NOW() ELSE completed_at END
                   WHERE id = %s
                     AND (status NOT IN ('completed', 'failed', 'cancelled') OR status = %s)""",
                (
                    status, stage, progress, message, exported_count, error_message,
                    bool(solved_sent), bool(unsolved_sent), status, job_id, status,
                ),
            )
        conn.commit()


def _claim_pdf_export_job(job_id: int):
    """Claim a PDF export job for this worker; returns (claimed, solved_sent, unsolved_sent)."""
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE pdf_export_jobs
                   SET worker_id = %s, heartbeat_at = NOW(), status = 'running'
                   WHERE id = %s AND status IN ('queued', 'running', 'failed')
                     AND (worker_id IS NULL OR worker_id = %s OR heartbeat_at IS NULL
                          OR heartbeat_at < NOW() - INTERVAL '180 seconds')
                   RETURNING solved_sent, unsolved_sent""",
                (_WORKER_ID, job_id, _WORKER_ID),
            )
            fetchone = getattr(c, "fetchone", None)
            row = fetchone() if fetchone else None
            claimed = getattr(c, "rowcount", 1) == 1
        conn.commit()
    if not claimed:
        return False, False, False
    if row:
        return True, bool(row[0]), bool(row[1])
    return True, False, False


async def _execute_pdf_export_job(
    job_id: int,
    req: ExportPdfReq,
    actor: Dict[str, Any],
    bank: Dict[str, Any],
):
    progress = 0
    exported_count = 0
    with _active_jobs_lock:
        if job_id in _active_pdf_jobs:
            return
        _active_pdf_jobs.add(job_id)
    try:
        claimed, solved_sent, unsolved_sent = await run_in_threadpool(
            _claim_pdf_export_job, job_id
        )
        if not claimed:
            return
        progress = 5
        _update_pdf_export_job(
            job_id, "running", "loading", progress, "جارٍ تحميل أسئلة البنك..."
        )
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute(
                    """SELECT id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                              COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                       FROM questions WHERE bank_id = %s ORDER BY position ASC, id ASC""",
                    (req.bank_id,),
                )
                all_rows = c.fetchall()

        if not all_rows:
            raise HTTPException(status_code=400, detail="البنك لا يحتوي على عناصر.")

        q_dict: Dict[int, Dict[str, Any]] = {}
        default_order: List[int] = []
        for r in all_rows:
            qid = r[0]
            default_order.append(qid)
            q_type = (r[9] or "mcq").strip().lower()
            opts = unpack_row_options((r[2], r[3], r[4], r[5], r[6])) if q_type == "mcq" else []
            c_idx = r[7] if isinstance(r[7], int) and 0 <= r[7] < len(opts) else 0
            q_dict[qid] = {
                "id": qid,
                "question": r[1],
                "options": opts,
                "opt1": opts[0] if len(opts) > 0 else "-",
                "opt2": opts[1] if len(opts) > 1 else "-",
                "opt3": opts[2] if len(opts) > 2 else "-",
                "opt4": opts[3] if len(opts) > 3 else "-",
                "correct_idx": c_idx,
                "explanation": r[8] or "",
                "q_type": q_type,
                "category": (r[10] or "").strip(),
                "written_answer": (r[11] or "").strip(),
            }

        selected_set = set(req.question_ids) if req.question_ids is not None else set(default_order)
        order_seq = req.ordered_question_ids if req.ordered_question_ids else default_order
        seen = set()
        final_ids: List[int] = []
        for qid in order_seq:
            if qid in q_dict and qid in selected_set and qid not in seen:
                seen.add(qid)
                final_ids.append(qid)
        for qid in default_order:
            if qid in selected_set and qid not in seen:
                seen.add(qid)
                final_ids.append(qid)

        cfg = dict(req.settings or {})
        cfg.setdefault("lang", getattr(req, "lang", "en") or "en")
        type_filter = str(cfg.get("question_type_filter") or "all").strip().lower()
        selected_categories = cfg.get("selected_categories")
        cat_filter_set = (
            set(str(c).strip() for c in selected_categories)
            if isinstance(selected_categories, list) and len(selected_categories) > 0
            else None
        )
        include_titles = bool(cfg.get("include_titles", True))

        filtered_items: List[Dict[str, Any]] = []
        for qid in final_ids:
            item = q_dict[qid]
            q_type = item["q_type"]
            if q_type == "title":
                if include_titles:
                    filtered_items.append(item)
                continue
            if type_filter in ("mcq", "written") and q_type != type_filter:
                continue
            if cat_filter_set is not None and item["category"] not in cat_filter_set:
                continue
            filtered_items.append(item)

        cleaned_items: List[Dict[str, Any]] = []
        for idx, item in enumerate(filtered_items):
            if item["q_type"] == "title":
                # Keep every title that precedes a question, including runs
                # of adjacent titles; only trailing titles with no question
                # after them are dropped.
                has_question_after = any(
                    next_item["q_type"] != "title"
                    for next_item in filtered_items[idx + 1:]
                )
                if has_question_after:
                    cleaned_items.append(item)
            else:
                cleaned_items.append(item)

        exported_count = sum(1 for item in cleaned_items if item["q_type"] != "title")
        if exported_count == 0:
            raise HTTPException(
                status_code=400,
                detail="لا توجد أسئلة مطابقة للفلاتر المختارة لتصدير PDF.",
            )

        if req.shuffle_questions:
            shuffled_questions = [item for item in cleaned_items if item["q_type"] != "title"]
            random.shuffle(shuffled_questions)
            cleaned_items = shuffled_questions

        include_unsolved = bool(getattr(req, "include_unsolved_copy", True))
        unsolved_bytes = None
        if include_unsolved and not unsolved_sent:
            progress = 18
            _update_pdf_export_job(job_id, "running", "building_unsolved",
                progress, "جارٍ إنشاء النسخة غير المحلولة...", exported_count)
            unsolved_bytes = await run_in_threadpool(
                _build_pdf_guarded, actor["user_id"],
                bank["name"], cleaned_items, False, cfg)
        progress = 48
        _update_pdf_export_job(job_id, "running", "building_solved",
            progress, "جارٍ إنشاء ملف PDF...", exported_count)
        solved_bytes = None
        if not solved_sent:
            solved_bytes = await run_in_threadpool(
                _build_pdf_guarded, actor["user_id"],
                bank["name"], cleaned_items, True, cfg,
            )

        safe_slug = re.sub(r"[^\w\u0600-\u06FF-]+", "_", bank["name"]).strip("_") or "bank_questions"
        unsolved_name = f"{safe_slug}_Unsolved.pdf"
        solved_name = f"{safe_slug}_Solved.pdf"
        bot_app = build_bot_app()
        async with bot_app:
            progress = 72
            _update_pdf_export_job(
                job_id,
                "running",
                "sending_solved",
                progress,
                "اكتمل إنشاء الملف؛ جارٍ إرساله...",
                exported_count,
            )
            if not solved_sent:
                try:
                    await bot_app.bot.send_document(
                        chat_id=actor["user_id"],
                        document=io.BytesIO(solved_bytes),
                        filename=solved_name,
                        caption=f"النسخة المحلولة (Solved) — {bank['name']} ({exported_count} سؤال).",
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"تعذر إرسال ملف PDF إلى محادثتك الخاصة: تأكد من بدء محادثة مع البوت أولاً. ({exc})",
                    ) from exc
                solved_sent = True

            progress = 86
            # Persist solved_sent immediately so a retry after an unsolved
            # failure does not re-send the solved file.
            _update_pdf_export_job(
                job_id,
                "running",
                "sending_unsolved",
                progress,
                "تم إرسال ملف PDF؛ جارٍ تسجيل العملية...",
                exported_count,
                "",
                True,
                False,
            )
            if include_unsolved and not unsolved_sent:
                try:
                    await bot_app.bot.send_document(
                        chat_id=actor["user_id"],
                        document=io.BytesIO(unsolved_bytes),
                        filename=unsolved_name,
                        caption=f"النسخة غير المحلولة (Unsolved) — {bank['name']} ({exported_count} سؤال).",
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"تعذر إرسال ملف PDF إلى محادثتك الخاصة: تأكد من بدء محادثة مع البوت أولاً. ({exc})",
                    ) from exc
                unsolved_sent = True

        progress = 96
        _update_pdf_export_job(
            job_id,
            "running",
            "saving",
            progress,
            "تم الإرسال؛ جارٍ تسجيل العملية...",
            exported_count,
        )
        write_audit_log(
            actor,
            "export_pdf_pair",
            f"صدّر نسختي PDF (محلولة وغير محلولة) لـ {exported_count} سؤال من بنك «{bank['name']}» إلى الخاص.",
        )
        progress = 100
        _update_pdf_export_job(
            job_id,
            "completed",
            "completed",
            progress,
            "اكتمل التصدير والإرسال بنجاح.",
            exported_count,
            "",
            True,
            True,
        )
    except HTTPException as exc:
        _update_pdf_export_job(
            job_id,
            "failed",
            "failed",
            progress,
            "تعذر إكمال تصدير ملفات PDF.",
            exported_count,
            str(exc.detail),
        )
    except Exception:
        logger.exception("PDF export job %s failed", job_id)
        _update_pdf_export_job(
            job_id,
            "failed",
            "failed",
            progress,
            "تعذر إكمال تصدير ملفات PDF.",
            exported_count,
            "حدث خطأ أثناء تصدير الملفات. راجع سجل الخادم.",
        )
    finally:
        with _active_jobs_lock:
            _active_pdf_jobs.discard(job_id)


@app.get("/api/export_pdf_pair/jobs/{job_id}")
def get_pdf_export_job(
    job_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, status, stage, progress, message, exported_count, error_message
                   FROM pdf_export_jobs WHERE id = %s AND actor_id = %s""",
                (job_id, actor["user_id"]),
            )
            row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="عملية تصدير PDF غير موجودة.")
    return {
        "job_id": row[0],
        "status": row[1],
        "stage": row[2],
        "progress": row[3],
        "message": row[4],
        "exported_count": row[5],
        "error_message": row[6],
    }


@app.post("/api/logs/{log_id}/undo")
@app.post("/logs/{log_id}/undo")
def undo_audit_log(log_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_delete", "لا تملك صلاحية التراجع عن حذف البنوك.")
    with PooledConn() as conn:
        try:
            with conn.cursor() as c:
                c.execute(
                    "SELECT id, actor_id, action_type, payload, undone FROM audit_logs WHERE id = %s FOR UPDATE",
                    (log_id,),
                )
                row = c.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="السجل غير موجود.")
                if row[4]:
                    raise HTTPException(status_code=400, detail="تم تنفيذ التراجع على هذا السجل مسبقاً.")
                try:
                    payload = row[3] if isinstance(row[3], dict) else (json.loads(row[3]) if row[3] else None)
                except (ValueError, TypeError):
                    payload = None
                if not isinstance(payload, dict) or payload.get("undo_kind") != "restore_bank":
                    raise HTTPException(status_code=400, detail="هذه العملية لا تدعم التراجع التلقائي.")
                q_list = payload.get("questions") or []
                if (not isinstance(payload.get("bank_name"), str)
                        or not payload["bank_name"].strip()
                        or not isinstance(q_list, list)
                        or any(not isinstance(q, dict)
                               or not isinstance(q.get("question"), str)
                               or not q["question"].strip() for q in q_list)):
                    raise HTTPException(status_code=400, detail="بيانات التراجع المحفوظة تالفة ولا يمكن استعادة البنك منها.")
                orig_owner_id = payload.get("owner_id")
                if actor["role"] != "owner":
                    if orig_owner_id is None:
                        raise HTTPException(status_code=403, detail="استعادة بنك غير مرتبط بمالك متاحة لمالك البوت فقط.")
                    if not actor.get("can_edit_others_banks") and int(orig_owner_id) != int(actor["user_id"]):
                        raise HTTPException(status_code=403, detail="لا تملك صلاحية استعادة بنك يخص مشرفاً آخر.")
                restored_name = payload["bank_name"]
                c.execute("SELECT id FROM banks WHERE name = %s", (restored_name,))
                if c.fetchone():
                    restored_name = f"{restored_name} (مستعاد)"
                c.execute(
                    "INSERT INTO banks (name, owner_id, owner_name) VALUES (%s, %s, %s) RETURNING id",
                    (
                        restored_name,
                        payload.get("owner_id") or actor["user_id"],
                        payload.get("owner_name") or actor["name"],
                    ),
                )
                new_bank_id = c.fetchone()[0]
                q_list = payload.get("questions") or []
                for q in q_list:
                    q_type = q.get("q_type", "mcq")
                    opts = normalize_options_list(
                        options=q.get("options"),
                        opt1=q.get("opt1", ""), opt2=q.get("opt2", ""),
                        opt3=q.get("opt3", ""), opt4=q.get("opt4", ""),
                    ) if q_type == "mcq" else []
                    o1, o2, o3, o4 = legacy_four_cols(opts)
                    c.execute(
                        """INSERT INTO questions
                           (bank_id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation, q_type, category, written_answer)
                           VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)""",
                        (
                            new_bank_id, q["question"], o1, o2, o3, o4,
                            json.dumps(opts, ensure_ascii=False),
                            q.get("correct_idx", 0), q.get("explanation", ""),
                            q_type, q.get("category", ""), q.get("written_answer", ""),
                        ),
                    )
                c.execute(
                    "UPDATE audit_logs SET undone = TRUE WHERE id = %s AND undone = FALSE",
                    (log_id,),
                )
                if getattr(c, "rowcount", 1) != 1:
                    raise HTTPException(status_code=409, detail="تم تنفيذ التراجع على هذا السجل مسبقاً.")
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            raise HTTPException(status_code=409, detail="تعذر استعادة البنك بسبب تعارض في الاسم.")
    write_audit_log(
        actor,
        "undo_delete_bank",
        f"استعاد بنك الأسئلة المحذوف «{restored_name}» ({len(q_list)} عنصر).",
    )
    return {"status": "ok", "bank_id": new_bank_id, "restored_questions": len(q_list)}


def parse_correct_index(ans_raw_val, opts: list) -> Optional[int]:
    if ans_raw_val is None:
        return None
    s = str(ans_raw_val).strip()
    if not s or s.lower() == "nan":
        return None

    s_norm = " ".join(s.split()).lower()
    for i, opt in enumerate(opts):
        opt_norm = " ".join(str(opt).split()).lower()
        if s_norm == opt_norm and opt_norm != "-":
            return i

    if re.fullmatch(r"\d+(\.0+)?", s):
        num = int(float(s))
        if 1 <= num <= len(opts):
            return num - 1

    s_clean = s.upper().rstrip(".").rstrip(")").strip()
    letter_map = {
        "A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5, "G": 6, "H": 7, "I": 8, "J": 9,
        "أ": 0, "ا": 0, "ب": 1, "ج": 2, "د": 3, "هـ": 4, "ه": 4, "و": 5, "ز": 6, "ح": 7,
    }
    if s_clean in letter_map and letter_map[s_clean] < len(opts):
        return letter_map[s_clean]

    return None


@app.post("/api/upload_pdf")
@app.post("/upload_pdf")
def upload_pdf(
    bank_name: str = Form(default=""),
    bank_id: Optional[int] = Form(default=None),
    file: UploadFile = File(...),
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    if not PDF_WEB_IMPORT_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="استيراد الأسئلة من ملفات PDF غير متاح حاليًا. يمكنك استخدام استيراد CSV أو الإضافة اليدوية.",
        )
    filename = (file.filename or "").lower()
    if not filename.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="يرجى رفع ملف بصيغة PDF.")

    pdf_bytes = file.file.read(_PDF_MAX_BYTES + 1)
    if len(pdf_bytes) > _PDF_MAX_BYTES:
        raise HTTPException(status_code=413, detail="حجم ملف PDF يتجاوز الحد المسموح به (25 ميجابايت).")
    try:
        parsed = extract_pdf_mcq_rows(pdf_bytes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"تعذر تحليل ملف PDF: {str(e)}")

    saved = _insert_questions_into_bank(
        actor,
        parsed["csv_rows"],
        bank_name=bank_name,
        bank_id=bank_id,
    )
    write_audit_log(
        actor,
        "import_pdf",
        f"استورد {parsed['total_extracted']} سؤال اختيار من متعدد من ملف PDF إلى بنك «{saved['bank_name']}» (يحتاج إلى مراجعة: {parsed['needs_review_count']}، وأسئلة مقالية معزولة: {parsed['essay_count']}).",
    )
    return {
        "status": "ok",
        "added": parsed["total_extracted"],
        "verified_count": parsed["verified_count"],
        "needs_review_count": parsed["needs_review_count"],
        "essay_count": parsed["essay_count"],
        "essay_questions": parsed["essay_questions"],
        "review_items": parsed["review_items"],
        "scanned_pages": parsed["scanned_pages"],
        "bank_id": saved["bank_id"],
    }


@app.post("/api/upload_csv")
@app.post("/upload_csv")
def upload_csv(
    bank_name: str = Form(default=""),
    bank_id: Optional[int] = Form(default=None),
    structure: str = Form(default="auto"),
    request_id: str = Form(default=""),
    file: UploadFile = File(...),
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    request_id = (request_id or "").strip()
    if request_id and not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
        raise HTTPException(status_code=400, detail="معرّف طلب استيراد CSV غير صالح.")
    content = file.file.read(_CSV_MAX_BYTES + 1)
    if len(content) > _CSV_MAX_BYTES:
        raise HTTPException(status_code=413, detail="حجم ملف CSV يتجاوز الحد المسموح به (10 ميجابايت).")
    import pandas as pd

    # Normalise UTF-16/32 (Excel "Unicode text" export) to UTF-8; a latin1
    # fallback would otherwise import NUL-laden garbage that Postgres
    # text columns cannot store.
    for bom, enc in ((b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                     (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if content.startswith(bom):
            try:
                content = content.decode(enc).encode("utf-8")
            except (UnicodeDecodeError, ValueError):
                raise HTTPException(status_code=400, detail="تعذر قراءة ملف CSV أو الملف فارغ.")
            break
    if b"\x00" in content:
        # BOM-less UTF-16 has NULs on one side of most characters.
        decoded = None
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                candidate = content.decode(enc)
            except UnicodeDecodeError:
                continue
            if "\x00" not in candidate and candidate.count("\ufffd") == 0:
                decoded = candidate
                break
        if decoded is None:
            raise HTTPException(
                status_code=400,
                detail="ملف CSV يحتوي على أحرف غير صالحة (NUL). أعد حفظه بترميز UTF-8.",
            )
        content = decoded.encode("utf-8")

    # Sniff only real delimiters: sep=None can pick a letter inside a word
    # (e.g. "question" split on "u") and import garbage instead of
    # parsing pipe files or rejecting single-column ones.
    sample = content[:65536].decode("utf-8", errors="ignore")
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        first_line = next((ln for ln in sample.splitlines() if ln.strip()), "")
        counts = {d: first_line.count(d) for d in ",;\t|"}
        delimiter = max(counts, key=counts.get) if max(counts.values()) else ","

    df = None
    for enc in ["utf-8-sig", "utf-8", "cp1256", "windows-1256", "latin1"]:
        try:
            df = pd.read_csv(
                io.BytesIO(content), header=None, encoding=enc, sep=delimiter,
                engine="python", nrows=_CSV_MAX_ROWS + 2,
            )
            break
        except Exception:
            continue
    if df is None or df.empty:
        raise HTTPException(status_code=400, detail="تعذر قراءة ملف CSV أو الملف فارغ.")

    if df.shape[1] < 2:
        raise HTTPException(status_code=400, detail="الملف يحتوي على عمود واحد فقط.")

    mode = (structure or "auto").strip().lower()

    # Check if row 0 is a structured header row (supports Cbf-bank-organized-v2.csv)
    first_row_strs = [str(v).strip().lower() if not pd.isna(v) else "" for v in df.iloc[0].tolist()]
    col_map: Dict[str, int] = {}
    opt_cols: List[Tuple[Optional[int], int]] = []
    for idx_c, h in enumerate(first_row_strs):
        if h in ("السؤال", "question", "q", "title"):
            col_map["question"] = idx_c
        elif h.startswith("الخيار") or h.startswith("option") or h.startswith("opt"):
            num_match = re.search(r"(\d+|[٠-٩]+)", h)
            opt_num = None
            if num_match:
                digits = num_match.group(1).translate(
                    str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
                opt_num = int(digits)
            opt_cols.append((opt_num, idx_c))
        elif "الإجابة" in h or "answer" in h or "correct" in h:
            col_map["answer"] = idx_c
        elif "شرح" in h or "explanation" in h or "note" in h:
            col_map["explanation"] = idx_c
        elif h in ("النوع", "type", "q_type"):
            col_map["type"] = idx_c
        elif h in ("التصنيف", "category", "tag", "source"):
            col_map["category"] = idx_c

    # Numbered option columns keep their numbered order even when the
    # spreadsheet columns are shuffled; unnumbered ones keep file order.
    opt_cols = [idx_c for _num, idx_c in sorted(
        opt_cols, key=lambda p: (p[0] is None, p[0] or 0, p[1]))]

    has_named_header = "question" in col_map and ("type" in col_map or "answer" in col_map or len(opt_cols) >= 2)

    rows_to_insert = []
    mcq_added = 0
    written_added = 0
    titles_added = 0

    if has_named_header:
        data_df = df.iloc[1:]
        for idx, row in data_df.iterrows():
            q_val = row.iloc[col_map["question"]] if col_map["question"] < len(row) else None
            if pd.isna(q_val) or str(q_val).strip() == "":
                continue
            q_text = str(q_val).strip()

            raw_type = ""
            if "type" in col_map and col_map["type"] < len(row) and not pd.isna(row.iloc[col_map["type"]]):
                raw_type = str(row.iloc[col_map["type"]]).strip().lower()

            cat_val = ""
            if "category" in col_map and col_map["category"] < len(row) and not pd.isna(row.iloc[col_map["category"]]):
                cat_val = str(row.iloc[col_map["category"]]).strip()

            expl_val = ""
            if "explanation" in col_map and col_map["explanation"] < len(row) and not pd.isna(row.iloc[col_map["explanation"]]):
                expl_val = str(row.iloc[col_map["explanation"]]).strip()

            ans_val = ""
            if "answer" in col_map and col_map["answer"] < len(row) and not pd.isna(row.iloc[col_map["answer"]]):
                ans_val = str(row.iloc[col_map["answer"]]).strip()

            raw_opts = []
            for oc in opt_cols:
                if oc < len(row) and not pd.isna(row.iloc[oc]):
                    ov = str(row.iloc[oc]).strip()
                    if ov and ov != "-" and ov.lower() != "nan":
                        raw_opts.append(ov)

            if raw_type and raw_type not in ("mcq", "written", "title"):
                raise HTTPException(
                    status_code=400,
                    detail=f"خطأ في الصف {idx + 1} (السؤال: {q_text[:30]}...): نوع غير معروف «{raw_type}». الأنواع المسموحة: mcq أو written أو title.",
                )
            if not raw_type:
                if len(raw_opts) >= 2:
                    raw_type = "mcq"
                elif ans_val:
                    raw_type = "written"
                else:
                    raw_type = "title"
            if raw_type == "written" and not ans_val:
                raise HTTPException(
                    status_code=400,
                    detail=f"خطأ في الصف {idx + 1} (السؤال: {q_text[:30]}...): سؤال مقالي بدون إجابة.",
                )

            if raw_type == "title":
                rows_to_insert.append({
                    "question": q_text,
                    "q_type": "title",
                    "category": cat_val,
                    "written_answer": "",
                    "options": [],
                    "correct_idx": 0,
                    "explanation": expl_val,
                })
                titles_added += 1
            elif raw_type == "written":
                rows_to_insert.append({
                    "question": q_text,
                    "q_type": "written",
                    "category": cat_val,
                    "written_answer": ans_val,
                    "options": [],
                    "correct_idx": 0,
                    "explanation": expl_val,
                })
                written_added += 1
            else:
                if len(raw_opts) > 10:
                    raise HTTPException(
                        status_code=400,
                        detail=f"خطأ في الصف {idx + 1} (سؤال اختيار من متعدد: {q_text[:30]}...): الحد الأقصى 10 خيارات.",
                    )
                if len(raw_opts) < 2:
                    raise HTTPException(
                        status_code=400,
                        detail=f"خطأ في الصف {idx + 1} (سؤال اختيار من متعدد: {q_text[:30]}...): يجب توفير خيارين على الأقل.",
                    )
                c_idx = parse_correct_index(ans_val, raw_opts)
                if c_idx is None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"خطأ في الصف {idx + 1} (سؤال اختيار من متعدد: {q_text[:30]}...): الإجابة الصحيحة «{ans_val}» لا تطابق أياً من الخيارات.",
                    )
                rows_to_insert.append({
                    "question": q_text,
                    "q_type": "mcq",
                    "category": cat_val,
                    "written_answer": "",
                    "options": raw_opts,
                    "correct_idx": c_idx,
                    "explanation": expl_val,
                })
                mcq_added += 1
    else:
        def _extract_csv_row(row_vals):
            non_empty = [
                str(val).strip()
                for val in row_vals
                if not pd.isna(val) and str(val).strip() != ""
            ]
            if len(non_empty) < 4:
                return None

            if mode == "q_opts_expl_ans":
                if len(non_empty) < 5:
                    return "INVALID_ANSWER"
                q_text = non_empty[0]
                ans_val = non_empty[-1]
                expl_val = non_empty[-2]
                candidate_opts = [x for x in non_empty[1:-2] if x != "-"]
                if not (2 <= len(candidate_opts) <= 10):
                    return "INVALID_ANSWER"
                c_idx = parse_correct_index(ans_val, candidate_opts)
                if c_idx is None:
                    return "INVALID_ANSWER"
                return (q_text, candidate_opts, c_idx, expl_val)

            if mode == "num_q_opts_ans_expl":
                if len(non_empty) < 5:
                    return "INVALID_ANSWER"
                q_text = non_empty[1]
                for ans_pos in (len(non_empty) - 1, len(non_empty) - 2):
                    if ans_pos >= 4:
                        candidate_opts = [x for x in non_empty[2:ans_pos] if x != "-"]
                        if 2 <= len(candidate_opts) <= 10:
                            c_idx = parse_correct_index(non_empty[ans_pos], candidate_opts)
                            if c_idx is not None:
                                expl_val = non_empty[ans_pos + 1] if ans_pos + 1 < len(non_empty) else ""
                                return (q_text, candidate_opts, c_idx, expl_val)
                return "INVALID_ANSWER"

            q_text = non_empty[0]
            for ans_pos in (len(non_empty) - 1, len(non_empty) - 2):
                if ans_pos >= 3:
                    candidate_opts = [x for x in non_empty[1:ans_pos] if x != "-"]
                    if 2 <= len(candidate_opts) <= 10:
                        c_idx = parse_correct_index(non_empty[ans_pos], candidate_opts)
                        if c_idx is not None:
                            expl_val = non_empty[ans_pos + 1] if ans_pos + 1 < len(non_empty) else ""
                            return (q_text, candidate_opts, c_idx, expl_val)
            return "INVALID_ANSWER"

        first_check = _extract_csv_row(df.iloc[0].tolist())
        if first_check in (None, "INVALID_ANSWER"):
            df = df.iloc[1:]

        for idx, row in df.iterrows():
            if pd.isna(row[0]) or str(row[0]).strip() == "":
                continue
            parsed_row = _extract_csv_row(row.tolist())
            if parsed_row is None:
                continue
            if parsed_row == "INVALID_ANSWER":
                q_preview = str(row[0]).strip()[:30]
                raise HTTPException(
                    status_code=400,
                    detail=f"خطأ في الصف {idx + 1} (السؤال: {q_preview}...) مع البنية المختارة ({mode}): تأكد من مطابقة ترتيب الأعمدة.",
                )
            rows_to_insert.append(parsed_row)
            mcq_added += 1

    if len(rows_to_insert) > _CSV_MAX_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"ملف CSV يتجاوز الحد المسموح به ({_CSV_MAX_ROWS} صف).",
        )
    if not rows_to_insert:
        raise HTTPException(status_code=400, detail="لم يتم العثور على أسئلة أو عناوين صالحة في ملف CSV.")

    import_summary = {
        "mcq_added": mcq_added,
        "written_added": written_added,
        "titles_added": titles_added,
    }
    audit_description = (
        f"استورد {len(rows_to_insert)} عنصر من ملف CSV "
        f"(اختيار من متعدد: {mcq_added}، مقالي: {written_added}، عناوين: {titles_added})."
    )
    saved = _insert_questions_into_bank(
        actor,
        rows_to_insert,
        bank_name=bank_name,
        bank_id=bank_id,
        import_request_id=request_id,
        import_result=import_summary,
        audit_description=audit_description,
    )
    return {
        "status": "ok",
        "added": saved.get("added", len(rows_to_insert)),
        "mcq_added": saved.get("mcq_added", mcq_added),
        "written_added": saved.get("written_added", written_added),
        "titles_added": saved.get("titles_added", titles_added),
        "bank_id": saved["bank_id"],
    }


@app.get("/api/banks/{bank_id}/questions")
@app.get("/banks/{bank_id}/questions")
def get_questions(bank_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="بنك الأسئلة غير موجود.")
    require_bank_edit_access(actor, bank)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                          COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                   FROM questions WHERE bank_id = %s ORDER BY position ASC, id ASC""",
                (bank_id,),
            )
            rows = c.fetchall()

    result = []
    for r in rows:
        q_type = (r[9] or "mcq").strip().lower()
        opts = unpack_row_options((r[2], r[3], r[4], r[5], r[6])) if q_type == "mcq" else []
        c_idx = r[7] if isinstance(r[7], int) and 0 <= r[7] < len(opts) else 0
        result.append({
            "id": r[0],
            "question": r[1],
            "q_type": q_type,
            "category": (r[10] or "").strip(),
            "written_answer": (r[11] or "").strip(),
            "options": opts,
            "opt1": opts[0] if len(opts) > 0 else "-",
            "opt2": opts[1] if len(opts) > 1 else "-",
            "opt3": opts[2] if len(opts) > 2 else "-",
            "opt4": opts[3] if len(opts) > 3 else "-",
            "correct_idx": c_idx,
            "explanation": r[8] or "",
        })
    # Direct JSONResponse skips FastAPI's jsonable_encoder walk over
    # thousands of question dicts.
    return JSONResponse(content=result)


@app.put("/api/banks/{bank_id}/questions/order")
@app.put("/banks/{bank_id}/questions/order")
def update_question_order(
    bank_id: int,
    req: QuestionOrderUpdate,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="بنك الأسئلة غير موجود.")
    require_bank_edit_access(actor, bank)
    if len(req.question_ids) != len(set(req.question_ids)):
        raise HTTPException(status_code=400, detail="قائمة الترتيب تحتوي على عناصر مكررة.")

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT id FROM banks WHERE id = %s FOR UPDATE", (bank_id,))
            c.execute(
                """SELECT id FROM questions
                   WHERE bank_id = %s ORDER BY position ASC, id ASC FOR UPDATE""",
                (bank_id,),
            )
            current_ids = [row[0] for row in c.fetchall()]
            if set(req.question_ids) != set(current_ids):
                raise HTTPException(
                    status_code=400,
                    detail="تغيّرت عناصر البنك. حدّث القائمة ثم أعد حفظ الترتيب.",
                )
            if req.question_ids:
                c.execute(
                    """UPDATE questions SET position = array_position(%s::bigint[], id)
                       WHERE bank_id = %s AND id = ANY(%s::bigint[])""",
                    (req.question_ids, bank_id, req.question_ids),
                )
        conn.commit()

    write_audit_log(actor, "reorder_questions", f"غيّر ترتيب عناصر بنك «{bank['name']}».")
    return {"status": "ok"}


def _collective_question_snapshots(
    req: CollectiveQuizSaveReq,
    actor: Dict[str, Any],
) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
    title = (req.title or "").strip()
    if not title or len(title) > 120:
        raise HTTPException(status_code=400, detail="أدخل عنواناً للاختبار لا يتجاوز 120 حرفاً.")
    question_limit = 10000 if req.participant_selects_topics else 200
    if not req.question_ids or len(req.question_ids) > question_limit:
        raise HTTPException(
            status_code=400,
            detail=f"اختر من سؤال واحد إلى {question_limit} سؤالاً للاختبار.",
        )
    if len(set(req.question_ids)) != len(req.question_ids):
        raise HTTPException(status_code=400, detail="قائمة الأسئلة تحتوي على عناصر مكررة.")
    if len(set(req.participant_question_ids)) != len(req.participant_question_ids):
        raise HTTPException(status_code=400, detail="قائمة الأسئلة المتاحة للمشاركين تحتوي على عناصر مكررة.")
    if req.participant_configures_timing and not req.participant_selects_topics:
        raise HTTPException(status_code=400, detail="اختيار المدة للمشارك يتطلب تفعيل اختيار العناوين والوسوم.")
    if req.participant_selects_topics:
        if not req.participant_question_ids:
            raise HTTPException(status_code=400, detail="اختر سؤالاً واحداً على الأقل ليكون متاحاً للمشاركين.")
        if not set(req.participant_question_ids).issubset(req.question_ids):
            raise HTTPException(status_code=400, detail="الأسئلة المتاحة للمشاركين يجب أن تكون ضمن الأسئلة المحفوظة.")
    if req.delay_sec not in (0, 1, 2, 3, 5):
        raise HTTPException(status_code=400, detail="الفاصل بين الأسئلة غير صالح.")
    if req.question_timer != 0 and not 5 <= req.question_timer <= 600:
        raise HTTPException(status_code=400, detail="مدة الإجابة يجب أن تكون بين 5 و600 ثانية.")

    bank = get_bank_record(req.bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="بنك الأسئلة غير موجود.")
    require_bank_edit_access(actor, bank)

    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, question, opt1, opt2, opt3, opt4, options_json, correct_idx,
                          explanation, COALESCE(q_type, 'mcq'), COALESCE(written_answer, ''),
                          COALESCE(category, '')
                   FROM questions WHERE bank_id = %s ORDER BY position ASC, id ASC""",
                (req.bank_id,),
            )
            rows = c.fetchall()
    row_by_id = {}
    section_id = 0
    section_title = "بدون عنوان"
    for row in rows:
        question_type = (row[9] or "mcq").strip().lower()
        if question_type == "title":
            section_id = row[0]
            section_title = (row[1] or "").strip() or "بدون عنوان"
            continue
        row_by_id[row[0]] = (row, section_id, section_title)
    if not set(req.question_ids).issubset(row_by_id):
        raise HTTPException(status_code=400, detail="بعض الأسئلة المحددة لا تنتمي إلى البنك المختار.")

    participant_question_id_set = set(req.participant_question_ids)
    snapshots = []
    for question_id in req.question_ids:
        row, question_section_id, question_section_title = row_by_id[question_id]
        question_type = (row[9] or "mcq").strip().lower()
        if question_type not in ("mcq", "written"):
            raise HTTPException(status_code=400, detail="يقبل الاختبار الجماعي أسئلة الاختيار من متعدد والأسئلة المقالية فقط.")
        options = unpack_row_options((row[2], row[3], row[4], row[5], row[6])) if question_type == "mcq" else [
            "Yes, I solved it",
            "No, I did not",
        ]
        if len(options) < 2:
            raise HTTPException(status_code=400, detail=f"السؤال رقم {question_id} لا يحتوي على خيارين صالحين على الأقل.")
        if question_type == "mcq" and len(options) > 10:
            raise HTTPException(status_code=400, detail=f"السؤال رقم {question_id} يتجاوز حد تيليجرام البالغ 10 خيارات.")
        question_text = (row[1] or "").strip()
        written_answer = (row[10] or "").strip()
        if not question_text:
            raise HTTPException(status_code=400, detail=f"السؤال رقم {question_id} لا يحتوي على نص.")
        if question_type == "mcq" and len(question_text) > 4096:
            raise HTTPException(status_code=400, detail=f"نص السؤال رقم {question_id} يتجاوز حد رسالة تيليجرام البالغ 4096 حرفاً.")
        written_message_length = len("Written Question:\n") + len(question_text)
        if written_answer and req.written_delivery_method == "classic":
            written_message_length += len("\n\n\n\nAnswer:\n") + len(written_answer)
        if question_type == "written" and req.written_delivery_method == "reveal":
            written_message_length += len("\n\n⏱️ الوقت المحدد: 300 ثانية")
        if question_type == "written" and written_message_length > 4096:
            raise HTTPException(status_code=400, detail=f"السؤال المقالي رقم {question_id} وإجابته يتجاوزان حد الرسالة.")
        correct_idx = row[7] if question_type == "mcq" else 0
        if not isinstance(correct_idx, int) or not 0 <= correct_idx < len(options):
            raise HTTPException(status_code=400, detail=f"الإجابة الصحيحة للسؤال رقم {question_id} غير صالحة.")
        snapshots.append({
            "source_question_id": question_id,
            "question": question_text,
            "options": options,
            "correct_idx": correct_idx,
            "explanation": (row[8] or "").strip(),
            "q_type": question_type,
            "written_answer": written_answer if question_type == "written" else "",
            "section_id": question_section_id,
            "section_title": question_section_title,
            "category": (row[11] or "").strip() if len(row) > 11 else "",
            "participant_visible": (
                question_id in participant_question_id_set
                if req.participant_selects_topics
                else True
            ),
        })
    return bank, snapshots


def _insert_collective_quiz_questions(cursor, quiz_id: int, snapshots: List[Dict[str, Any]]):
    rows = [
        (
            quiz_id,
            position,
            question["source_question_id"],
            question["question"],
            json.dumps(question["options"], ensure_ascii=False),
            question["correct_idx"],
            question["explanation"],
            question["q_type"],
            question["written_answer"],
            question["section_id"],
            question["section_title"],
            question["category"],
            question["participant_visible"],
        )
        for position, question in enumerate(snapshots)
    ]
    execute_values(
        cursor,
        """INSERT INTO collective_quiz_questions
           (quiz_id, position, source_question_id, question, options, correct_idx,
            explanation, q_type, written_answer, section_id, section_title, category,
            participant_visible)
           VALUES %s""",
        rows,
        template="(%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s)",
        page_size=200,
    )


async def _telegram_bot_username() -> str:
    global _bot_username_cache
    if _bot_username_cache:
        return _bot_username_cache
    bot_app = await _get_shared_bot_app()
    bot_info = await bot_app.bot.get_me()
    if not bot_info.username:
        raise HTTPException(status_code=503, detail="تعذر الحصول على اسم مستخدم البوت لإنشاء رابط المشاركة.")
    _bot_username_cache = bot_info.username
    return _bot_username_cache


@app.get("/api/collective_quizzes")
def list_collective_quizzes(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إدارة الاختبارات الجماعية.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT q.id, q.title, q.bank_id, q.bank_name, q.delay_sec, q.question_timer,
                          q.shuffle_questions, q.shuffle_options, q.is_active, q.share_url, q.created_at,
                          (SELECT COUNT(*) FROM collective_quiz_questions qq
                           WHERE qq.quiz_id = q.id AND qq.participant_visible = TRUE),
                          (SELECT COUNT(DISTINCT a.telegram_user_id) FROM collective_quiz_attempts a WHERE a.quiz_id = q.id),
                          (SELECT COUNT(DISTINCT a.telegram_user_id) FROM collective_quiz_attempts a WHERE a.quiz_id = q.id AND a.status = 'completed'),
                          (SELECT COUNT(*) FROM collective_quiz_attempts a WHERE a.quiz_id = q.id AND a.status = 'completed'),
                          (SELECT COUNT(*) FROM collective_quiz_attempts a WHERE a.quiz_id = q.id AND a.status = 'started'),
                          q.track_responses, q.written_delivery_method,
                          q.participant_selects_topics, q.participant_configures_timing,
                          q.show_in_start, q.show_question_category
                   FROM collective_quizzes q ORDER BY q.id DESC"""
            )
            rows = c.fetchall()
    return [{
        "id": row[0],
        "title": row[1],
        "bank_id": row[2],
        "bank_name": row[3],
        "delay_sec": row[4],
        "question_timer": row[5],
        "shuffle_questions": bool(row[6]),
        "shuffle_options": bool(row[7]),
        "is_active": bool(row[8]),
        "share_url": row[9],
        "created_at": row[10].isoformat() if row[10] else None,
        "question_count": row[11],
        "participants_started": row[12],
        "participants_completed": row[13],
        "attempts_completed": row[14],
        "attempts_active": row[15],
        "track_responses": bool(row[16]),
        "written_delivery_method": row[17] or "classic",
        "participant_selects_topics": bool(row[18]),
        "participant_configures_timing": bool(row[19]),
        "show_in_start": bool(row[20]),
        "show_question_category": bool(row[21]),
    } for row in rows]


@app.get("/api/collective_quiz_settings")
def get_collective_quiz_settings(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إدارة الاختبارات الجماعية.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT show_start_catalog FROM collective_quiz_settings WHERE id = 1")
            row = c.fetchone()
    return {"show_start_catalog": bool(row[0]) if row else True}


@app.put("/api/collective_quiz_settings")
def update_collective_quiz_settings(
    req: CollectiveQuizSettingsReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إدارة الاختبارات الجماعية.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO collective_quiz_settings (id, show_start_catalog)
                   VALUES (1, %s)
                   ON CONFLICT (id) DO UPDATE SET show_start_catalog = EXCLUDED.show_start_catalog""",
                (req.show_start_catalog,),
            )
        conn.commit()
    write_audit_log(
        actor,
        "update_collective_quiz_settings",
        "فعّل قائمة الاختبارات الجماعية في /start." if req.show_start_catalog
        else "أوقف قائمة الاختبارات الجماعية في /start.",
    )
    return {"show_start_catalog": req.show_start_catalog}


@app.get("/api/collective_quizzes/{quiz_id}")
def get_collective_quiz(quiz_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إدارة الاختبارات الجماعية.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, title, bank_id, bank_name, delay_sec, question_timer,
                          shuffle_questions, shuffle_options, is_active, share_url, track_responses,
                          written_delivery_method, participant_selects_topics,
                          participant_configures_timing, show_in_start, show_question_category
                   FROM collective_quizzes WHERE id = %s""",
                (quiz_id,),
            )
            quiz = c.fetchone()
            if not quiz:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
            c.execute(
                """SELECT source_question_id FROM collective_quiz_questions
                   WHERE quiz_id = %s ORDER BY position""",
                (quiz_id,),
            )
            question_ids = [row[0] for row in c.fetchall()]
            c.execute(
                """SELECT source_question_id FROM collective_quiz_questions
                   WHERE quiz_id = %s AND participant_visible = TRUE ORDER BY position""",
                (quiz_id,),
            )
            participant_question_ids = [row[0] for row in c.fetchall()]
    return {
        "id": quiz[0],
        "title": quiz[1],
        "bank_id": quiz[2],
        "bank_name": quiz[3],
        "delay_sec": quiz[4],
        "question_timer": quiz[5],
        "shuffle_questions": bool(quiz[6]),
        "shuffle_options": bool(quiz[7]),
        "is_active": bool(quiz[8]),
        "share_url": quiz[9],
        "track_responses": bool(quiz[10]),
        "written_delivery_method": quiz[11] or "classic",
        "participant_selects_topics": bool(quiz[12]),
        "participant_configures_timing": bool(quiz[13]),
        "show_in_start": bool(quiz[14]),
        "show_question_category": bool(quiz[15]),
        "question_ids": question_ids,
        "participant_question_ids": participant_question_ids,
    }


@app.get("/api/collective_quizzes/{quiz_id}/participants")
def get_collective_quiz_participants(quiz_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية عرض إحصاءات الاختبارات الجماعية.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT track_responses FROM collective_quizzes WHERE id = %s", (quiz_id,))
            quiz_row = c.fetchone()
            if not quiz_row:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
            track_responses = bool(quiz_row[0])
            c.execute(
                """SELECT COUNT(*) FROM collective_quiz_questions
                   WHERE quiz_id = %s AND participant_visible = TRUE""",
                (quiz_id,),
            )
            question_row = c.fetchone()
            if not question_row or question_row[0] == 0:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
            total_questions = question_row[0]
            c.execute(
                """WITH ranked AS (
                       SELECT telegram_user_id, correct_count, question_count,
                              ROW_NUMBER() OVER (
                                  PARTITION BY telegram_user_id
                                  ORDER BY correct_count::numeric / NULLIF(question_count, 0) DESC,
                                           started_at DESC, id DESC
                              ) AS attempt_rank
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s AND status = 'completed'
                   ),
                   best AS (
                       SELECT * FROM ranked WHERE attempt_rank = 1
                   )
                   SELECT
                       (SELECT COUNT(DISTINCT telegram_user_id) FROM collective_quiz_attempts WHERE quiz_id = %s),
                       (SELECT COUNT(*) FROM collective_quiz_attempts WHERE quiz_id = %s AND status = 'completed'),
                       (SELECT COUNT(*) FROM best),
                       (SELECT COUNT(*) FROM best WHERE correct_count = question_count),
                       (SELECT AVG(correct_count::float / NULLIF(question_count, 0)) FROM best)""",
                (quiz_id, quiz_id, quiz_id),
            )
            stats = c.fetchone()
            c.execute(
                """WITH section_attempts AS (
                       SELECT section_id, MAX(COALESCE(NULLIF(section_title, ''), quiz_title)) AS section_title,
                              COUNT(DISTINCT telegram_user_id) AS participants_started,
                              COUNT(*) FILTER (WHERE status = 'completed') AS attempts_completed
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s
                       GROUP BY section_id
                   ),
                   ranked AS (
                       SELECT section_id, telegram_user_id, correct_count, question_count,
                              ROW_NUMBER() OVER (
                                  PARTITION BY section_id, telegram_user_id
                                  ORDER BY correct_count::numeric / NULLIF(question_count, 0) DESC,
                                           started_at DESC, id DESC
                              ) AS attempt_rank
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s AND status = 'completed'
                   )
                   SELECT s.section_id, s.section_title, s.participants_started,
                          s.attempts_completed, COUNT(r.telegram_user_id),
                          COUNT(*) FILTER (WHERE r.correct_count = r.question_count),
                          AVG(r.correct_count::float / NULLIF(r.question_count, 0))
                   FROM section_attempts s
                   LEFT JOIN ranked r ON r.section_id = s.section_id AND r.attempt_rank = 1
                   GROUP BY s.section_id, s.section_title, s.participants_started, s.attempts_completed
                   ORDER BY s.section_id""",
                (quiz_id, quiz_id),
            )
            section_stats = c.fetchall()
            c.execute(
                """WITH summary AS (
                       SELECT telegram_user_id, MAX(participant_name) AS participant_name,
                              MAX(username) AS username, COUNT(*) AS attempts,
                              MAX(started_at) AS last_started,
                              COUNT(*) FILTER (WHERE status = 'completed') AS completed_attempts
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s
                       GROUP BY telegram_user_id
                   ),
                   best AS (
                       SELECT DISTINCT ON (telegram_user_id)
                              telegram_user_id, correct_count, question_count
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s AND status = 'completed'
                       ORDER BY telegram_user_id,
                                correct_count::numeric / NULLIF(question_count, 0) DESC,
                                started_at DESC, id DESC
                   ),
                   latest AS (
                       SELECT DISTINCT ON (telegram_user_id) telegram_user_id, status,
                              correct_count, wrong_count, skipped_count, started_at, completed_at
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s
                       ORDER BY telegram_user_id, started_at DESC, id DESC
                   )
                   SELECT s.telegram_user_id, s.participant_name, s.username, s.attempts,
                          best.correct_count, best.question_count, s.last_started, s.completed_attempts,
                          latest.status, latest.correct_count, latest.wrong_count,
                          latest.skipped_count, latest.started_at, latest.completed_at
                   FROM summary s JOIN latest USING (telegram_user_id)
                   LEFT JOIN best USING (telegram_user_id)
                   ORDER BY s.last_started DESC LIMIT 500""",
                (quiz_id, quiz_id, quiz_id),
            )
            participants = c.fetchall()
            c.execute(
                """WITH section_summary AS (
                       SELECT telegram_user_id, section_id,
                              MAX(COALESCE(NULLIF(section_title, ''), quiz_title)) AS section_title,
                              COUNT(*) AS attempts,
                              COUNT(*) FILTER (WHERE status = 'completed') AS completed_attempts
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s
                       GROUP BY telegram_user_id, section_id
                   ),
                   ranked AS (
                       SELECT telegram_user_id, section_id, correct_count, question_count,
                              ROW_NUMBER() OVER (
                                  PARTITION BY telegram_user_id, section_id
                                  ORDER BY correct_count::numeric / NULLIF(question_count, 0) DESC,
                                           started_at DESC, id DESC
                              ) AS attempt_rank
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s AND status = 'completed'
                   ),
                   latest AS (
                       SELECT DISTINCT ON (telegram_user_id, section_id)
                              telegram_user_id, section_id, status, correct_count,
                              question_count, started_at
                       FROM collective_quiz_attempts
                       WHERE quiz_id = %s
                       ORDER BY telegram_user_id, section_id, started_at DESC, id DESC
                   )
                   SELECT s.telegram_user_id, s.section_id, s.section_title,
                          s.attempts, s.completed_attempts,
                          b.correct_count, b.question_count,
                          latest.status, latest.correct_count, latest.question_count,
                          latest.started_at
                   FROM section_summary s
                   JOIN latest USING (telegram_user_id, section_id)
                   LEFT JOIN ranked b
                     ON b.telegram_user_id = s.telegram_user_id
                    AND b.section_id = s.section_id AND b.attempt_rank = 1
                   ORDER BY s.telegram_user_id, latest.started_at DESC""",
                (quiz_id, quiz_id, quiz_id),
            )
            section_results = {}
            for result_row in c.fetchall():
                section_results.setdefault(result_row[0], []).append({
                    "section_id": result_row[1],
                    "title": result_row[2],
                    "attempts": result_row[3],
                    "completed_attempts": result_row[4],
                    "best_score": result_row[5],
                    "question_count": result_row[6],
                    "latest_status": result_row[7],
                    "latest_correct": result_row[8],
                    "latest_question_count": result_row[9],
                    "latest_started": result_row[10].isoformat() if result_row[10] else None,
                })
            participant_answers = {}
            if track_responses and participants:
                participant_ids = [row[0] for row in participants]
                c.execute(
                    """WITH latest AS (
                           SELECT DISTINCT ON (telegram_user_id) id, telegram_user_id, current_position, status
                           FROM collective_quiz_attempts
                           WHERE quiz_id = %s AND telegram_user_id = ANY(%s)
                           ORDER BY telegram_user_id, started_at DESC, id DESC
                       )
                       SELECT latest.telegram_user_id, latest.current_position, latest.status,
                              q.position, q.question, q.options, q.q_type,
                              ans.selected_option, ans.is_correct
                       FROM latest
                       JOIN collective_quiz_attempt_questions q ON q.attempt_id = latest.id
                       LEFT JOIN collective_quiz_answers ans
                         ON ans.attempt_id = q.attempt_id AND ans.question_position = q.position
                       ORDER BY latest.telegram_user_id, q.position""",
                    (quiz_id, participant_ids),
                )
                for answer_row in c.fetchall():
                    options = answer_row[5] if isinstance(answer_row[5], list) else json.loads(answer_row[5])
                    selected = answer_row[7]
                    position = answer_row[3]
                    participant_answers.setdefault(answer_row[0], []).append({
                        "position": position + 1,
                        "question": answer_row[4],
                        "q_type": answer_row[6],
                        "answer": (
                            options[selected]
                            if selected is not None and 0 <= selected < len(options)
                            else (
                                "لم يُعرض" if position > answer_row[1]
                                else ("غير مسجلة" if answer_row[8] is None and position < answer_row[1] else "لم يجب")
                            )
                        ),
                        "is_correct": bool(answer_row[8]) if answer_row[8] is not None else None,
                    })
    return {
        "total_questions": total_questions,
        "track_responses": track_responses,
        "section_stats": [{
            "section_id": row[0],
            "title": row[1],
            "participants_started": row[2],
            "attempts_completed": row[3],
            "participants_completed": row[4],
            "perfect_scores": row[5],
            "average_best_score": round(row[6] or 0, 2),
        } for row in section_stats],
        "stats": {
            "participants_started": stats[0],
            "participants_completed": stats[2],
            "attempts_completed": stats[1],
            "perfect_scores": stats[3],
            "average_best_score": round(stats[4] or 0, 2),
        },
        "participants": [{
            "user_id": row[0],
            "name": row[1],
            "username": row[2],
            "attempts": row[3],
            "best_score": row[4],
            "question_count": row[5],
            "last_started": row[6].isoformat() if row[6] else None,
            "completed_attempts": row[7],
            "latest_status": row[8],
            "latest_correct": row[9],
            "latest_wrong": row[10],
            "latest_skipped": row[11],
            "latest_started": row[12].isoformat() if row[12] else None,
            "latest_completed": row[13].isoformat() if row[13] else None,
            "section_results": section_results.get(row[0], []),
            **({"answers": participant_answers.get(row[0], [])} if track_responses else {}),
        } for row in participants] if track_responses else [],
    }


@app.post("/api/collective_quizzes")
async def create_collective_quiz(
    req: CollectiveQuizSaveReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إنشاء اختبارات جماعية.")
    delivery_method = (req.written_delivery_method or "classic").strip().lower()
    if delivery_method not in ("classic", "reveal"):
        raise HTTPException(status_code=400, detail="طريقة إرسال السؤال المقالي غير صالحة.")
    bank, snapshots = _collective_question_snapshots(req, actor)
    username = await _telegram_bot_username()
    token = secrets.token_urlsafe(20)
    share_url = f"https://t.me/{username}?start=cq_{token}"
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO collective_quizzes
                   (token, share_url, title, bank_id, bank_name, delay_sec, question_timer,
                    shuffle_questions, shuffle_options, track_responses, is_active, created_by,
                    written_delivery_method, participant_selects_topics, participant_configures_timing,
                    show_in_start, show_question_category)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (
                    token, share_url, req.title.strip(), bank["id"], bank["name"], req.delay_sec,
                    req.question_timer, req.shuffle_questions, req.shuffle_options, req.track_responses, req.is_active,
                    actor["user_id"], delivery_method, req.participant_selects_topics,
                    req.participant_configures_timing, req.show_in_start, req.show_question_category,
                ),
            )
            quiz_id = c.fetchone()[0]
            _insert_collective_quiz_questions(c, quiz_id, snapshots)
        conn.commit()
    write_audit_log(actor, "create_collective_quiz", f"أنشأ اختباراً جماعياً «{req.title.strip()}» من {len(snapshots)} سؤال.")
    return {"id": quiz_id, "share_url": share_url}


@app.put("/api/collective_quizzes/{quiz_id}")
def update_collective_quiz(
    quiz_id: int,
    req: CollectiveQuizSaveReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية تعديل الاختبارات الجماعية.")
    delivery_method = (req.written_delivery_method or "classic").strip().lower()
    if delivery_method not in ("classic", "reveal"):
        raise HTTPException(status_code=400, detail="طريقة إرسال السؤال المقالي غير صالحة.")
    bank, snapshots = _collective_question_snapshots(req, actor)
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT title FROM collective_quizzes WHERE id = %s FOR UPDATE", (quiz_id,))
            existing = c.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
            c.execute(
                """UPDATE collective_quizzes SET title = %s, bank_id = %s, bank_name = %s,
                       delay_sec = %s, question_timer = %s, shuffle_questions = %s,
                       shuffle_options = %s, track_responses = %s, is_active = %s,
                       written_delivery_method = %s, participant_selects_topics = %s,
                       participant_configures_timing = %s, show_in_start = %s,
                       show_question_category = %s, updated_at = NOW()
                   WHERE id = %s""",
                (
                    req.title.strip(), bank["id"], bank["name"], req.delay_sec, req.question_timer,
                    req.shuffle_questions, req.shuffle_options, req.track_responses, req.is_active,
                    delivery_method, req.participant_selects_topics,
                    req.participant_configures_timing, req.show_in_start,
                    req.show_question_category, quiz_id,
                ),
            )
            c.execute("DELETE FROM collective_quiz_questions WHERE quiz_id = %s", (quiz_id,))
            _insert_collective_quiz_questions(c, quiz_id, snapshots)
        conn.commit()
    write_audit_log(actor, "update_collective_quiz", f"عدّل الاختبار الجماعي «{existing[0]}» إلى «{req.title.strip()}».")
    return {"status": "ok"}


@app.delete("/api/collective_quizzes/{quiz_id}")
def delete_collective_quiz(quiz_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية حذف الاختبارات الجماعية.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT title FROM collective_quizzes WHERE id = %s", (quiz_id,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
            c.execute("DELETE FROM collective_quizzes WHERE id = %s", (quiz_id,))
        conn.commit()
    write_audit_log(actor, "delete_collective_quiz", f"حذف الاختبار الجماعي «{row[0]}» وجميع محاولاته.")
    return {"status": "ok"}


@app.patch("/api/collective_quizzes/{quiz_id}/status")
def set_collective_quiz_status(
    quiz_id: int,
    req: CollectiveQuizStatusReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_collective_quizzes", "لا تملك صلاحية إدارة الاختبارات الجماعية.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE collective_quizzes SET is_active = %s, updated_at = NOW()
                   WHERE id = %s RETURNING title""",
                (req.is_active, quiz_id),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الجماعي غير موجود.")
        conn.commit()
    status_text = "فعّل" if req.is_active else "أوقف"
    write_audit_log(actor, "toggle_collective_quiz", f"{status_text} الاختبار الجماعي «{row[0]}».")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Online exams (الاختبارات الإلكترونية)
#
# Permission model: exam managers are the owner or admins holding
# can_manage_online_exams (independent permission). Everyone else who is a signed Telegram
# user (students, and admins without that permission) only ever sees
# published exams and may sit them; management/results APIs return 403
# with no exam data. Correct answers live only in the server-side
# attempt snapshot and are stripped from every student-facing payload
# The answer key always reveals instantly; only explanations follow the mode.
# ---------------------------------------------------------------------------

_EXAM_EXPLANATION_MODES = ("after_question", "after_submit", "never")
_EXAM_STATUSES = ("draft", "published", "closed", "hidden")
_EXAM_COLUMNS = (
    "e.id, e.title, e.description, e.bank_ids, e.question_count, "
    "e.duration_minutes, e.shuffle_questions, e.shuffle_options, "
    "e.explanation_mode, e.show_result, e.pass_percent, e.max_attempts, "
    "e.opens_at, e.closes_at, e.status, e.created_by, e.created_at, "
    "e.updated_at, e.allow_section_selection, e.excluded_categories, "
    "e.question_seconds"
)
_EXAM_COUNT_COLUMNS = (
    "(SELECT COUNT(*) FROM online_exam_attempts a WHERE a.exam_id = e.id), "
    "(SELECT COUNT(*) FROM online_exam_attempts a WHERE a.exam_id = e.id "
    " AND a.user_id = %s AND (a.submitted_at IS NOT NULL "
    " OR a.expires_at IS NULL OR a.expires_at > NOW())), "
    "(SELECT a.id FROM online_exam_attempts a WHERE a.exam_id = e.id "
    " AND a.user_id = %s AND a.submitted_at IS NULL "
    " AND (a.expires_at IS NULL OR a.expires_at > NOW()) "
    " ORDER BY a.id DESC LIMIT 1), "
    "(SELECT COUNT(*) FROM questions q "
    " WHERE COALESCE(q.q_type, 'mcq') IN ('mcq', 'written') "
    " AND COALESCE(BTRIM(q.question), '') <> '' "
    " AND LOWER(BTRIM(COALESCE(q.category, ''))) NOT IN "
    "     (SELECT LOWER(value) FROM jsonb_array_elements_text("
    "        COALESCE(e.excluded_categories, '[]'::jsonb))) "
    " AND (COALESCE(jsonb_array_length(e.bank_ids), 0) = 0 "
    "      OR q.bank_id IN (SELECT (value)::int "
    "                       FROM jsonb_array_elements_text(e.bank_ids))))"
)


def _exam_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware_dt(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso_dt(value) -> Optional[str]:
    aware = _aware_dt(value)
    return aware.isoformat() if aware else None


def _json_list(value) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _json_dict(value) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _can_manage_exams(user: Dict[str, Any]) -> bool:
    return bool(
        user.get("role") == "owner"
        or user.get("can_manage_online_exams", False)
    )


def _require_exam_manager(user: Dict[str, Any]):
    if not _can_manage_exams(user):
        raise HTTPException(
            status_code=403,
            detail="لا تملك صلاحية إدارة الاختبارات الإلكترونية.",
        )


def _exam_dict(row, manager: bool, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _exam_now()
    opens_at = _aware_dt(row[12])
    closes_at = _aware_dt(row[13])
    status = row[14] or "draft"
    max_attempts = int(row[11] or 0)
    attempts_used = int(row[22] or 0) if len(row) > 22 and row[22] is not None else 0
    active_attempt_id = row[23] if len(row) > 23 else None

    can_start = True
    reason = None
    reason_code = None
    if active_attempt_id:
        can_start = True  # resuming the running attempt
    elif status != "published":
        can_start = False
        if status == "closed":
            reason, reason_code = "هذا الاختبار موقوف حاليًا.", "closed"
        else:
            reason, reason_code = "هذا الاختبار غير منشور بعد.", "not_published"
    # Published exams are always available: no opening/closing
    # schedule and no attempt limit (Hazem's model for practice).

    requested_count = int(row[4] or 0)
    if requested_count < 0:
        requested_count = 0
    available_count = (
        int(row[24] or 0) if len(row) > 24 and row[24] is not None else None
    )
    effective_count = (
        min(requested_count, available_count)
        if requested_count > 0 and available_count is not None
        else (requested_count if requested_count > 0 else available_count)
    )
    exam = {
        "id": row[0],
        "title": row[1],
        "description": row[2] or "",
        # 0 means every question in the selected bank(s).
        "question_count": requested_count,
        "available_question_count": available_count,
        "effective_question_count": effective_count,
        "duration_minutes": int(row[5] or 0),
        "shuffle_questions": bool(row[6]),
        "shuffle_options": bool(row[7]),
        "explanation_mode": row[8] or "after_submit",
        "show_result": bool(row[9]),
        "pass_percent": float(row[10]) if row[10] is not None else 50.0,
        "max_attempts": 0,
        "opens_at": None,
        "closes_at": None,
        "status": status,
        "allow_section_selection": bool(row[18]) if len(row) > 18 and row[18] is not None else True,
        "excluded_categories": [str(v) for v in _json_list(row[19])] if len(row) > 19 else [],
        "question_seconds": int(row[20] or 0) if len(row) > 20 else 0,
        "created_at": _iso_dt(row[16]),
        "updated_at": _iso_dt(row[17]),
        "attempts_used": attempts_used,
        "active_attempt_id": active_attempt_id,
        "can_start": can_start,
        "reason": reason,
        "reason_code": reason_code,
    }
    if manager:
        bank_ids = []
        for value in _json_list(row[3]):
            try:
                bank_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        exam["bank_ids"] = bank_ids
        exam["created_by"] = row[15]
        exam["attempts_count"] = (
            int(row[21] or 0) if len(row) > 21 and row[21] is not None else 0
        )
    return exam


def _clean_category_names(values) -> List[str]:
    cleaned = []
    for value in values or []:
        if not isinstance(value, str):
            raise HTTPException(status_code=400, detail="قائمة التصنيفات غير صالحة.")
        name = value.strip()
        if len(name) > 200:
            raise HTTPException(status_code=400, detail="اسم التصنيف طويل جداً.")
        if name and name.casefold() not in {c.casefold() for c in cleaned}:
            cleaned.append(name)
    if len(cleaned) > 200:
        raise HTTPException(status_code=400, detail="عدد التصنيفات المستبعدة كبير جداً.")
    return cleaned


def _validate_exam_payload(req: OnlineExamSaveReq, cursor) -> Dict[str, Any]:
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="يرجى إدخال عنوان الاختبار.")
    if len(title) > 200:
        raise HTTPException(status_code=400, detail="عنوان الاختبار طويل جداً (200 حرف كحد أقصى).")
    description = (req.description or "").strip()
    if len(description) > 2000:
        raise HTTPException(status_code=400, detail="وصف الاختبار طويل جداً (2000 حرف كحد أقصى).")

    bank_ids: List[int] = []
    for value in req.bank_ids or []:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise HTTPException(status_code=400, detail="قائمة البنوك غير صالحة.")
        if value not in bank_ids:
            bank_ids.append(value)
    if len(bank_ids) > 100:
        raise HTTPException(status_code=400, detail="عدد البنوك المختارة كبير جداً.")
    if bank_ids:
        cursor.execute("SELECT id FROM banks WHERE id = ANY(%s)", (bank_ids,))
        found = {row[0] for row in cursor.fetchall()}
        missing = [bank_id for bank_id in bank_ids if bank_id not in found]
        if missing:
            raise HTTPException(
                status_code=400,
                detail="بعض البنوك المختارة غير موجودة. حدّث القائمة ثم حاول مرة أخرى.",
            )

    def _bounded_int(value, label, maximum):
        if isinstance(value, bool) or not isinstance(value, int):
            raise HTTPException(status_code=400, detail=f"قيمة «{label}» غير صالحة.")
        if value < 0 or value > maximum:
            raise HTTPException(
                status_code=400,
                detail=f"قيمة «{label}» يجب أن تكون بين 0 و{maximum}.",
            )
        return value

    raw_count = req.question_count
    question_count = (
        0 if raw_count is None or (isinstance(raw_count, int)
                                   and not isinstance(raw_count, bool)
                                   and raw_count <= 0)
        else _bounded_int(raw_count, "عدد الأسئلة", 100000)
    )
    duration_minutes = _bounded_int(req.duration_minutes, "مدة الاختبار بالدقائق", 1440)
    question_seconds = _bounded_int(req.question_seconds, "مدة السؤال بالثواني", 3600)
    max_attempts = 0  # attempts are always unlimited

    pass_percent = req.pass_percent
    if (
        isinstance(pass_percent, bool)
        or not isinstance(pass_percent, (int, float))
        or not math.isfinite(float(pass_percent))
        or float(pass_percent) < 0
        or float(pass_percent) > 100
    ):
        raise HTTPException(
            status_code=400,
            detail="نسبة النجاح يجب أن تكون بين 0 و100.",
        )

    explanation_mode = (req.explanation_mode or "").strip().lower()
    if explanation_mode not in _EXAM_EXPLANATION_MODES:
        raise HTTPException(status_code=400, detail="طريقة عرض الشرح غير صالحة.")
    status = (req.status or "").strip().lower()
    if status not in _EXAM_STATUSES:
        raise HTTPException(status_code=400, detail="حالة الاختبار غير صالحة.")

    opens_at = None
    closes_at = None
    return {
        "title": title,
        "description": description,
        "bank_ids": bank_ids,
        "question_count": question_count,
        "duration_minutes": duration_minutes,
        "question_seconds": question_seconds,
        "shuffle_questions": bool(req.shuffle_questions),
        "shuffle_options": bool(req.shuffle_options),
        "explanation_mode": explanation_mode,
        "show_result": bool(req.show_result),
        "pass_percent": float(pass_percent),
        "max_attempts": 0,
        "opens_at": opens_at,
        "closes_at": closes_at,
        "status": status,
        "allow_section_selection": bool(req.allow_section_selection),
        "excluded_categories": _clean_category_names(req.excluded_categories),
    }


def _fetch_exam_row(cursor, exam_id: int, user_id: int):
    cursor.execute(
        f"SELECT {_EXAM_COLUMNS}, {_EXAM_COUNT_COLUMNS} "
        "FROM online_exams e WHERE e.id = %s",
        (user_id, user_id, exam_id),
    )
    return cursor.fetchone()


@app.get("/api/exams")
@app.get("/exams")
def list_online_exams(x_telegram_init_data: str = Header(default="")):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    manager = _can_manage_exams(user)
    now = _exam_now()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            if manager:
                c.execute(
                    f"SELECT {_EXAM_COLUMNS}, {_EXAM_COUNT_COLUMNS} "
                    "FROM online_exams e ORDER BY e.id DESC",
                    (user["user_id"], user["user_id"]),
                )
            else:
                # Regular users never see attempts_count: skip that
                # subquery so their list stays light.
                student_counts = _EXAM_COUNT_COLUMNS.replace(
                    "(SELECT COUNT(*) FROM online_exam_attempts a WHERE a.exam_id = e.id), ",
                    "0, ", 1)
                c.execute(
                    f"SELECT {_EXAM_COLUMNS}, {student_counts} "
                    "FROM online_exams e WHERE e.status IN ('published', 'closed') "
                    "ORDER BY e.id DESC",
                    (user["user_id"], user["user_id"]),
                )
            rows = c.fetchall()
    return [_exam_dict(row, manager, now) for row in rows]


@app.post("/api/exams")
@app.post("/exams")
def create_online_exam(
    req: OnlineExamSaveReq,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    with PooledConn() as conn:
        with conn.cursor() as c:
            data = _validate_exam_payload(req, c)
            c.execute(
                """INSERT INTO online_exams
                   (title, description, bank_ids, question_count, duration_minutes,
                    shuffle_questions, shuffle_options, explanation_mode, show_result,
                    pass_percent, max_attempts, opens_at, closes_at, status,
                    allow_section_selection, excluded_categories, question_seconds,
                    created_by)
                   VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                   RETURNING id""",
                (
                    data["title"], data["description"],
                    json.dumps(data["bank_ids"]), data["question_count"],
                    data["duration_minutes"], data["shuffle_questions"],
                    data["shuffle_options"], data["explanation_mode"],
                    data["show_result"], data["pass_percent"],
                    data["max_attempts"], data["opens_at"], data["closes_at"],
                    data["status"], data["allow_section_selection"],
                    json.dumps(data["excluded_categories"], ensure_ascii=False),
                    data["question_seconds"], user["user_id"],
                ),
            )
            exam_id = c.fetchone()[0]
            row = _fetch_exam_row(c, exam_id, user["user_id"])
        conn.commit()
    exam = _exam_dict(row, manager=True)
    write_audit_log(user, "create_online_exam", f"أنشأ اختباراً إلكترونياً «{exam['title']}».")
    return {**exam, "exam": exam}


@app.put("/api/exams/{exam_id}")
@app.put("/exams/{exam_id}")
def update_online_exam(
    exam_id: int,
    req: OnlineExamSaveReq,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    with PooledConn() as conn:
        with conn.cursor() as c:
            data = _validate_exam_payload(req, c)
            c.execute(
                """UPDATE online_exams SET title = %s, description = %s,
                       bank_ids = %s::jsonb, question_count = %s,
                       duration_minutes = %s, shuffle_questions = %s,
                       shuffle_options = %s, explanation_mode = %s,
                       show_result = %s, pass_percent = %s, max_attempts = %s,
                       opens_at = %s, closes_at = %s, status = %s,
                       allow_section_selection = %s, excluded_categories = %s::jsonb,
                       question_seconds = %s, updated_at = NOW()
                   WHERE id = %s RETURNING id""",
                (
                    data["title"], data["description"],
                    json.dumps(data["bank_ids"]), data["question_count"],
                    data["duration_minutes"], data["shuffle_questions"],
                    data["shuffle_options"], data["explanation_mode"],
                    data["show_result"], data["pass_percent"],
                    data["max_attempts"], data["opens_at"], data["closes_at"],
                    data["status"], data["allow_section_selection"],
                    json.dumps(data["excluded_categories"], ensure_ascii=False),
                    data["question_seconds"], exam_id,
                ),
            )
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            row = _fetch_exam_row(c, exam_id, user["user_id"])
        conn.commit()
    exam = _exam_dict(row, manager=True)
    write_audit_log(user, "update_online_exam", f"عدّل الاختبار الإلكتروني «{exam['title']}».")
    return {**exam, "exam": exam}


@app.delete("/api/exams/{exam_id}")
@app.delete("/exams/{exam_id}")
def delete_online_exam(
    exam_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "DELETE FROM online_exams WHERE id = %s RETURNING title",
                (exam_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
        conn.commit()
    write_audit_log(user, "delete_online_exam", f"حذف الاختبار الإلكتروني «{row[0]}» وجميع محاولاته.")
    return {"status": "ok", "id": exam_id, "deleted": True}


@app.patch("/api/exams/{exam_id}/status")
@app.patch("/exams/{exam_id}/status")
def set_online_exam_status(
    exam_id: int,
    req: OnlineExamStatusReq,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    status = (req.status or "").strip().lower()
    if status not in _EXAM_STATUSES:
        raise HTTPException(status_code=400, detail="حالة الاختبار غير صالحة.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE online_exams SET status = %s, updated_at = NOW()
                   WHERE id = %s RETURNING id""",
                (status, exam_id),
            )
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            row = _fetch_exam_row(c, exam_id, user["user_id"])
        conn.commit()
    exam = _exam_dict(row, manager=True)
    write_audit_log(user, "set_online_exam_status", f"غيّر حالة الاختبار الإلكتروني «{exam['title']}» إلى {status}.")
    return {**exam, "exam": exam}



def _exam_bank_ids(row):
    return [
        int(value) for value in _json_list(row[3])
        if isinstance(value, int) and not isinstance(value, bool)
    ]


_exam_rows_cache = {}
_EXAM_ROWS_CACHE_TTL = 45.0


def _fetch_exam_question_rows(cursor, bank_ids):
    """All rows (titles included) in bank order, for section building.

    The setup flow fetches the same bank three times in seconds
    (sections -> preview-count -> start); for a ~2160-question bank
    each fetch is a remote round-trip of every row. Cache large
    banks briefly so the sequence after the first fetch is local.
    Small banks always read fresh (and tests stay deterministic).
    """
    cache_key = tuple(sorted(int(b) for b in (bank_ids or [])))
    hit = _exam_rows_cache.get(cache_key)
    if hit and time.monotonic() - hit[0] < _EXAM_ROWS_CACHE_TTL:
        return list(hit[1])
    sql = (
        "SELECT q.id, q.bank_id, q.question, q.opt1, q.opt2, q.opt3, "
        "q.opt4, q.options_json, q.correct_idx, q.explanation, q.q_type, "
        "q.category, q.written_answer, b.name FROM questions q "
        "LEFT JOIN banks b ON b.id = q.bank_id "
        "WHERE COALESCE(q.q_type, 'mcq') IN ('mcq', 'written', 'title')"
    )
    if bank_ids:
        cursor.execute(
            sql + " AND q.bank_id = ANY(%s) ORDER BY q.bank_id, q.position, q.id",
            (bank_ids,),
        )
    else:
        cursor.execute(sql + " ORDER BY q.bank_id, q.position, q.id")
    rows = cursor.fetchall()
    if len(rows) > 300:
        if len(_exam_rows_cache) > 8:
            _exam_rows_cache.clear()
        _exam_rows_cache[cache_key] = (time.monotonic(), list(rows))
    return rows


def _exam_sections(rows):
    """Group question rows under their preceding title row, per bank.

    Returns (sections, rows_by_key). A section key is
    "bank_id:title_id" ("bank_id:0" for questions before any title).
    Only sections holding at least one usable question are listed.
    """
    sections = []
    by_key = {}
    current_key = {}
    current_title = {}
    bank_names = {}
    for row in rows:
        bank_id = row[1]
        bank_names[bank_id] = row[13] or ""
        q_type = (row[10] or "mcq").strip().lower()
        if q_type == "title":
            title = (row[2] or "").strip()
            if title:
                current_key[bank_id] = f"{bank_id}:{row[0]}"
                current_title[bank_id] = title
            continue
        if q_type not in ("mcq", "written") or not (row[2] or "").strip():
            continue
        key = current_key.get(bank_id) or f"{bank_id}:0"
        if key not in by_key:
            by_key[key] = []
            sections.append({
                "key": key,
                "bank_id": bank_id,
                "bank_name": bank_names.get(bank_id) or "",
                "title": current_title.get(bank_id) or "أسئلة بدون عنوان",
                "question_count": 0,
            })
        by_key[key].append(row)
        sections[-1]["question_count"] = len(by_key[key]) if sections[-1]["key"] == key else sections[-1]["question_count"]
    for section in sections:
        section["question_count"] = len(by_key[section["key"]])
    return sections, by_key



def _exam_categories(rows, excluded):
    excluded_folded = {str(v).strip().casefold() for v in excluded or []}
    counts = {}
    order = []
    for row in rows:
        q_type = (row[10] or "mcq").strip().lower()
        if q_type not in ("mcq", "written") or not (row[2] or "").strip():
            continue
        name = (row[11] or "").strip()
        existing = next(
            (known for known in order if known.casefold() == name.casefold()),
            None,
        )
        if existing is None:
            counts[name] = 0
            order.append(name)
            existing = name
        counts[existing] += 1
    return [{
        "name": name,
        "label": name or "بدون تصنيف",
        "question_count": counts[name],
        "excluded": name.casefold() in excluded_folded,
    } for name in order]


def _filter_exam_rows_by_category(rows, excluded):
    excluded_folded = {str(v).strip().casefold() for v in excluded or []}
    if not excluded_folded:
        return rows
    return [
        row for row in rows
        if (row[10] or "mcq").strip().lower() == "title"
        or (row[11] or "").strip().casefold() not in excluded_folded
    ]


@app.get("/api/exam-categories")
@app.get("/exam-categories")
def list_exam_categories(
    bank_ids: str = "",
    x_telegram_init_data: str = Header(default=""),
):
    """Categories with counts for the admin form (managers only)."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    parsed = []
    for part in (bank_ids or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0 and int(part) not in parsed:
            parsed.append(int(part))
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            rows = _fetch_exam_question_rows(c, parsed)
    return {"categories": _exam_categories(rows, [])}



@app.get("/api/exams/{exam_id}/sections")
@app.get("/exams/{exam_id}/sections")
def list_online_exam_sections(
    exam_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    manager = _can_manage_exams(user)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            row = _fetch_exam_row(c, exam_id, user["user_id"])
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            exam = _exam_dict(row, manager)
            if not manager and exam["status"] != "published":
                raise HTTPException(status_code=403, detail="هذا الاختبار غير متاح حالياً.")
            rows = _fetch_exam_question_rows(c, _exam_bank_ids(row))
    categories = _exam_categories(rows, exam["excluded_categories"])
    if not exam["allow_section_selection"]:
        return {"allow_section_selection": False, "sections": [],
                "categories": categories}
    visible_rows = _filter_exam_rows_by_category(
        rows, exam["excluded_categories"])
    sections, _ = _exam_sections(visible_rows)
    # Categories scoped to the chosen lecture: each section carries
    # only its own categories with counts inside that section, so
    # picking a lecture never shows whole-bank category counts.
    _, all_rows_by_key = _exam_sections(rows)
    for section in sections:
        section["categories"] = _exam_categories(
            all_rows_by_key.get(section["key"], []),
            exam["excluded_categories"])
    return {"allow_section_selection": True, "sections": sections,
            "categories": categories}


class ExamPreviewReq(BaseModel):
    section_key: Optional[str] = None
    excluded_categories: List[str] = Field(default_factory=list)


@app.post("/api/exams/{exam_id}/preview-count")
@app.post("/exams/{exam_id}/preview-count")
def preview_online_exam_count(
    exam_id: int,
    req: ExamPreviewReq,
    x_telegram_init_data: str = Header(default=""),
):
    """Live question count for the chosen lecture + categories."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    manager = _can_manage_exams(user)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            row = _fetch_exam_row(c, exam_id, user["user_id"])
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            exam = _exam_dict(row, manager)
            if not manager and exam["status"] != "published":
                raise HTTPException(status_code=403, detail="هذا الاختبار غير متاح حالياً.")
            rows = _fetch_exam_question_rows(c, _exam_bank_ids(row))
    excluded = list(exam["excluded_categories"]) + _clean_category_names(
        req.excluded_categories)
    section_key = (req.section_key or "").strip()
    if section_key:
        if not exam["allow_section_selection"]:
            raise HTTPException(status_code=400, detail="اختيار المحاضرة أو العنوان غير مفعّل في هذا الاختبار.")
        _, rows_by_key = _exam_sections(rows)
        if section_key not in rows_by_key:
            raise HTTPException(status_code=400, detail="المحاضرة أو العنوان المختار غير موجود. حدّث القائمة ثم حاول مرة أخرى.")
        rows = rows_by_key[section_key]
    rows = _filter_exam_rows_by_category(rows, excluded)
    snapshot = _build_exam_snapshot(rows, False, False, 0)
    available = len(snapshot)
    requested = exam["question_count"]
    effective = min(requested, available) if requested > 0 else available
    return {"available_question_count": available,
            "effective_question_count": effective}


@app.get("/api/exams/history")
@app.get("/exams/history")
def list_own_exam_history(
    x_telegram_init_data: str = Header(default=""),
):
    """The signed-in user's own past attempts, newest first."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT a.id, a.exam_id, e.title, a.section_title,
                          a.excluded_categories, a.score, a.total_mcq,
                          a.percent, a.passed, a.started_at, a.submitted_at,
                          a.question_seconds, e.show_result, e.status
                   FROM online_exam_attempts a
                   JOIN online_exams e ON e.id = a.exam_id
                   WHERE a.user_id = %s
                   ORDER BY a.id DESC LIMIT 100""",
                (user["user_id"],),
            )
            rows = c.fetchall()
    history = []
    for row in rows:
        started, submitted = _aware_dt(row[9]), _aware_dt(row[10])
        taken = None
        if started and submitted:
            taken = max(0, int((submitted - started).total_seconds()))
        show = bool(row[12])
        history.append({
            "attempt_id": row[0],
            "exam_id": row[1],
            "exam_title": row[2] or "",
            "section_title": row[3] or "",
            "excluded_categories": [str(v) for v in _json_list(row[4])],
            "score": row[5] if show else None,
            "total_mcq": row[6] if show else None,
            "percent": (float(row[7]) if row[7] is not None else None) if show else None,
            "passed": row[8] if show else None,
            "started_at": _iso_dt(row[9]),
            "submitted_at": _iso_dt(row[10]),
            "duration_seconds": taken,
            "question_seconds": int(row[11] or 0),
            "exam_status": row[13],
            "submitted": submitted is not None,
        })
    return {"history": history}



def _build_exam_snapshot(rows, shuffle_questions, shuffle_options, question_count):
    """rows: questions columns (id, bank_id, question, opt1..4,
    options_json, correct_idx, explanation, q_type, category,
    written_answer). Invalid MCQs are skipped, titles never reach here."""
    snapshot = []
    for row in rows:
        q_type = (row[10] or "mcq").strip().lower()
        if q_type not in ("mcq", "written"):
            continue
        text = (row[2] or "").strip()
        if not text:
            continue
        if q_type == "written":
            snapshot.append({
                "id": row[0],
                "bank_id": row[1],
                "type": "written",
                "text": text,
                "options": [],
                "correct_index": None,
                "explanation": (row[9] or "").strip(),
                "category": (row[11] or "").strip(),
                "written_answer": (row[12] or "").strip(),
            })
            continue
        options = unpack_row_options((row[3], row[4], row[5], row[6], row[7]))
        correct_idx = row[8]
        if len(options) < 2 or not isinstance(correct_idx, int) \
                or isinstance(correct_idx, bool) \
                or not (0 <= correct_idx < len(options)):
            continue
        indexed = list(enumerate(options))
        if shuffle_options:
            random.shuffle(indexed)
        shuffled_options = [option for _, option in indexed]
        remapped_correct = next(
            new_index for new_index, (old_index, _) in enumerate(indexed)
            if old_index == correct_idx
        )
        snapshot.append({
            "id": row[0],
            "bank_id": row[1],
            "type": "mcq",
            "text": text,
            "options": shuffled_options,
            "correct_index": remapped_correct,
            "explanation": (row[9] or "").strip(),
            "category": (row[11] or "").strip(),
            "written_answer": "",
        })
    if shuffle_questions:
        random.shuffle(snapshot)
    if question_count and question_count > 0:
        snapshot = snapshot[:question_count]
    return snapshot


def _public_exam_questions(snapshot, explanation_mode="after_submit") -> List[Dict[str, Any]]:
    # Hazem's rule: the correct answer and correct/wrong state show
    # instantly in every explanation mode, so the answer key always
    # reaches the client. Only the explanation text follows the mode:
    # immediate here, deferred to review, or never sent.
    questions = []
    for question in snapshot:
        item = {
            "id": question.get("id"),
            "type": question.get("type") or "mcq",
            "text": question.get("text") or "",
            "options": list(question.get("options") or []),
            "category": question.get("category") or "",
            "correct_index": question.get("correct_index"),
            "written_answer": question.get("written_answer") or "",
            "explanation": ((question.get("explanation") or "")
                            if explanation_mode == "after_question" else ""),
        }
        questions.append(item)
    return questions


def _normalize_exam_answers(raw) -> Dict[str, Dict[str, Any]]:
    answers: Dict[str, Dict[str, Any]] = {}
    for key, value in _json_dict(raw).items():
        if not isinstance(value, dict):
            continue
        selected = value.get("selected_index")
        if isinstance(selected, bool) or not isinstance(selected, int):
            selected = None
        text = value.get("text")
        answers[str(key)] = {
            "selected_index": selected,
            "text": text if isinstance(text, str) else None,
        }
    return answers


def _exam_answers_list(snapshot, answers) -> List[Dict[str, Any]]:
    result = []
    for question in snapshot:
        answer = answers.get(str(question.get("id")))
        if answer is None:
            continue
        result.append({
            "question_id": question.get("id"),
            "selected_index": answer.get("selected_index"),
            "text": answer.get("text"),
        })
    return result


def _merge_exam_answers(snapshot, current, items) -> Dict[str, Dict[str, Any]]:
    by_id = {question.get("id"): question for question in snapshot}
    merged = dict(current)
    for item in items or []:
        question = by_id.get(item.question_id)
        if question is None:
            raise HTTPException(status_code=400, detail="أحد الأسئلة المرسلة لا ينتمي إلى هذه المحاولة.")
        if (question.get("type") or "mcq") == "written":
            text = item.text if isinstance(item.text, str) else ""
            if len(text) > 10000:
                raise HTTPException(status_code=400, detail="الإجابة المقالية طويلة جداً.")
            merged[str(item.question_id)] = {
                "selected_index": None,
                "text": text,
            }
        else:
            selected = item.selected_index
            if selected is not None and (
                isinstance(selected, bool)
                or not isinstance(selected, int)
                or not (0 <= selected < len(question.get("options") or []))
            ):
                raise HTTPException(status_code=400, detail="اختيار الإجابة غير صالح.")
            merged[str(item.question_id)] = {
                "selected_index": selected,
                "text": None,
            }
    return merged


def _score_exam_attempt(snapshot, answers, pass_percent):
    total_mcq = 0
    score = 0
    for question in snapshot:
        answer = answers.get(str(question.get("id"))) or {}
        if (question.get("type") or "mcq") == "written":
            # Self-assessed after revealing the model answer.
            if answer.get("text") in ("__revealed_correct__", "__revealed_wrong__"):
                total_mcq += 1
                if answer["text"] == "__revealed_correct__":
                    score += 1
            continue
        total_mcq += 1
        if answer.get("selected_index") is not None \
                and answer.get("selected_index") == question.get("correct_index"):
            score += 1
    percent = round(score * 100.0 / total_mcq, 2) if total_mcq else None
    passed = (percent >= float(pass_percent)) if percent is not None else None
    return score, total_mcq, percent, passed


def _exam_review(snapshot, answers, include_explanation=True) -> List[Dict[str, Any]]:
    review = []
    for question in snapshot:
        answer = answers.get(str(question.get("id"))) or {}
        q_type = question.get("type") or "mcq"
        if q_type == "written":
            explanation = question.get("explanation") or "" if include_explanation else ""
            review.append({
                "question_id": question.get("id"),
                "type": "written",
                "text": question.get("text") or "",
                "options": [],
                "selected_index": None,
                "answer_text": "" if str(answer.get("text") or "").startswith("__revealed") else (answer.get("text") or ""),
                "correct_index": None,
                "correct": (True if answer.get("text") == "__revealed_correct__"
                            else False if answer.get("text") == "__revealed_wrong__"
                            else None),
                "explanation": explanation,
                "written_answer": question.get("written_answer") or "",
            })
        else:
            selected = answer.get("selected_index")
            review.append({
                "question_id": question.get("id"),
                "type": "mcq",
                "text": question.get("text") or "",
                "options": list(question.get("options") or []),
                "selected_index": selected,
                "answer_text": None,
                "correct_index": question.get("correct_index"),
                "correct": bool(
                    selected is not None
                    and selected == question.get("correct_index")
                ),
                "explanation": (question.get("explanation") or "") if include_explanation else "",
            })
    return review


def _exam_result_response(attempt, snapshot, answers, include_review=True):
    result = {
        "submitted": True,
        "attempt_id": attempt["id"],
        "exam_id": attempt["exam_id"],
        "submitted_at": _iso_dt(attempt.get("submitted_at")),
    }
    if attempt.get("show_result"):
        result.update({
            "score": attempt.get("score"),
            "total_mcq": attempt.get("total_mcq"),
            "percent": attempt.get("percent"),
            "passed": attempt.get("passed"),
        })
    if include_review:
        result["review"] = _exam_review(
            snapshot, answers,
            include_explanation=attempt.get("explanation_mode") != "never")
    return result


def _attempt_payload(attempt_id, exam, started_at, expires_at, snapshot,
                     answers, resumed=False):
    return {
        "id": attempt_id,
        "exam_id": exam["id"],
        "exam_title": exam["title"],
        "duration_minutes": exam["duration_minutes"],
        "question_seconds": int(exam.get("question_seconds") or 0),
        "current_index": int(exam.get("current_index") or 0),
        "explanation_mode": exam.get("explanation_mode") or "after_submit",
        "show_result": exam["show_result"],
        "started_at": _iso_dt(started_at),
        "expires_at": _iso_dt(expires_at),
        "submitted_at": None,
        "resumed": bool(resumed),
        "questions": _public_exam_questions(
            snapshot, exam.get("explanation_mode") or "after_submit"),
        "answers": _exam_answers_list(snapshot, answers),
    }


@app.post("/api/exams/{exam_id}/attempts")
@app.post("/exams/{exam_id}/attempts")
def start_online_exam_attempt(
    exam_id: int,
    x_telegram_init_data: str = Header(default=""),
    req: Optional[ExamStartReq] = None,
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    manager = _can_manage_exams(user)
    now = _exam_now()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                f"SELECT {_EXAM_COLUMNS}, 0, 0, NULL, 0 FROM online_exams e "
                "WHERE e.id = %s FOR UPDATE OF e",
                (exam_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            exam = _exam_dict(row, manager, now)

            c.execute(
                """SELECT id, started_at, expires_at, questions_snapshot, answers,
                          question_seconds, current_index
                   FROM online_exam_attempts
                   WHERE exam_id = %s AND user_id = %s AND submitted_at IS NULL
                     AND (expires_at IS NULL OR expires_at > NOW())
                   ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                (exam_id, user["user_id"]),
            )
            active = c.fetchone()
            if active:
                snapshot = _json_list(active[3])
                answers = _normalize_exam_answers(active[4])
                attempt = _attempt_payload(
                    active[0],
                    {**exam, "question_seconds": int(active[5] or 0) if len(active) > 5 else exam["question_seconds"],
                     "current_index": int(active[6] or 0) if len(active) > 6 else 0},
                    active[1], active[2], snapshot, answers,
                    resumed=True,
                )
                return {"attempt": attempt}

            # A running attempt above resumes even if the exam was
            # closed/unpublished meanwhile; new attempts need it open.
            if exam["status"] != "published":
                raise HTTPException(status_code=403, detail="هذا الاختبار غير متاح حالياً.")
            bank_ids = _exam_bank_ids(row)
            question_rows = _fetch_exam_question_rows(c, bank_ids)
            user_excluded = _clean_category_names(
                req.excluded_categories if req else [])
            section_key = (req.section_key or "").strip() if req else ""
            section_title = ""
            if section_key:
                if not exam["allow_section_selection"]:
                    raise HTTPException(
                        status_code=400,
                        detail="اختيار المحاضرة أو العنوان غير مفعّل في هذا الاختبار.",
                    )
                sections_list, rows_by_key = _exam_sections(question_rows)
                if section_key not in rows_by_key:
                    raise HTTPException(
                        status_code=400,
                        detail="المحاضرة أو العنوان المختار غير موجود. حدّث القائمة ثم حاول مرة أخرى.",
                    )
                question_rows = rows_by_key[section_key]
                section_title = next(
                    (sec["title"] for sec in sections_list
                     if sec["key"] == section_key), "")
            question_rows = _filter_exam_rows_by_category(
                question_rows,
                list(exam["excluded_categories"]) + user_excluded,
            )
            snapshot = _build_exam_snapshot(
                question_rows,
                exam["shuffle_questions"],
                exam["shuffle_options"],
                exam["question_count"],
            )
            if not snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="لا توجد أسئلة متاحة في هذا الاختبار حالياً.",
                )
            chosen_duration = exam["duration_minutes"]
            if req is not None and req.duration_minutes is not None:
                if isinstance(req.duration_minutes, bool) or not isinstance(req.duration_minutes, int) or req.duration_minutes < 0 or req.duration_minutes > 1440:
                    raise HTTPException(status_code=400, detail="مدة المحاولة غير صالحة.")
                chosen_duration = req.duration_minutes
            chosen_question_seconds = exam["question_seconds"]
            if req is not None and req.question_seconds is not None:
                if isinstance(req.question_seconds, bool) or not isinstance(req.question_seconds, int) or req.question_seconds < 0 or req.question_seconds > 3600:
                    raise HTTPException(status_code=400, detail="مدة السؤال غير صالحة.")
                chosen_question_seconds = req.question_seconds
            exam = {**exam, "duration_minutes": chosen_duration,
                    "question_seconds": chosen_question_seconds}
            expires_at = (
                now + timedelta(minutes=chosen_duration)
                if chosen_duration > 0 else None
            )
            c.execute(
                """INSERT INTO online_exam_attempts
                   (exam_id, user_id, user_name, questions_snapshot, answers,
                    started_at, expires_at, question_seconds, section_title,
                    excluded_categories)
                   VALUES (%s, %s, %s, %s::jsonb, '{}'::jsonb, %s, %s, %s, %s,
                           %s::jsonb)
                   RETURNING id, started_at, expires_at""",
                (
                    exam_id, user["user_id"], user.get("name") or "مستخدم",
                    json.dumps(snapshot, ensure_ascii=False), now, expires_at,
                    chosen_question_seconds, section_title,
                    json.dumps(user_excluded, ensure_ascii=False),
                ),
            )
            inserted = c.fetchone()
        conn.commit()
    attempt = _attempt_payload(
        inserted[0], exam, inserted[1], inserted[2], snapshot, {},
    )
    return {"attempt": attempt}


_ATTEMPT_SELECT = (
    "SELECT a.id, a.exam_id, a.user_id, a.user_name, a.questions_snapshot, "
    "a.answers, a.score, a.total_mcq, a.percent, a.passed, a.started_at, "
    "a.submitted_at, a.expires_at, e.title, e.explanation_mode, "
    "e.show_result, e.pass_percent, e.duration_minutes, e.status "
    "FROM online_exam_attempts a JOIN online_exams e ON e.id = a.exam_id "
    "WHERE a.id = %s"
)


def _attempt_row_dict(row) -> Dict[str, Any]:
    return {
        "id": row[0],
        "exam_id": row[1],
        "user_id": row[2],
        "user_name": row[3] or "",
        "score": row[6],
        "total_mcq": row[7],
        "percent": float(row[8]) if row[8] is not None else None,
        "passed": row[9],
        "started_at": row[10],
        "submitted_at": row[11],
        "expires_at": row[12],
        "exam_title": row[13],
        "explanation_mode": row[14] or "after_submit",
        "show_result": bool(row[15]),
        "pass_percent": float(row[16]) if row[16] is not None else 50.0,
        "duration_minutes": int(row[17] or 0),
        "exam_status": row[18],
    }


def _load_own_attempt(cursor, attempt_id: int, user: Dict[str, Any]):
    cursor.execute(_ATTEMPT_SELECT + " FOR UPDATE OF a", (attempt_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="محاولة الاختبار غير موجودة.")
    attempt = _attempt_row_dict(row)
    if int(attempt["user_id"]) != int(user["user_id"]):
        raise HTTPException(status_code=403, detail="هذه المحاولة لا تخصك.")
    return attempt, _json_list(row[4]), _normalize_exam_answers(row[5])


@app.post("/api/exam_attempts/{attempt_id}/answer")
@app.post("/exam_attempts/{attempt_id}/answer")
def answer_exam_attempt(
    attempt_id: int,
    req: ExamAnswerItem,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    now = _exam_now()
    with PooledConn() as conn:
        with conn.cursor() as c:
            attempt, snapshot, answers = _load_own_attempt(c, attempt_id, user)
            if attempt["submitted_at"] is not None:
                raise HTTPException(status_code=409, detail="تم تسليم هذه المحاولة بالفعل.")
            expires_at = _aware_dt(attempt["expires_at"])
            if expires_at and now >= expires_at:
                raise HTTPException(status_code=409, detail="انتهت مدة هذا الاختبار.")
            answers = _merge_exam_answers(snapshot, answers, [req])
            c.execute(
                "UPDATE online_exam_attempts SET answers = %s::jsonb WHERE id = %s",
                (json.dumps(answers, ensure_ascii=False), attempt_id),
            )
        conn.commit()
    question = next(
        q for q in snapshot if q.get("id") == req.question_id
    )
    # An empty answer must not become a peek at the correct answer.
    if (question.get("type") or "mcq") == "written":
        if not (req.text or "").strip():
            return {"saved": True}
    elif req.selected_index is None:
        return {"saved": True}
    if (question.get("type") or "mcq") == "written":
        return {
            "saved": True,
            "correct": (True if req.text == "__revealed_correct__"
                        else False if req.text == "__revealed_wrong__" else None),
            "correct_index": None,
            "explanation": ((question.get("explanation") or "")
                            if attempt.get("explanation_mode") == "after_question" else ""),
            "written_answer": question.get("written_answer") or "",
        }
    return {
        "saved": True,
        "correct": bool(
            req.selected_index is not None
            and req.selected_index == question.get("correct_index")
        ),
        "correct_index": question.get("correct_index"),
        "explanation": ((question.get("explanation") or "")
                        if attempt.get("explanation_mode") == "after_question" else ""),
    }


@app.post("/api/exam_attempts/{attempt_id}/answers")
@app.post("/exam_attempts/{attempt_id}/answers")
def save_exam_answers_batch(
    attempt_id: int,
    req: ExamAnswersBatchReq,
    x_telegram_init_data: str = Header(default=""),
):
    """Compact batched answer save.

    Each single-answer save used to load the whole question snapshot
    (2160 questions) under a row lock and rewrite all answers, so
    rapid answering serialized on the lock and timed out. This merges
    only the changed answers in SQL without touching the snapshot.
    """
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    patch = {}
    for item in req.answers:
        entry = {}
        if item.selected_index is not None:
            entry["selected_index"] = item.selected_index
        if item.text:
            entry["text"] = item.text[:4000]
        if entry:
            patch[str(item.question_id)] = entry
    if not patch:
        return {"saved": True, "count": 0}
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE online_exam_attempts
                   SET answers = COALESCE(answers, '{}'::jsonb) || %s::jsonb
                   WHERE id = %s AND user_id = %s AND submitted_at IS NULL
                     AND (expires_at IS NULL OR expires_at > NOW())
                   RETURNING id""",
                (json.dumps(patch, ensure_ascii=False), attempt_id,
                 user["user_id"]),
            )
            if not c.fetchone():
                raise HTTPException(
                    status_code=409,
                    detail="تعذر حفظ الإجابات: المحاولة غير متاحة أو انتهت مدتها.")
        conn.commit()
    return {"saved": True, "count": len(patch)}


@app.post("/api/exam_attempts/{attempt_id}/submit")
@app.post("/exam_attempts/{attempt_id}/submit")
def submit_exam_attempt(
    attempt_id: int,
    req: ExamSubmitReq = ExamSubmitReq(),
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    now = _exam_now()
    with PooledConn() as conn:
        with conn.cursor() as c:
            attempt, snapshot, answers = _load_own_attempt(c, attempt_id, user)
            if attempt["submitted_at"] is not None:
                # Idempotent: replay the stored result, never re-score.
                if attempt["score"] is None and attempt["total_mcq"] is None:
                    score, total, percent, passed = _score_exam_attempt(
                        snapshot, answers, attempt["pass_percent"],
                    )
                    attempt.update({
                        "score": score, "total_mcq": total,
                        "percent": percent, "passed": passed,
                    })
                return _exam_result_response(attempt, snapshot, answers, req.include_review)
            expires_at = _aware_dt(attempt["expires_at"])
            expired = bool(expires_at and now >= expires_at)
            if not expired:
                answers = _merge_exam_answers(snapshot, answers, req.answers)
            # Expired: submit exactly what was saved before the deadline;
            # answers arriving with this request are ignored.
            score, total_mcq, percent, passed = _score_exam_attempt(
                snapshot, answers, attempt["pass_percent"],
            )
            c.execute(
                """UPDATE online_exam_attempts
                   SET answers = %s::jsonb, score = %s, total_mcq = %s,
                       percent = %s, passed = %s, submitted_at = %s
                   WHERE id = %s AND submitted_at IS NULL""",
                (
                    json.dumps(answers, ensure_ascii=False), score, total_mcq,
                    percent, passed, now, attempt_id,
                ),
            )
        conn.commit()
    attempt.update({
        "score": score,
        "total_mcq": total_mcq,
        "percent": percent,
        "passed": passed,
        "submitted_at": now,
    })
    return _exam_result_response(attempt, snapshot, answers, req.include_review)


@app.get("/api/exam_attempts/{attempt_id}/review")
@app.get("/exam_attempts/{attempt_id}/review")
def review_own_exam_attempt(
    attempt_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn() as conn:
        with conn.cursor() as c:
            attempt, snapshot, answers = _load_own_attempt(c, attempt_id, user)
    if attempt["submitted_at"] is None:
        raise HTTPException(status_code=409, detail="لم تُسلَّم هذه المحاولة بعد.")
    return _exam_result_response(attempt, snapshot, answers)


class ExamProgressReq(BaseModel):
    current_index: int = 0


@app.post("/api/exam_attempts/{attempt_id}/progress")
@app.post("/exam_attempts/{attempt_id}/progress")
def save_exam_attempt_progress(
    attempt_id: int,
    req: ExamProgressReq,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    index = max(0, min(int(req.current_index or 0), 100000))
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE online_exam_attempts SET current_index = %s
                   WHERE id = %s AND user_id = %s AND submitted_at IS NULL
                   RETURNING id""",
                (index, attempt_id, user["user_id"]),
            )
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="محاولة الاختبار غير موجودة.")
        conn.commit()
    return {"saved": True, "current_index": index}


class HistoryDeleteReq(BaseModel):
    all: bool = False
    attempt_ids: list = []


@app.post("/api/exams/history/delete")
@app.post("/exams/history/delete")
def delete_exam_history(
    req: HistoryDeleteReq,
    x_telegram_init_data: str = Header(default=""),
):
    """Delete all or selected attempts, only ever the user's own."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    ids = []
    for value in (req.attempt_ids or [])[:2000]:
        if isinstance(value, bool):
            continue
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not req.all and not ids:
        raise HTTPException(status_code=400, detail="اختر محاولة واحدة على الأقل للحذف.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            if req.all:
                c.execute(
                    """DELETE FROM online_exam_attempts
                       WHERE user_id = %s RETURNING id""",
                    (user["user_id"],),
                )
            else:
                c.execute(
                    """DELETE FROM online_exam_attempts
                       WHERE user_id = %s AND id = ANY(%s) RETURNING id""",
                    (user["user_id"], ids),
                )
            deleted = len(c.fetchall())
        conn.commit()
    return {"deleted": deleted}


@app.delete("/api/exam_attempts/{attempt_id}")
@app.delete("/exam_attempts/{attempt_id}")
def discard_exam_attempt(
    attempt_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    """Delete one of the user's own attempts (pending or history)."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """DELETE FROM online_exam_attempts
                   WHERE id = %s AND user_id = %s
                   RETURNING id""",
                (attempt_id, user["user_id"]),
            )
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="محاولة الاختبار غير موجودة.")
        conn.commit()
    return {"discarded": True}


class SavedQuestionReq(BaseModel):
    question_id: int


def _saved_question_snapshot(row):
    opts = unpack_row_options((row[3], row[4], row[5], row[6], row[7])) \
        if (row[10] or "mcq").strip().lower() == "mcq" else []
    return {
        "id": row[0], "bank_id": row[1], "bank_name": row[13] or "",
        "type": (row[10] or "mcq").strip().lower(),
        "text": (row[2] or "").strip(), "options": opts,
        "correct_index": row[8] if isinstance(row[8], int) and 0 <= row[8] < len(opts) else None,
        "explanation": (row[9] or "").strip(),
        "category": (row[11] or "").strip(),
        "written_answer": (row[12] or "").strip(),
    }


@app.post("/api/saved-questions")
@app.post("/saved-questions")
def save_question(
    req: SavedQuestionReq,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT q.id, q.bank_id, q.question, q.opt1, q.opt2, q.opt3,
                          q.opt4, q.options_json, q.correct_idx, q.explanation,
                          q.q_type, q.category, q.written_answer, b.name
                   FROM questions q LEFT JOIN banks b ON b.id = q.bank_id
                   WHERE q.id = %s AND COALESCE(q.q_type, 'mcq') IN ('mcq', 'written')""",
                (req.question_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="السؤال غير موجود.")
            snapshot = _saved_question_snapshot(row)
            c.execute(
                """INSERT INTO saved_questions
                       (user_id, question_id, bank_id, bank_name, snapshot)
                   VALUES (%s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT (user_id, question_id)
                   DO UPDATE SET snapshot = EXCLUDED.snapshot,
                                 bank_name = EXCLUDED.bank_name
                   RETURNING id""",
                (user["user_id"], req.question_id, snapshot["bank_id"],
                 snapshot["bank_name"],
                 json.dumps(snapshot, ensure_ascii=False)),
            )
            saved_id = c.fetchone()[0]
        conn.commit()
    return {"saved": True, "id": saved_id, "question_id": req.question_id}


class SavedQuizReq(BaseModel):
    question_seconds: int = 0
    duration_minutes: int = 0


@app.post("/api/saved-questions/attempt")
@app.post("/saved-questions/attempt")
def start_saved_questions_quiz(
    req: Optional[SavedQuizReq] = None,
    x_telegram_init_data: str = Header(default=""),
):
    """Start a practice attempt made of the user's saved questions.

    Reuses the normal attempt machinery (runner, feedback, result,
    history) via a per-user hidden exam row, so saved-question
    practice behaves exactly like any other electronic exam.
    """
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    question_seconds = max(0, min(3600, int(req.question_seconds or 0))) if req else 0
    duration_minutes = max(0, min(1440, int(req.duration_minutes or 0))) if req else 0
    now = _exam_now()
    expires_at = now + timedelta(minutes=duration_minutes) if duration_minutes else None
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT snapshot FROM saved_questions WHERE user_id = %s "
                "ORDER BY id DESC LIMIT 2000",
                (user["user_id"],),
            )
            snapshot = []
            for row in c.fetchall():
                snap = _json_dict(row[0])
                if snap.get("text"):
                    snapshot.append(snap)
            if not snapshot:
                raise HTTPException(
                    status_code=400,
                    detail="لا توجد أسئلة محفوظة لبدء اختبار عليها.",
                )
            c.execute(
                """SELECT id FROM online_exams
                   WHERE created_by = %s AND status = 'hidden'
                     AND title = 'الأسئلة المحفوظة'
                   ORDER BY id DESC LIMIT 1""",
                (user["user_id"],),
            )
            found = c.fetchone()
            if found:
                exam_id = found[0]
            else:
                c.execute(
                    """INSERT INTO online_exams
                       (title, description, bank_ids, question_count,
                        duration_minutes, shuffle_questions, shuffle_options,
                        explanation_mode, show_result, pass_percent,
                        max_attempts, status, allow_section_selection,
                        excluded_categories, question_seconds, created_by)
                       VALUES ('الأسئلة المحفوظة', '', '[]'::jsonb, 0, 0,
                               FALSE, FALSE, 'after_question', TRUE, 60,
                               0, 'hidden', FALSE, '[]'::jsonb, 0, %s)
                       RETURNING id""",
                    (user["user_id"],),
                )
                exam_id = c.fetchone()[0]
            c.execute(
                """INSERT INTO online_exam_attempts
                   (exam_id, user_id, user_name, questions_snapshot, answers,
                    started_at, expires_at, question_seconds, section_title,
                    excluded_categories)
                   VALUES (%s, %s, %s, %s::jsonb, '{}'::jsonb, %s, %s, %s,
                           'الأسئلة المحفوظة', '[]'::jsonb)
                   RETURNING id, started_at, expires_at""",
                (
                    exam_id, user["user_id"], user.get("name") or "مستخدم",
                    json.dumps(snapshot, ensure_ascii=False), now,
                    expires_at, question_seconds,
                ),
            )
            inserted = c.fetchone()
        conn.commit()
    exam = {
        "id": exam_id, "title": "الأسئلة المحفوظة",
        "duration_minutes": duration_minutes,
        "question_seconds": question_seconds,
        "explanation_mode": "after_question", "show_result": True,
    }
    attempt = _attempt_payload(
        inserted[0], exam, inserted[1], inserted[2], snapshot, {},
    )
    return {"attempt": attempt}

@app.get("/api/saved-questions")
@app.get("/saved-questions")
def list_saved_questions(
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT question_id, bank_name, snapshot, created_at
                   FROM saved_questions WHERE user_id = %s
                   ORDER BY id DESC LIMIT 2000""",
                (user["user_id"],),
            )
            rows = c.fetchall()
    items = []
    for row in rows:
        snap = _json_dict(row[2])
        items.append({**snap, "question_id": row[0],
                      "bank_name": row[1] or snap.get("bank_name") or "",
                      "saved_at": _iso_dt(row[3])})
    return {"saved_questions": items, "count": len(items)}


@app.delete("/api/saved-questions/{question_id}")
@app.delete("/saved-questions/{question_id}")
def delete_saved_question(
    question_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "DELETE FROM saved_questions WHERE user_id = %s AND question_id = %s RETURNING id",
                (user["user_id"], question_id),
            )
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="السؤال المحفوظ غير موجود.")
        conn.commit()
    return {"deleted": True, "question_id": question_id}



def _saved_export_items(snapshots, bank_rows):
    """Saved-question PDF items: no explanations, ordered by title
    (lecture) first, then category inside each title, both in the
    bank's own agreed order, with a title row before each group."""
    title_of = {}
    title_order = {}
    category_order = {}
    position_of = {}
    current_title = {}
    bank_order = {}
    for row in bank_rows or []:
        bank_id = row[1]
        if bank_id not in bank_order:
            bank_order[bank_id] = len(bank_order)
        q_type = (row[10] or "mcq").strip().lower()
        if q_type == "title":
            title = (row[2] or "").strip()
            if title:
                current_title[bank_id] = title
                title_order.setdefault((bank_id, title), len(title_order))
            continue
        if q_type not in ("mcq", "written"):
            continue
        title = current_title.get(bank_id) or "أسئلة بدون عنوان"
        title_order.setdefault((bank_id, title), len(title_order))
        title_of[row[0]] = title
        category = (row[11] or "").strip()
        category_order.setdefault(
            (bank_id, title, category.casefold()), len(category_order))
        position_of[row[0]] = len(position_of)
    decorated = []
    for snap in snapshots:
        bank_id = snap.get("bank_id")
        title = (snap.get("title") or snap.get("section_title")
                 or title_of.get(snap.get("id")) or "أسئلة بدون عنوان")
        category = (snap.get("category") or "").strip()
        opts = list(snap.get("options") or [])
        item = {
            "id": snap.get("id"), "question": snap.get("text") or "",
            "options": opts,
            "opt1": opts[0] if len(opts) > 0 else "-",
            "opt2": opts[1] if len(opts) > 1 else "-",
            "opt3": opts[2] if len(opts) > 2 else "-",
            "opt4": opts[3] if len(opts) > 3 else "-",
            "correct_idx": snap.get("correct_index") or 0,
            # Saved export never prints explanations, solved or not.
            "explanation": "",
            "q_type": snap.get("type") or "mcq",
            "category": category,
            "written_answer": snap.get("written_answer") or "",
            "title": title,
        }
        key = (
            bank_order.get(bank_id, len(bank_order)),
            title_order.get((bank_id, title), len(title_order)),
            category_order.get(
                (bank_id, title, category.casefold()), len(category_order)),
            position_of.get(snap.get("id"), len(position_of)),
            snap.get("id") or 0,
        )
        decorated.append((key, bank_id, title, item))
    decorated.sort(key=lambda entry: entry[0])
    items = []
    last_group = None
    for _key, bank_id, title, item in decorated:
        group = (bank_id, title)
        if group != last_group:
            items.append({"q_type": "title", "question": title,
                          "options": [], "explanation": "",
                          "category": "", "written_answer": ""})
            last_group = group
        items.append(item)
    return items


@app.post("/api/language")
@app.post("/language")
async def set_language_preference(
    request: Request,
    x_telegram_init_data: str = Header(default=""),
):
    """Persist the Mini App language so bot messages follow it too."""
    user = verify_user(x_telegram_init_data)
    try:
        body = await request.json()
    except Exception:
        body = {}
    lang = _set_user_lang(user["user_id"], (body or {}).get("lang", "en"))
    return {"lang": lang}


@app.post("/api/saved-questions/export-pdf")
@app.post("/saved-questions/export-pdf")
async def export_saved_questions_pdf(
    x_telegram_init_data: str = Header(default=""),
    x_quizbot_lang: str = Header(default="en"),
):
    """Standard-settings solved + unsolved PDFs of saved questions."""
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT snapshot FROM saved_questions WHERE user_id = %s ORDER BY id DESC LIMIT 2000",
                (user["user_id"],),
            )
            rows = c.fetchall()
    if not rows:
        raise HTTPException(status_code=400, detail="لا توجد أسئلة محفوظة لتصديرها.")
    snapshots = [_json_dict(row[0]) for row in rows]
    bank_ids = sorted({snap.get("bank_id") for snap in snapshots
                       if isinstance(snap.get("bank_id"), int)})
    bank_rows = []
    if bank_ids:
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                bank_rows = _fetch_exam_question_rows(c, bank_ids)
    items = _saved_export_items(snapshots, bank_rows)
    question_total = sum(1 for item in items
                         if item.get("q_type") != "title")
    pdf_lang = "ar" if x_quizbot_lang == "ar" else "en"
    saved_title = "الأسئلة المحفوظة" if pdf_lang == "ar" else "Saved Questions"
    solved_bytes = await run_in_threadpool(
        _build_pdf_guarded, user["user_id"],
        saved_title, items, True, {"lang": pdf_lang},
    )
    unsolved_bytes = await run_in_threadpool(
        _build_pdf_guarded, user["user_id"],
        saved_title, items, False, {"lang": pdf_lang},
    )
    bot_app = build_bot_app()
    async with bot_app:
        try:
            await bot_app.bot.send_document(
                chat_id=user["user_id"],
                document=io.BytesIO(solved_bytes),
                filename="saved_questions_solved.pdf",
                caption=(f"الأسئلة المحفوظة، النسخة المحلولة ({question_total} سؤال) بالإعدادات القياسية." if pdf_lang == "ar" else f"Saved Questions, solved version ({question_total} questions), standard settings."),
            )
            await bot_app.bot.send_document(
                chat_id=user["user_id"],
                document=io.BytesIO(unsolved_bytes),
                filename="saved_questions_unsolved.pdf",
                caption=(f"الأسئلة المحفوظة، النسخة غير المحلولة ({question_total} سؤال) بالإعدادات القياسية." if pdf_lang == "ar" else f"Saved Questions, unsolved version ({question_total} questions), standard settings."),
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="تعذر إرسال ملفي PDF إلى محادثتك الخاصة: تأكد من بدء محادثة مع البوت أولاً.",
            ) from exc
    return {"sent": True, "count": question_total, "files": 2}


@app.get("/api/exams/{exam_id}/attempts")
@app.get("/exams/{exam_id}/attempts")
def list_online_exam_attempts(
    exam_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT id FROM online_exams WHERE id = %s", (exam_id,))
            if not c.fetchone():
                raise HTTPException(status_code=404, detail="الاختبار الإلكتروني غير موجود.")
            c.execute(
                """SELECT id, exam_id, user_id, user_name, score, total_mcq,
                          percent, passed, started_at, submitted_at, expires_at
                   FROM online_exam_attempts WHERE exam_id = %s
                   ORDER BY id DESC LIMIT 1000""",
                (exam_id,),
            )
            rows = c.fetchall()
    return [{
        "id": row[0],
        "attempt_id": row[0],
        "exam_id": row[1],
        "user_id": row[2],
        "user_name": row[3] or "",
        "score": row[4],
        "total_mcq": row[5],
        "percent": float(row[6]) if row[6] is not None else None,
        "passed": row[7],
        "started_at": _iso_dt(row[8]),
        "submitted_at": _iso_dt(row[9]),
        "expires_at": _iso_dt(row[10]),
    } for row in rows]


@app.get("/api/exam_attempts/{attempt_id}")
@app.get("/exam_attempts/{attempt_id}")
def get_online_exam_attempt(
    attempt_id: int,
    x_telegram_init_data: str = Header(default=""),
):
    user = verify_user(x_telegram_init_data)
    _ensure_online_exams_schema()
    _require_exam_manager(user)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(_ATTEMPT_SELECT, (attempt_id,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="محاولة الاختبار غير موجودة.")
    attempt = _attempt_row_dict(row)
    snapshot = _json_list(row[4])
    answers = _normalize_exam_answers(row[5])
    detail = {
        "id": attempt["id"],
        "attempt_id": attempt["id"],
        "exam_id": attempt["exam_id"],
        "exam_title": attempt["exam_title"],
        "user_id": attempt["user_id"],
        "user_name": attempt["user_name"],
        "score": attempt["score"],
        "total_mcq": attempt["total_mcq"],
        "percent": attempt["percent"],
        "passed": attempt["passed"],
        "started_at": _iso_dt(attempt["started_at"]),
        "submitted_at": _iso_dt(attempt["submitted_at"]),
        "expires_at": _iso_dt(attempt["expires_at"]),
        "answers": _exam_answers_list(snapshot, answers),
        "questions": _exam_review(snapshot, answers),
        "review": _exam_review(snapshot, answers),
    }
    return {**detail, "attempt": detail}


@app.post("/api/questions")
@app.post("/questions")
def add_question(req: QuestionCreate, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    bank = get_bank_record(req.bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="البنك غير موجود.")
    require_bank_edit_access(actor, bank)

    q_type = (req.q_type or "mcq").strip().lower()
    if q_type not in ("mcq", "written", "title"):
        q_type = "mcq"

    q_text = (req.question or "").strip()
    if not q_text:
        raise HTTPException(status_code=400, detail="يرجى إدخال النص.")

    category = (req.category or "").strip()
    written_answer = (req.written_answer or "").strip()
    explanation = (req.explanation or "").strip()

    if q_type == "mcq":
        opts = normalize_options_list(req.options, req.opt1, req.opt2, req.opt3, req.opt4)
        if len(opts) < 2:
            raise HTTPException(status_code=400, detail="يجب إدخال خيارين على الأقل.")
        if not (0 <= req.correct_idx < len(opts)):
            raise HTTPException(status_code=400, detail="رقم الخيار الصحيح غير صالح.")
        c_idx = req.correct_idx
    elif q_type == "written":
        opts = []
        c_idx = 0
    else:  # title
        opts = []
        c_idx = 0
        written_answer = ""

    o1, o2, o3, o4 = legacy_four_cols(opts)
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT id FROM banks WHERE id = %s FOR UPDATE", (req.bank_id,))
            c.execute(
                """SELECT id FROM questions
                   WHERE bank_id = %s ORDER BY position ASC, id ASC FOR UPDATE""",
                (req.bank_id,),
            )
            ordered_ids = [row[0] for row in c.fetchall()]
            if req.insert_after_id == 0:
                insert_at = 0
            elif req.insert_after_id is None:
                insert_at = len(ordered_ids)
            else:
                try:
                    insert_at = ordered_ids.index(req.insert_after_id) + 1
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail="العنصر المحدد للإدراج غير موجود في هذا البنك.",
                    ) from exc
            c.execute(
                """INSERT INTO questions
                   (bank_id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation, q_type, category, written_answer)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (
                    req.bank_id,
                    q_text,
                    o1,
                    o2,
                    o3,
                    o4,
                    json.dumps(opts, ensure_ascii=False),
                    c_idx,
                    explanation,
                    q_type,
                    category,
                    written_answer,
                ),
            )
            new_question_id = c.fetchone()[0]
            ordered_ids.insert(insert_at, new_question_id)
            for position, question_id in enumerate(ordered_ids, start=1):
                c.execute(
                    "UPDATE questions SET position = %s WHERE id = %s AND bank_id = %s",
                    (position, question_id, req.bank_id),
                )
        conn.commit()

    label_ar = "عنوان محاضرة" if q_type == "title" else ("سؤالاً مقالياً" if q_type == "written" else "سؤالاً جديداً")
    write_audit_log(actor, "add_question", f"أضاف {label_ar} إلى بنك «{bank['name']}».")
    return {"status": "ok"}


@app.put("/api/questions/{q_id}")
@app.put("/questions/{q_id}")
def update_question(q_id: int, req: QuestionUpdate, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT bank_id FROM questions WHERE id = %s", (q_id,))
            row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="العنصر غير موجود.")
    bank = get_bank_record(row[0])
    if not bank:
        raise HTTPException(status_code=404, detail="بنك السؤال غير موجود.")
    require_bank_edit_access(actor, bank)

    q_type = (req.q_type or "mcq").strip().lower()
    if q_type not in ("mcq", "written", "title"):
        q_type = "mcq"

    q_text = (req.question or "").strip()
    if not q_text:
        raise HTTPException(status_code=400, detail="يرجى إدخال النص.")

    category = (req.category or "").strip()
    written_answer = (req.written_answer or "").strip()
    explanation = (req.explanation or "").strip()

    if q_type == "mcq":
        opts = normalize_options_list(req.options, req.opt1, req.opt2, req.opt3, req.opt4)
        if len(opts) < 2:
            raise HTTPException(status_code=400, detail="يجب إدخال خيارين على الأقل.")
        if not (0 <= req.correct_idx < len(opts)):
            raise HTTPException(status_code=400, detail="رقم الخيار الصحيح غير صالح.")
        c_idx = req.correct_idx
    elif q_type == "written":
        opts = []
        c_idx = 0
    else:
        opts = []
        c_idx = 0
        written_answer = ""

    o1, o2, o3, o4 = legacy_four_cols(opts)
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE questions
                   SET question=%s, opt1=%s, opt2=%s, opt3=%s, opt4=%s, options_json=%s::jsonb,
                       correct_idx=%s, explanation=%s, q_type=%s, category=%s, written_answer=%s
                   WHERE id=%s AND bank_id=%s""",
                (
                    q_text, o1, o2, o3, o4,
                    json.dumps(opts, ensure_ascii=False),
                    c_idx, explanation, q_type, category, written_answer,
                    q_id, bank["id"],
                ),
            )
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=409, detail="تغيّر موضع العنصر. حدّث القائمة ثم أعد المحاولة.")
        conn.commit()

    write_audit_log(actor, "edit_question", f"عدّل عنصراً في بنك «{bank['name'] if bank else q_id}».")
    return {"status": "ok"}


@app.post("/api/questions/{q_id}/move")
@app.post("/questions/{q_id}/move")
def move_question(q_id: int, req: TransferQuestionReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT bank_id FROM questions WHERE id = %s", (q_id,))
            row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="السؤال غير موجود.")

    src_bank = get_bank_record(row[0])
    if not src_bank:
        raise HTTPException(status_code=404, detail="بنك السؤال المصدر غير موجود.")
    dst_bank = get_bank_record(req.target_bank_id)
    if not dst_bank:
        raise HTTPException(status_code=404, detail="البنك الهدف غير موجود.")
    require_bank_edit_access(actor, src_bank)
    require_bank_edit_access(actor, dst_bank)

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE questions SET bank_id = %s, position = nextval('question_order_seq')
                   WHERE id = %s AND bank_id = %s""",
                (req.target_bank_id, q_id, src_bank["id"]),
            )
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=409, detail="تغيّر موضع السؤال. حدّث القائمة ثم أعد المحاولة.")
        conn.commit()

    write_audit_log(
        actor,
        "move_question",
        f"نقل عنصراً من بنك «{src_bank['name'] if src_bank else ''}» إلى بنك «{dst_bank['name']}».",
    )
    return {"status": "ok"}


@app.post("/api/questions/{q_id}/copy")
@app.post("/questions/{q_id}/copy")
def copy_question(q_id: int, req: TransferQuestionReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT bank_id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation,
                          COALESCE(q_type, 'mcq'), COALESCE(category, ''), COALESCE(written_answer, '')
                   FROM questions WHERE id = %s""",
                (q_id,),
            )
            row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="السؤال غير موجود.")

    src_bank = get_bank_record(row[0])
    if not src_bank:
        raise HTTPException(status_code=404, detail="بنك السؤال المصدر غير موجود.")
    dst_bank = get_bank_record(req.target_bank_id)
    if not dst_bank:
        raise HTTPException(status_code=404, detail="البنك الهدف غير موجود.")
    require_bank_edit_access(actor, src_bank)
    require_bank_edit_access(actor, dst_bank)

    opts_json_str = json.dumps(unpack_row_options((row[2], row[3], row[4], row[5], row[6])), ensure_ascii=False)
    with PooledConn() as conn:
        with conn.cursor() as c:
            # Re-verify source bank under lock so a concurrent move cannot
            # make us copy from a bank the actor no longer may access.
            c.execute("SELECT bank_id FROM questions WHERE id = %s FOR UPDATE", (q_id,))
            locked = c.fetchone()
            if not locked or locked[0] != src_bank["id"]:
                raise HTTPException(status_code=409, detail="تغيّر موضع السؤال. حدّث القائمة ثم أعد المحاولة.")
            c.execute(
                """INSERT INTO questions
                   (bank_id, question, opt1, opt2, opt3, opt4, options_json, correct_idx, explanation, q_type, category, written_answer)
                   VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)""",
                (req.target_bank_id, row[1], row[2], row[3], row[4], row[5], opts_json_str, row[7], row[8], row[9], row[10], row[11]),
            )
        conn.commit()

    write_audit_log(
        actor,
        "copy_question",
        f"نسخ عنصراً من بنك «{src_bank['name'] if src_bank else ''}» إلى بنك «{dst_bank['name']}».",
    )
    return {"status": "ok"}


@app.delete("/api/questions/{q_id}")
@app.delete("/questions/{q_id}")
def delete_question(q_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_delete", "لا تملك صلاحية حذف الأسئلة.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT bank_id FROM questions WHERE id = %s", (q_id,))
            row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="السؤال غير موجود.")
    bank = get_bank_record(row[0])
    if not bank:
        raise HTTPException(status_code=404, detail="بنك السؤال غير موجود.")
    require_bank_edit_access(actor, bank)

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "DELETE FROM questions WHERE id = %s AND bank_id = %s",
                (q_id, bank["id"]),
            )
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=409, detail="تغيّر موضع السؤال. حدّث القائمة ثم أعد المحاولة.")
        conn.commit()

    write_audit_log(actor, "delete_question", f"حذف عنصراً من بنك «{bank['name'] if bank else ''}».")
    return {"status": "ok"}


@app.get("/api/communities")
@app.get("/communities")
def get_communities(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    can_manage_destinations = (
        actor.get("role") == "owner" or actor.get("can_manage_destinations", False)
    )
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT id, title, chat_id, topic_id FROM communities ORDER BY id DESC")
            rows = c.fetchall()
    return [
        {
            "id": row[0],
            "title": row[1],
            **(
                {"chat_id": row[2], "topic_id": row[3]}
                if can_manage_destinations
                else {}
            ),
        }
        for row in rows
    ]


@app.post("/api/communities")
@app.post("/communities")
def add_community(req: CommunityCreateReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_destinations", "لا تملك صلاحية إدارة الوجهات المحفوظة.")
    title = req.title.strip()
    chat_id = req.chat_id.strip()
    if not title or not chat_id:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم الوجهة ومعرّفها.")

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "INSERT INTO communities (title, chat_id, topic_id) VALUES (%s, %s, %s)",
                (title, chat_id, req.topic_id),
            )
        conn.commit()

    write_audit_log(actor, "add_community", f"أضاف وجهة إرسال باسم «{title}».")
    return {"status": "ok"}


@app.put("/api/communities/{comm_id}")
@app.put("/communities/{comm_id}")
def update_community(
    comm_id: int,
    req: CommunityCreateReq,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_destinations", "لا تملك صلاحية إدارة الوجهات المحفوظة.")
    title = req.title.strip()
    chat_id = req.chat_id.strip()
    if not title or not chat_id:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم الوجهة ومعرّفها.")

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT title FROM communities WHERE id = %s", (comm_id,))
            existing = c.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="الوجهة غير موجودة.")
            c.execute(
                "UPDATE communities SET title = %s, chat_id = %s, topic_id = %s WHERE id = %s",
                (title, chat_id, req.topic_id, comm_id),
            )
        conn.commit()

    write_audit_log(actor, "update_community", f"حدّث الوجهة «{existing[0]}» إلى «{title}».")
    return {"status": "ok"}


@app.delete("/api/communities/{comm_id}")
@app.delete("/communities/{comm_id}")
def delete_community(comm_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_delete", "لا تملك صلاحية حذف الوجهات.")
    require_perm(actor, "can_manage_destinations", "لا تملك صلاحية إدارة الوجهات المحفوظة.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("SELECT title FROM communities WHERE id = %s", (comm_id,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="الوجهة غير موجودة.")
            c.execute("DELETE FROM communities WHERE id = %s", (comm_id,))
        conn.commit()

    write_audit_log(actor, "delete_community", f"حذف وجهة الإرسال «{row[0]}».")
    return {"status": "ok"}


@app.post("/api/test_community")
@app.post("/test_community")
async def test_community(req: CommunityTestReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_destinations", "لا تملك صلاحية إدارة الوجهات المحفوظة.")
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT title, chat_id, topic_id FROM communities WHERE id = %s",
                (req.comm_id,),
            )
            community = c.fetchone()
    if not community:
        raise HTTPException(status_code=404, detail="الوجهة غير موجودة.")

    bot_app = build_bot_app()
    async with bot_app:
        try:
            kwargs = {
                "chat_id": community[1].strip(),
                "text": f"تم التحقق من صلاحيات البوت والاتصال بالوجهة «{community[0]}» بنجاح.",
            }
            if community[2]:
                kwargs["message_thread_id"] = community[2]
            await bot_app.bot.send_message(**kwargs)
            write_audit_log(actor, "test_community", f"تحقق من الاتصال بالوجهة «{community[0]}».")
            return {"status": "ok"}
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"تعذر الإرسال: تأكد من إضافة البوت كمشرف ومنح صلاحية النشر. ({e})",
            )


def _can_modify_template(actor: Dict[str, Any], created_by) -> bool:
    if actor.get("role") == "owner":
        return True
    # Legacy templates (created_by NULL) are visible to all admins for use,
    # but only the owner may edit/delete them.
    return created_by is not None and int(created_by) == int(actor["user_id"])


@app.get("/api/templates")
@app.get("/templates")
def list_templates(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            if actor.get("role") == "owner" or actor.get("can_manage_admins"):
                c.execute("""
                    SELECT id, name, category, body_html, buttons_json, disable_preview, created_by, owner_name, updated_at
                    FROM message_templates ORDER BY id DESC
                """)
            else:
                c.execute("""
                    SELECT id, name, category, body_html, buttons_json, disable_preview, created_by, owner_name, updated_at
                    FROM message_templates
                    WHERE created_by = %s OR created_by IS NULL
                    ORDER BY id DESC
                """, (actor["user_id"],))
            rows = c.fetchall()

    items = []
    for r in rows:
        btns = r[4] if isinstance(r[4], list) else (json.loads(r[4]) if r[4] else [])
        items.append({
            "id": r[0],
            "name": r[1],
            "category": r[2] or "عام",
            "body_html": r[3] or "",
            "buttons": btns,
            "disable_preview": bool(r[5]),
            "created_by": r[6],
            "owner_name": r[7] or "المالك",
            "updated_at": r[8].isoformat() if r[8] else None,
        })
    return items


@app.post("/api/templates")
@app.post("/templates")
def create_template(req: TemplateUpsertReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية حفظ القوالب وإدارتها.")

    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم القالب.")
    if not (req.body_html or "").strip() and not req.buttons:
        raise HTTPException(status_code=400, detail="يرجى إدخال نص الرسالة أو إضافة زر رابط واحد على الأقل.")

    clean_btns = _normalize_buttons_payload(req.buttons)
    actor_label = f"{actor['name']} ({actor['tag']})" if actor["role"] == "admin" else "المالك"

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """INSERT INTO message_templates (name, category, body_html, buttons_json, disable_preview, created_by, owner_name, updated_at)
                   VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, NOW())
                   RETURNING id""",
                (
                    name,
                    (req.category or "عام").strip() or "عام",
                    req.body_html or "",
                    json.dumps(clean_btns, ensure_ascii=False),
                    bool(req.disable_preview),
                    actor["user_id"],
                    actor_label,
                ),
            )
            tpl_id = c.fetchone()[0]
        conn.commit()

    write_audit_log(actor, "create_template", f"حفظ قالب النشر «{name}».")
    return {"status": "ok", "id": tpl_id, "name": name}


@app.put("/api/templates/{tpl_id}")
@app.put("/templates/{tpl_id}")
def update_template(tpl_id: int, req: TemplateUpsertReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية تعديل القوالب.")

    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="يرجى إدخال اسم القالب.")
    if not (req.body_html or "").strip() and not req.buttons:
        raise HTTPException(status_code=400, detail="يرجى إدخال نص الرسالة أو إضافة زر رابط واحد على الأقل.")
    clean_btns = _normalize_buttons_payload(req.buttons)

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT created_by FROM message_templates WHERE id = %s FOR UPDATE",
                (tpl_id,),
            )
            tpl_row = c.fetchone()
            if not tpl_row:
                raise HTTPException(status_code=404, detail="القالب غير موجود.")
            if not _can_modify_template(actor, tpl_row[0]):
                raise HTTPException(status_code=403, detail="لا تملك صلاحية تعديل قالب أنشأه مشرف آخر.")
            c.execute(
                """UPDATE message_templates
                   SET name = %s, category = %s, body_html = %s, buttons_json = %s::jsonb,
                       disable_preview = %s, updated_at = NOW()
                   WHERE id = %s""",
                (
                    name,
                    (req.category or "عام").strip() or "عام",
                    req.body_html or "",
                    json.dumps(clean_btns, ensure_ascii=False),
                    bool(req.disable_preview),
                    tpl_id,
                ),
            )
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=404, detail="القالب غير موجود.")
        conn.commit()

    write_audit_log(actor, "update_template", f"حدّث قالب النشر «{name}».")
    return {"status": "ok", "id": tpl_id}


@app.delete("/api/templates/{tpl_id}")
@app.delete("/templates/{tpl_id}")
def delete_template(tpl_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    # Deleting templates requires publish rights (or owner), not can_delete
    # alone, and only the creator or the owner may delete a template.
    require_perm(actor, "can_publish", "لا تملك صلاحية حذف القوالب.")

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT name, created_by FROM message_templates WHERE id = %s FOR UPDATE",
                (tpl_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="القالب غير موجود.")
            if not _can_modify_template(actor, row[1]):
                raise HTTPException(status_code=403, detail="لا تملك صلاحية حذف قالب أنشأه مشرف آخر.")
            c.execute("DELETE FROM message_templates WHERE id = %s", (tpl_id,))
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=404, detail="القالب غير موجود.")
        conn.commit()

    write_audit_log(actor, "delete_template", f"حذف قالب النشر «{row[0]}».")
    return {"status": "ok"}


@app.post("/api/broadcast_message")
@app.post("/broadcast_message")
async def broadcast_message(req: BroadcastSendReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية إرسال الرسائل إلى الوجهات.")

    body_text = (req.body_html or "").strip()
    if not body_text:
        raise HTTPException(status_code=400, detail="يرجى كتابة نص الرسالة قبل الإرسال.")
    if len(body_text) > 4000:
        raise HTTPException(status_code=400, detail="نص الرسالة يتجاوز الحد المسموح به في تيليجرام (4000 حرف).")

    markup = _build_url_keyboard(req.buttons)
    topic_id: Optional[int] = None

    if req.target_type == "private":
        target_chat: Any = actor["user_id"]
        target_label = "المحادثة الخاصة"
    elif req.target_type == "saved_comm":
        if not req.comm_id:
            raise HTTPException(status_code=400, detail="يرجى اختيار الوجهة المستهدفة.")
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT title, chat_id, topic_id FROM communities WHERE id = %s", (req.comm_id,))
                comm_row = c.fetchone()
        if not comm_row:
            raise HTTPException(status_code=404, detail="الوجهة المحددة غير موجودة.")
        target_label = comm_row[0]
        target_chat = comm_row[1].strip()
        topic_id = comm_row[2]
    else:
        raise HTTPException(status_code=400, detail="نوع الوجهة غير صالح.")

    send_kwargs: Dict[str, Any] = {
        "chat_id": target_chat,
        "text": body_text,
        "parse_mode": ParseMode.HTML,
        "disable_web_page_preview": bool(req.disable_preview),
        "disable_notification": bool(req.silent),
    }
    if topic_id:
        send_kwargs["message_thread_id"] = topic_id
    if markup:
        send_kwargs["reply_markup"] = markup

    bot_app = build_bot_app()
    async with bot_app:
        try:
            sent_msg = await bot_app.bot.send_message(**send_kwargs)
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"تعذر إرسال الرسالة: تأكد من صحة تنسيق HTML وصلاحيات البوت في الوجهة. ({e})",
            )

        pinned_ok = False
        if req.pin_message and sent_msg and getattr(sent_msg, "message_id", None):
            try:
                await bot_app.bot.pin_chat_message(
                    chat_id=target_chat,
                    message_id=sent_msg.message_id,
                    disable_notification=True,
                )
                pinned_ok = True
            except Exception:
                pinned_ok = False

    tpl_note = f" (باستخدام قالب: {req.template_name})" if req.template_name else ""
    pin_note = " • مثبتة" if pinned_ok else ""
    write_audit_log(
        actor,
        "broadcast_message",
        f"أرسل رسالة منسقة بأزرار روابط إلى «{target_label}»{tpl_note}{pin_note}.",
    )
    return {
        "status": "ok",
        "target_label": target_label,
        "pinned": pinned_ok,
    }


_PUBLISH_TRANSITIONS = {
    "pause": (("queued", "running"), "paused"),
    "resume": (("paused",), "running"),
    "cancel": (("queued", "running", "paused"), "cancelled"),
}


def _transition_publish_job(job_id: int, action: str):
    """Conditional status transition. Returns (ok, current_or_new_status).

    Pausing/cancelling/resuming a finished job is rejected instead of
    overwriting its terminal status. Repeating the current control state
    (pause when paused, etc.) is an idempotent success.
    """
    valid_from, target = _PUBLISH_TRANSITIONS[action]
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT status FROM publish_jobs WHERE id = %s FOR UPDATE", (job_id,)
            )
            row = c.fetchone()
            if not row:
                return False, None
            current = row[0] or "queued"
            if current == target:
                conn.commit()
                _set_job_control(job_id, target)
                return True, current
            if current not in valid_from:
                conn.rollback()
                return False, current
            c.execute(
                "UPDATE publish_jobs SET status = %s WHERE id = %s AND status = %s",
                (target, job_id, current),
            )
            if getattr(c, "rowcount", 1) != 1:
                conn.rollback()
                return False, current
        conn.commit()
    _set_job_control(job_id, target)
    return True, target


def _update_job_status_only(job_id: int, status: str) -> bool:
    """Worker-side status write; never overwrites a terminal/cancelled job."""
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE publish_jobs SET status = %s, heartbeat_at = NOW()
                   WHERE id = %s AND status IN ('queued', 'running', 'paused')""",
                (status, job_id),
            )
            updated = getattr(c, "rowcount", 1) == 1
        conn.commit()
    return updated


def _poll_publish_job_control(job_id: int) -> Optional[Dict[str, Any]]:
    """Read DB control state (authoritative across restarts/replicas) and
    heartbeat this worker's claim. None means the job row is gone."""
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE publish_jobs SET heartbeat_at = NOW()
                   WHERE id = %s AND worker_id = %s RETURNING status""",
                (job_id, _WORKER_ID),
            )
            row = c.fetchone() if getattr(c, "fetchone", None) else None
            if row:
                conn.commit()
                return {"status": row[0], "claimed": True}
            c.execute(
                "SELECT status, worker_id FROM publish_jobs WHERE id = %s", (job_id,)
            )
            row = c.fetchone()
            if not row:
                conn.rollback()
                return None
            conn.commit()
            return {"status": row[0], "claimed": row[1] in (None, _WORKER_ID)}


def _load_publish_job_payload(job_id: int) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT job_payload, sent_question_ids, failed_question_ids,
                          uncertain_question_ids, sent_count, failed_count, total_count
                   FROM publish_jobs WHERE id = %s""",
                (job_id,),
            )
            row = c.fetchone()
    if not row or not row[0]:
        return None
    payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
    def _ids(value):
        value = value if isinstance(value, list) else (json.loads(value) if value else [])
        return [int(x) for x in value]
    payload["_resume"] = {
        "sent_ids": _ids(row[1]),
        "failed_ids": _ids(row[2]),
        "uncertain_ids": _ids(row[3]),
        "sent_count": row[4] or 0,
        "failed_count": row[5] or 0,
        "total_count": row[6] or 0,
    }
    return payload


def _schedule_publish_job(job_id: int, payload: Dict[str, Any]) -> bool:
    """Start a worker task for a persisted publish job (resume/recovery)."""
    with _active_jobs_lock:
        if job_id in _active_publish_jobs:
            return False
    resume = payload.get("_resume") or {}
    done_ids = set(resume.get("sent_ids") or []) | set(resume.get("failed_ids") or []) | set(resume.get("uncertain_ids") or [])
    q_ids = [qid for qid in payload.get("question_ids") or [] if qid not in done_ids]
    _set_job_control(job_id, "running")
    task = asyncio.create_task(execute_publish_job(
        job_id,
        q_ids,
        payload.get("target_chat"),
        payload.get("target_label") or "المحادثة الخاصة",
        payload.get("topic_id"),
        payload.get("delay_sec") or 0,
        bool(payload.get("shuffle_options")),
        bool(payload.get("shuffle_questions")),
        bool(payload.get("is_anonymous", True)),
        payload.get("open_period"),
        payload.get("quiz_title"),
        payload.get("actor") or {},
        bool(payload.get("is_retry")),
        bool(payload.get("send_titles")),
        bool(payload.get("track_responses")),
        payload.get("written_delivery_method") or "classic",
        bool(payload.get("show_question_category")),
        bool(payload.get("show_section_counts")),
        _resume_state=resume,
    ))
    _background_job_tasks.add(task)
    task.add_done_callback(_background_job_tasks.discard)
    return True


def _schedule_pdf_export_job(job_id: int, payload: Dict[str, Any]) -> bool:
    with _active_jobs_lock:
        if job_id in _active_pdf_jobs:
            return False
    request = ExportPdfReq(**(payload.get("request") or {}))
    task = asyncio.create_task(_execute_pdf_export_job(
        job_id, request, payload.get("actor") or {}, payload.get("bank") or {},
    ))
    _background_job_tasks.add(task)
    task.add_done_callback(_background_job_tasks.discard)
    return True


def _collect_orphaned_jobs():
    """Find non-terminal jobs whose worker is gone. Requeues resumable ones
    (payload persisted), marks legacy payload-less ones failed, leaves
    paused publish jobs paused (controllable/resumable via DB state)."""
    publish, pdf = [], []
    with PooledConn() as conn:
        with conn.cursor() as c:
            # Queued jobs are safe to (re)schedule at any age: the worker
            # claim arbitrates duplicates. Running jobs need a stale
            # heartbeat so a live worker on another replica is not stolen.
            c.execute(
                """SELECT id, status, job_payload, recovery_attempts,
                          created_at < NOW() - INTERVAL '2 minutes'
                   FROM publish_jobs
                   WHERE status = 'queued'
                      OR (status = 'running'
                          AND (heartbeat_at IS NULL
                               OR heartbeat_at < NOW() - INTERVAL '180 seconds'))"""
            )
            for job_id, status, payload, attempts, is_old in c.fetchall():
                if payload and (attempts or 0) < 5:
                    c.execute(
                        """UPDATE publish_jobs
                           SET status = 'queued', worker_id = NULL, heartbeat_at = NULL,
                               recovery_attempts = recovery_attempts + 1
                           WHERE id = %s AND status IN ('queued', 'running')""",
                        (job_id,),
                    )
                    if getattr(c, "rowcount", 1) == 1:
                        publish.append(job_id)
                elif is_old:
                    # Legacy job without a persisted payload cannot be
                    # resumed; fail it instead of stranding it forever.
                    c.execute(
                        """UPDATE publish_jobs
                           SET status = 'failed', completed_at = NOW(), worker_id = NULL
                           WHERE id = %s AND status IN ('queued', 'running')""",
                        (job_id,),
                    )
            c.execute(
                """SELECT id, status, job_payload, recovery_attempts, solved_sent, unsolved_sent,
                          created_at < NOW() - INTERVAL '2 minutes'
                   FROM pdf_export_jobs
                   WHERE status = 'queued'
                      OR (status = 'running'
                          AND (heartbeat_at IS NULL
                               OR heartbeat_at < NOW() - INTERVAL '180 seconds'))
                      OR (status = 'failed' AND solved_sent <> unsolved_sent
                          AND recovery_attempts < 3)"""
            )
            for job_id, status, payload, attempts, solved_sent, unsolved_sent, is_old in c.fetchall():
                if payload and (attempts or 0) < 5:
                    c.execute(
                        """UPDATE pdf_export_jobs
                           SET status = 'queued', stage = 'queued', worker_id = NULL,
                               heartbeat_at = NULL,
                               recovery_attempts = recovery_attempts + 1,
                               message = 'استؤنف التصدير بعد إعادة تشغيل الخدمة.'
                           WHERE id = %s AND status IN ('queued', 'running', 'failed')""",
                        (job_id,),
                    )
                    if getattr(c, "rowcount", 1) == 1:
                        pdf.append(job_id)
                elif status in ("queued", "running") and is_old:
                    c.execute(
                        """UPDATE pdf_export_jobs
                           SET status = 'failed', stage = 'failed', completed_at = NOW(),
                               worker_id = NULL,
                               error_message = 'توقفت العملية بسبب إعادة تشغيل الخدمة.'
                           WHERE id = %s AND status IN ('queued', 'running')""",
                        (job_id,),
                    )
        conn.commit()
    return publish, pdf


async def _recover_orphaned_jobs():
    publish_ids, pdf_ids = await run_in_threadpool(_collect_orphaned_jobs)
    for job_id in publish_ids:
        payload = await run_in_threadpool(_load_publish_job_payload, job_id)
        if payload:
            _schedule_publish_job(job_id, payload)
    for job_id in pdf_ids:
        payload = await run_in_threadpool(_load_pdf_export_payload, job_id)
        if payload:
            _schedule_pdf_export_job(job_id, payload)
    if publish_ids or pdf_ids:
        logger.info(
            "Recovered orphaned jobs: publish=%s pdf=%s", publish_ids, pdf_ids
        )


def _load_pdf_export_payload(job_id: int) -> Optional[Dict[str, Any]]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute("SELECT job_payload FROM pdf_export_jobs WHERE id = %s", (job_id,))
            row = c.fetchone()
    if not row or not row[0]:
        return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])


def _load_publish_job_rows(job_id: int, q_ids: List[int]):
    """Claim the job for this worker and load its questions.

    Returns None if another live worker owns the job or it is terminal/
    cancelled. A paused job stays paused (early pause is preserved).
    """
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE publish_jobs
                   SET status = CASE WHEN status = 'paused' THEN 'paused' ELSE 'running' END,
                       worker_id = %s, heartbeat_at = NOW()
                   WHERE id = %s AND status IN ('queued', 'running', 'paused')
                     AND (worker_id IS NULL OR worker_id = %s OR heartbeat_at IS NULL
                          OR heartbeat_at < NOW() - INTERVAL '180 seconds')""",
                (_WORKER_ID, job_id, _WORKER_ID),
            )
            if getattr(c, "rowcount", 1) != 1:
                conn.rollback()
                return None
            c.execute(
                """SELECT q.id, q.question, q.opt1, q.opt2, q.opt3, q.opt4, q.options_json,
                          q.correct_idx, q.explanation, COALESCE(q.q_type, 'mcq'),
                          COALESCE(q.category, ''), COALESCE(q.written_answer, '')
                   FROM questions q
                   WHERE q.id = ANY(%s)
                     AND q.bank_id = (SELECT bank_id FROM publish_jobs WHERE id = %s)""",
                (q_ids, job_id),
            )
            q_map = {r[0]: r for r in c.fetchall()}
        conn.commit()
    return q_map


def _persist_publish_progress(
    job_id: int,
    sent_count: int,
    failed_count: int,
    failed_ids: List[int],
    uncertain_ids: List[int],
    sent_ids: Optional[List[int]] = None,
):
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE publish_jobs
                   SET sent_count = %s, failed_count = %s, failed_question_ids = %s::jsonb,
                       uncertain_count = %s, uncertain_question_ids = %s::jsonb,
                       sent_question_ids = %s::jsonb, heartbeat_at = NOW()
                   WHERE id = %s AND status IN ('queued', 'running', 'paused', 'cancelled')""",
                (
                    sent_count,
                    failed_count,
                    json.dumps(failed_ids),
                    len(uncertain_ids),
                    json.dumps(uncertain_ids),
                    json.dumps(sent_ids or []),
                    job_id,
                ),
            )
        conn.commit()


def _finalize_publish_job(
    job_id: int,
    status: str,
    sent_count: int,
    failed_count: int,
    failed_ids: List[int],
    uncertain_ids: List[int],
    sent_ids: Optional[List[int]] = None,
):
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """UPDATE publish_jobs
                   SET status = %s, sent_count = %s, failed_count = %s,
                       failed_question_ids = %s::jsonb, uncertain_count = %s,
                       uncertain_question_ids = %s::jsonb,
                       sent_question_ids = %s::jsonb, completed_at = NOW(),
                       worker_id = NULL, heartbeat_at = NOW()
                   WHERE id = %s
                     AND (status IN ('queued', 'running', 'paused')
                          OR (status = 'cancelled' AND %s = 'cancelled'))""",
                (
                    status,
                    sent_count,
                    failed_count,
                    json.dumps(failed_ids),
                    len(uncertain_ids),
                    json.dumps(uncertain_ids),
                    json.dumps(sent_ids or []),
                    job_id,
                    status,
                ),
            )
        conn.commit()


def _format_written_question(question: str, answer: str) -> str:
    question_text = html.escape(question or "")
    answer_text = html.escape(answer or "")
    question_part = f"Written Question:\n{question_text}"
    if not answer_text:
        return question_part
    return f"{question_part}\n\n\n\nAnswer:\n<tg-spoiler>{answer_text}</tg-spoiler>"


def _written_poll_description(answer: str) -> Tuple[str, Optional[str]]:
    answer_text = (answer or "").strip()
    if not answer_text:
        return "", None
    description_text = f"Answer: {answer_text}"
    if len(description_text) <= 1024:
        return f"Answer: <tg-spoiler>{html.escape(answer_text)}</tg-spoiler>", None
    return "Answer: <tg-spoiler>Full answer is in the message below.</tg-spoiler>", answer_text


def _format_written_answer_message(answer: str) -> str:
    return f"Answer: <tg-spoiler>{html.escape((answer or '').strip())}</tg-spoiler>"


def _written_poll_question(question: str, position: int) -> Tuple[str, Optional[str]]:
    question_text = (question or "").strip()
    if len(question_text) <= 300:
        return question_text or "Written question", None
    return f"Question {position}: written question", question_text


async def _execute_publish_job(
    job_id: int,
    q_ids: List[int],
    target_chat,
    target_label: str,
    topic_id: Optional[int],
    delay_sec: float,
    shuffle_options: bool,
    shuffle_questions: bool,
    is_anonymous: bool,
    open_period: Optional[int],
    quiz_title: Optional[str],
    actor: Dict[str, Any],
    is_retry: bool = False,
    send_titles: bool = False,
    track_responses: bool = False,
    written_delivery_method: str = "classic",
    show_question_category: bool = False,
    show_section_counts: bool = False,
    _resume_state: Optional[Dict[str, Any]] = None,
):
    started_mono = time.monotonic()
    if not math.isfinite(delay_sec or 0) or delay_sec < 0:
        delay_sec = 0
    delay_sec = min(float(delay_sec), 60.0)
    if open_period is not None and not 5 <= open_period <= 600:
        logger.warning("Publish job %s has out-of-range open_period %r; ignoring it", job_id, open_period)
        open_period = None
    q_map = await run_in_threadpool(_load_publish_job_rows, job_id, q_ids)
    if q_map is None:
        # Another live worker owns this job, or it is terminal/cancelled.
        logger.info("Publish job %s not claimed by this worker; skipping", job_id)
        return
    ordered_rows = [q_map[qid] for qid in q_ids if qid in q_map]
    if shuffle_questions:
        if send_titles:
            sections: List[List[tuple]] = []
            for row in ordered_rows:
                if (row[9] or "mcq").lower() == "title" or not sections:
                    sections.append([])
                sections[-1].append(row)
            shuffled_rows = []
            for section in sections:
                if (section[0][9] or "mcq").lower() == "title":
                    shuffled_rows.append(section[0])
                    section_questions = section[1:]
                else:
                    section_questions = section
                random.shuffle(section_questions)
                shuffled_rows.extend(section_questions)
            ordered_rows = shuffled_rows
        else:
            ordered_rows = [r for r in ordered_rows if (r[9] or "mcq").lower() != "title"]
            random.shuffle(ordered_rows)

    section_counts: Dict[int, int] = {}
    current_title_id = None
    for row in ordered_rows:
        if (row[9] or "mcq").lower() == "title":
            current_title_id = row[0]
            section_counts[current_title_id] = 0
        elif current_title_id is not None:
            section_counts[current_title_id] += 1

    question_rows_only = [r for r in ordered_rows if (r[9] or "mcq").lower() != "title"]
    resume = _resume_state or {}
    sent_count = int(resume.get("sent_count") or 0)
    failed_count = int(resume.get("failed_count") or 0)
    failed_ids: List[int] = list(resume.get("failed_ids") or [])
    uncertain_ids: List[int] = list(resume.get("uncertain_ids") or [])
    sent_ids: List[int] = list(resume.get("sent_ids") or [])
    total_requested = int(resume.get("total_count") or 0) or (
        len(question_rows_only) + sent_count + failed_count + len(uncertain_ids)
    )
    admin_id = actor["user_id"]
    clean_title = (quiz_title or "").strip()

    target_str = str(target_chat).strip()
    is_group_or_channel = target_str.startswith("-") or target_str.startswith("@")
    is_channel_target = target_str.startswith("@") or (target_str.startswith("-100") and not topic_id)
    effective_anonymous = (
        False if track_responses else (True if is_channel_target else bool(is_anonymous))
    )

    live_msg_id: Optional[int] = None
    last_edit_time = 0.0

    bot_app = build_bot_app()
    async with bot_app:
        init_text, init_kb = _format_live_job_card(
            job_id=job_id,
            target_label=target_label or "المحادثة الخاصة",
            quiz_title=clean_title,
            sent_count=sent_count,
            failed_count=failed_count,
            total_count=total_requested,
            status="running",
            shuffle_questions=shuffle_questions,
            shuffle_options=shuffle_options,
            is_anonymous=effective_anonymous,
            open_period=open_period,
            delay_sec=delay_sec,
            elapsed_sec=0.0,
            uncertain_count=len(uncertain_ids),
        )
        try:
            live_msg = await bot_app.bot.send_message(
                chat_id=admin_id,
                text=init_text,
                parse_mode=ParseMode.HTML,
                reply_markup=init_kb,
            )
            live_msg_id = getattr(live_msg, "message_id", None)
            last_edit_time = time.monotonic()
        except Exception:
            live_msg_id = None

        async def _push_live_update(cur_status: str, force: bool = False):
            nonlocal last_edit_time
            if not live_msg_id:
                return
            now_m = time.monotonic()
            if not force and (now_m - last_edit_time) < 2.2:
                return
            txt, kb = _format_live_job_card(
                job_id=job_id,
                target_label=target_label or "المحادثة الخاصة",
                quiz_title=clean_title,
                sent_count=sent_count,
                failed_count=failed_count,
                total_count=total_requested,
                status=cur_status,
                shuffle_questions=shuffle_questions,
                shuffle_options=shuffle_options,
                is_anonymous=effective_anonymous,
                open_period=open_period,
                delay_sec=delay_sec,
                elapsed_sec=max(0.0, now_m - started_mono),
                uncertain_count=len(uncertain_ids),
            )
            try:
                await bot_app.bot.edit_message_text(
                    chat_id=admin_id,
                    message_id=live_msg_id,
                    text=txt,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
                last_edit_time = time.monotonic()
            except Exception:
                pass

        async def _current_control() -> str:
            state = await run_in_threadpool(_poll_publish_job_control, job_id)
            if isinstance(state, dict) and state.get("status"):
                if not state.get("claimed", True):
                    return "cancelled"
                status = state["status"]
                if status in ("paused", "cancelled"):
                    _set_job_control(job_id, status)
                    return status
                if status in ("queued", "running"):
                    _set_job_control(job_id, "running")
                    return "running"
                return "cancelled"
            return _get_job_control(job_id)

        async def _wait_while_paused() -> str:
            ctrl = await _current_control()
            if ctrl != "paused":
                return ctrl
            await _push_live_update("paused", force=True)
            while ctrl == "paused":
                await asyncio.sleep(1.0)
                ctrl = await _current_control()
            if ctrl == "running":
                await run_in_threadpool(_update_job_status_only, job_id, "running")
                await _push_live_update("running", force=True)
            return ctrl

        cancelled_early = False
        if await _wait_while_paused() == "cancelled":
            cancelled_early = True

        if clean_title and total_requested > 0 and not cancelled_early:
            try:
                prefix = "إعادة إرسال الأسئلة المتعذرة" if is_retry else "اختبار جديد"
                intro_kwargs = {
                    "chat_id": target_chat,
                    "text": f"**{clean_title}**\n{prefix} • عدد الأسئلة: **{total_requested}**",
                    "parse_mode": "Markdown",
                }
                if topic_id:
                    intro_kwargs["message_thread_id"] = topic_id
                await bot_app.bot.send_message(**intro_kwargs)
            except Exception:
                pass

        for idx, row in enumerate(ordered_rows):
            if cancelled_early:
                break
            if await _wait_while_paused() == "cancelled":
                cancelled_early = True
                break

            qid, q_text, o1, o2, o3, o4, opts_json, c_idx, expl, q_type, category, written_ans = row
            q_type = (q_type or "mcq").strip().lower()
            if show_question_category and q_type != "title" and category:
                q_text = f"[{category}] {q_text}"

            if q_type == "title":
                if send_titles and q_text:
                    try:
                        t_kwargs = {
                            "chat_id": target_chat,
                            "text": (
                                f"📌 <b>{html.escape(q_text or '')}</b>"
                                + (
                                    f"\nعدد الأسئلة: <b>{section_counts.get(qid, 0)}</b>"
                                    if show_section_counts
                                    else ""
                                )
                            ),
                            "parse_mode": ParseMode.HTML,
                        }
                        if topic_id:
                            t_kwargs["message_thread_id"] = topic_id
                        await bot_app.bot.send_message(**t_kwargs)
                        sent_ids.append(qid)
                    except Exception:
                        pass
                continue

            if q_type == "written":
                try:
                    poll_question, long_question_message = _written_poll_question(q_text, idx + 1)
                    question_details_message = None
                    if long_question_message:
                        for chunk in _split_telegram_message(long_question_message):
                            question_details_message = await bot_app.bot.send_message(
                                chat_id=target_chat,
                                text=chunk,
                                **({"message_thread_id": topic_id} if topic_id else {}),
                            )
                    poll_description, long_answer_message = _written_poll_description(written_ans)
                    written_poll_kwargs = {
                        "chat_id": target_chat,
                        "question": poll_question,
                        "options": ["Yes, I solved it", "No, I did not"],
                        "type": Poll.QUIZ,
                        "correct_option_id": 0,
                        "is_anonymous": effective_anonymous,
                    }
                    if topic_id:
                        written_poll_kwargs["message_thread_id"] = topic_id
                    if open_period and 5 <= open_period <= 600:
                        written_poll_kwargs["open_period"] = open_period
                    if poll_description:
                        written_poll_kwargs["description"] = poll_description
                        written_poll_kwargs["description_parse_mode"] = ParseMode.HTML
                    if question_details_message and getattr(question_details_message, "message_id", None):
                        written_poll_kwargs["reply_to_message_id"] = question_details_message.message_id
                    poll_message = await bot_app.bot.send_poll(**written_poll_kwargs)
                except RetryAfter:
                    logger.exception("Telegram rate-limited written question %s for job %s", qid, job_id)
                    failed_count += 1
                    failed_ids.append(qid)
                except BadRequest:
                    logger.exception("Telegram rejected written question %s for job %s", qid, job_id)
                    failed_count += 1
                    failed_ids.append(qid)
                except NetworkError:
                    logger.exception("Delivery outcome is unknown for written question %s in job %s", qid, job_id)
                    uncertain_ids.append(qid)
                except TelegramError:
                    logger.exception("Telegram failed to publish written question %s for job %s", qid, job_id)
                    failed_count += 1
                    failed_ids.append(qid)
                except Exception:
                    logger.exception("Delivery outcome is unknown for written question %s in job %s", qid, job_id)
                    uncertain_ids.append(qid)
                else:
                    sent_count += 1
                    sent_ids.append(qid)
                    if track_responses:
                        try:
                            await run_in_threadpool(
                                _register_publish_job_poll,
                                job_id,
                                qid,
                                poll_message.poll.id,
                                q_text,
                                ["Yes, I solved it", "No, I did not"],
                                "written",
                                0,
                            )
                        except Exception:
                            logger.exception("Failed to register written poll %s for job %s", qid, job_id)
                    if long_answer_message:
                        try:
                            await bot_app.bot.send_message(
                                chat_id=target_chat,
                                text=_format_written_answer_message(long_answer_message),
                                parse_mode=ParseMode.HTML,
                                **({"message_thread_id": topic_id} if topic_id else {}),
                            )
                        except Exception:
                            logger.exception("Failed to send answer for written question %s in job %s", qid, job_id)

                await run_in_threadpool(
                    _persist_publish_progress,
                    job_id,
                    sent_count,
                    failed_count,
                    failed_ids,
                    uncertain_ids,
                    sent_ids,
                )
                await _push_live_update("running", force=False)
                continue

            raw_opts = unpack_row_options((o1, o2, o3, o4, opts_json))
            invalid_reason = None
            if not 2 <= len(raw_opts) <= 10:
                invalid_reason = "option count out of range"
            elif len(q_text or "") > 300:
                invalid_reason = "question exceeds Telegram poll limit (300 chars)"
            elif any(len(option) > 100 for option in raw_opts):
                invalid_reason = "option exceeds Telegram poll limit (100 chars)"
            elif not isinstance(c_idx, int) or not 0 <= c_idx < len(raw_opts):
                invalid_reason = "correct_idx out of range"
            elif expl and len(expl) > 200:
                invalid_reason = "explanation exceeds Telegram poll limit (200 chars)"
            if invalid_reason:
                logger.warning(
                    "Publish job %s: question %s failed validation: %s",
                    job_id, qid, invalid_reason,
                )
                failed_count += 1
                failed_ids.append(qid)
                await run_in_threadpool(
                    _persist_publish_progress,
                    job_id,
                    sent_count,
                    failed_count,
                    failed_ids,
                    uncertain_ids,
                    sent_ids,
                )
                await _push_live_update("running", force=False)
                continue

            opts = list(raw_opts)
            current_correct = c_idx

            if shuffle_options:
                indexed = list(enumerate(opts))
                random.shuffle(indexed)
                opts = [x[1] for x in indexed]
                current_correct = [i for i, x in enumerate(indexed) if x[0] == current_correct][0]

            kwargs = {
                "chat_id": target_chat,
                "question": q_text,
                "options": opts,
                "type": Poll.QUIZ,
                "correct_option_id": current_correct,
                "is_anonymous": effective_anonymous,
            }
            if expl:
                kwargs["explanation"] = expl
            if topic_id:
                kwargs["message_thread_id"] = topic_id
            if open_period and 5 <= open_period <= 600:
                kwargs["open_period"] = open_period

            delivered = False
            delivery_uncertain = False
            poll_message = None
            attempts = 0
            while attempts < 4:
                if await _current_control() == "cancelled":
                    cancelled_early = True
                    break
                attempts += 1
                try:
                    poll_message = await bot_app.bot.send_poll(**kwargs)
                    delivered = True
                    break
                except RetryAfter as e:
                    await asyncio.sleep(int(e.retry_after) + 1)
                except BadRequest:
                    logger.exception("Telegram rejected question %s for job %s", qid, job_id)
                    break
                except NetworkError:
                    logger.exception("Delivery outcome is unknown for question %s in job %s", qid, job_id)
                    delivery_uncertain = True
                    break
                except TelegramError:
                    logger.exception("Telegram failed to publish question %s for job %s", qid, job_id)
                    break
                except Exception as e:
                    err_msg = str(e)
                    if "retry after" in err_msg.lower() or "too many requests" in err_msg.lower():
                        m = re.search(r"(\d+)", err_msg)
                        await asyncio.sleep(int(m.group(1)) + 1 if m else 10)
                    else:
                        logger.exception("Delivery outcome is unknown for question %s in job %s", qid, job_id)
                        delivery_uncertain = True
                        break

            if cancelled_early:
                break

            if delivered:
                sent_count += 1
                sent_ids.append(qid)
                if track_responses:
                    try:
                        await run_in_threadpool(
                            _register_publish_job_poll,
                            job_id,
                            qid,
                            poll_message.poll.id,
                            q_text,
                            opts,
                            "mcq",
                            current_correct,
                        )
                    except Exception:
                        logger.exception("Failed to register poll for question %s in job %s", qid, job_id)
            elif delivery_uncertain:
                uncertain_ids.append(qid)
            else:
                failed_count += 1
                failed_ids.append(qid)

            checkpoint_due = (
                (idx + 1) % 3 == 0
                or idx == len(ordered_rows) - 1
                or not delivered
            )
            if checkpoint_due:
                await run_in_threadpool(
                    _persist_publish_progress,
                    job_id,
                    sent_count,
                    failed_count,
                    failed_ids,
                    uncertain_ids,
                    sent_ids,
                )
                await _push_live_update("running", force=False)

            if delivered and delay_sec > 0 and idx < len(ordered_rows) - 1:
                remaining_delay = float(delay_sec)
                while remaining_delay > 0:
                    step = min(1.0, remaining_delay)
                    await asyncio.sleep(step)
                    remaining_delay -= step
                    if await _current_control() == "cancelled":
                        cancelled_early = True
                        break

        if cancelled_early:
            final_status = "cancelled"
        elif uncertain_ids and failed_count > 0:
            final_status = "partial_failed"
        elif uncertain_ids:
            final_status = "partial_uncertain" if sent_count > 0 else "uncertain"
        else:
            final_status = "completed" if failed_count == 0 else ("partial_failed" if sent_count > 0 else "failed")

        await run_in_threadpool(
            _finalize_publish_job,
            job_id,
            final_status,
            sent_count,
            failed_count,
            failed_ids,
            uncertain_ids,
            sent_ids,
        )
        await _push_live_update(final_status, force=True)

        target_name = target_label or "المحادثة الخاصة"
        finish_msg = (
            f"تمت عملية إرسال الاختبار إلى «{target_name}» (الحالة: {final_status}، "
            f"تم إرسال {sent_count} من {total_requested}، متعذر مؤكد {failed_count}، "
            f"نتيجة غير مؤكدة {len(uncertain_ids)})."
        )

    await run_in_threadpool(
        write_audit_log,
        actor,
        "publish_quiz",
        finish_msg,
    )


async def execute_publish_job(job_id: int, *args: Any, **kwargs: Any):
    with _active_jobs_lock:
        if job_id in _active_publish_jobs:
            return
        _active_publish_jobs.add(job_id)
    try:
        await _execute_publish_job(job_id, *args, **kwargs)
    finally:
        with _active_jobs_lock:
            _active_publish_jobs.discard(job_id)
        _clear_job_control(job_id)


@app.post("/api/publish_batch")
@app.post("/publish_batch")
async def publish_batch(
    req: BatchPublishReq,
    background_tasks: BackgroundTasks,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية إرسال الاختبارات.")

    written_delivery_method = (req.written_delivery_method or "classic").strip().lower()
    if written_delivery_method not in ("classic", "reveal"):
        raise HTTPException(status_code=400, detail="طريقة إرسال السؤال المقالي غير صالحة.")
    q_ids = list(req.question_ids or [])
    if not q_ids:
        raise HTTPException(status_code=400, detail="لم يتم تحديد أي سؤال للإرسال.")
    if req.bank_id is None:
        raise HTTPException(status_code=400, detail="اختر بنك الأسئلة المرتبط بالأسئلة المحددة.")
    if len(set(q_ids)) != len(q_ids):
        raise HTTPException(status_code=400, detail="قائمة الأسئلة المحددة تحتوي على عناصر مكررة.")
    bank = get_bank_record(req.bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="بنك الأسئلة غير موجود.")
    require_bank_edit_access(actor, bank)

    if req.track_responses and req.target_type == "saved_comm":
        if not req.comm_id:
            raise HTTPException(status_code=400, detail="يرجى اختيار وجهة محفوظة.")
        with PooledConn(readonly=True) as conn:
            with conn.cursor() as c:
                c.execute("SELECT chat_id FROM communities WHERE id = %s", (req.comm_id,))
                target_row = c.fetchone()
        if not target_row:
            raise HTTPException(status_code=404, detail="الوجهة المحفوظة غير موجودة.")
        bot_app = build_bot_app()
        try:
            async with bot_app:
                target_info = await bot_app.bot.get_chat(target_row[0].strip())
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"تعذر التحقق من نوع الوجهة لتفعيل تسجيل الإجابات. ({exc})",
            ) from exc
        if target_info.type == "channel":
            raise HTTPException(
                status_code=400,
                detail="لا يمكن تسجيل أسماء المشاركين وإجاباتهم في القنوات؛ اختر مجموعة أو أوقف تسجيل الإجابات.",
            )

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, COALESCE(q_type, 'mcq'), question, opt1, opt2, opt3, opt4,
                          options_json, correct_idx, explanation, COALESCE(category, '')
                   FROM questions WHERE bank_id = %s AND id = ANY(%s)""",
                (req.bank_id, q_ids),
            )
            question_rows = c.fetchall()
            type_map = {r[0]: (r[1] or "mcq").lower() for r in question_rows}
            if len(type_map) != len(q_ids):
                raise HTTPException(
                    status_code=400,
                    detail="بعض الأسئلة المحددة غير موجودة في البنك المختار.",
                )
            if req.target_type == "saved_comm":
                if not req.comm_id:
                    raise HTTPException(status_code=400, detail="يرجى اختيار وجهة محفوظة.")
                c.execute("SELECT title, chat_id, topic_id FROM communities WHERE id = %s", (req.comm_id,))
                comm_row = c.fetchone()
                if not comm_row:
                    raise HTTPException(status_code=404, detail="الوجهة المحفوظة غير موجودة.")
                target_chat = comm_row[1].strip()
                target_label = comm_row[0]
                topic_id = comm_row[2]
            elif req.target_type == "private":
                target_chat = actor["user_id"]
                target_label = "المحادثة الخاصة"
                topic_id = None
            else:
                raise HTTPException(status_code=400, detail="نوع الوجهة غير مدعوم.")

            ordered_valid_ids = [qid for qid in q_ids if qid in type_map]
            send_titles = req.send_titles or req.show_section_counts
            if req.limit_count and req.limit_count > 0:
                limited = []
                q_seen = 0
                for qid in ordered_valid_ids:
                    if type_map[qid] == "title":
                        if send_titles:
                            limited.append(qid)
                    else:
                        if q_seen < req.limit_count:
                            limited.append(qid)
                            q_seen += 1
                ordered_valid_ids = limited

            real_q_count = sum(1 for qid in ordered_valid_ids if type_map[qid] != "title")
            if real_q_count == 0:
                raise HTTPException(status_code=400, detail="الأسئلة المحددة غير متوفرة.")

            # Fail explicitly at creation instead of silently truncating
            # question/options or coercing an invalid correct index later.
            row_by_id = {r[0]: r for r in question_rows}
            for qid in ordered_valid_ids:
                r = row_by_id[qid]
                if type_map[qid] != "mcq":
                    continue
                opts = unpack_row_options((r[3], r[4], r[5], r[6], r[7]))
                q_text = r[2] or ""
                if req.show_question_category and r[10]:
                    q_text = f"[{r[10]}] {q_text}"
                if not 2 <= len(opts) <= 10:
                    raise HTTPException(status_code=400, detail=f"السؤال رقم {qid} يجب أن يحتوي على خيارين إلى 10 خيارات.")
                if len(q_text) > 300:
                    raise HTTPException(status_code=400, detail=f"نص السؤال رقم {qid} يتجاوز حد استطلاع تيليجرام (300 حرف).")
                if any(len(option) > 100 for option in opts):
                    raise HTTPException(status_code=400, detail=f"أحد خيارات السؤال رقم {qid} يتجاوز حد تيليجرام (100 حرف).")
                if not isinstance(r[8], int) or not 0 <= r[8] < len(opts):
                    raise HTTPException(status_code=400, detail=f"الإجابة الصحيحة للسؤال رقم {qid} غير صالحة.")
                if r[9] and len(r[9]) > 200:
                    raise HTTPException(status_code=400, detail=f"شرح السؤال رقم {qid} يتجاوز حد تيليجرام (200 حرف).")

            job_payload = {
                "question_ids": ordered_valid_ids,
                "target_chat": target_chat,
                "target_label": target_label,
                "topic_id": topic_id,
                "delay_sec": req.delay_sec,
                "shuffle_options": req.shuffle_options,
                "shuffle_questions": req.shuffle_questions,
                "is_anonymous": bool(req.is_anonymous),
                "open_period": req.open_period,
                "quiz_title": req.quiz_title,
                "actor": {k: actor.get(k) for k in ("user_id", "name", "tag", "role")},
                "is_retry": False,
                "send_titles": bool(send_titles),
                "track_responses": bool(req.track_responses),
                "written_delivery_method": written_delivery_method,
                "show_question_category": req.show_question_category,
                "show_section_counts": req.show_section_counts,
            }
            c.execute(
                """INSERT INTO publish_jobs
                   (actor_id, actor_name, actor_tag, bank_id, target_type, comm_id, target_label,
                    quiz_title, total_count, sent_count, failed_count, failed_question_ids,
                    delay_sec, shuffle_options, shuffle_questions, is_anonymous, track_responses,
                    open_period, written_delivery_method, show_question_category,
                    show_section_counts, send_titles, status, job_payload)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0, '[]'::jsonb,
                           %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s::jsonb)
                   RETURNING id""",
                (
                    actor["user_id"],
                    actor["name"],
                    actor["tag"],
                    req.bank_id,
                    req.target_type,
                    req.comm_id,
                    target_label,
                    (req.quiz_title or "").strip(),
                    real_q_count,
                    req.delay_sec,
                    req.shuffle_options,
                    req.shuffle_questions,
                    bool(req.is_anonymous) and not req.track_responses,
                    bool(req.track_responses),
                    req.open_period,
                    written_delivery_method,
                    req.show_question_category,
                    req.show_section_counts,
                    send_titles,
                    json.dumps(job_payload, ensure_ascii=False),
                ),
            )
            job_id = c.fetchone()[0]
        conn.commit()

    _set_job_control(job_id, "running")
    background_tasks.add_task(
        execute_publish_job,
        job_id,
        ordered_valid_ids,
        target_chat,
        target_label,
        topic_id,
        req.delay_sec,
        req.shuffle_options,
        req.shuffle_questions,
        bool(req.is_anonymous),
        req.open_period,
        req.quiz_title,
        actor,
        False,
        bool(send_titles),
        bool(req.track_responses),
        written_delivery_method,
        req.show_question_category,
        req.show_section_counts,
    )
    return {
        "status": "queued",
        "job_id": job_id,
        "queued_count": real_q_count,
        "target_label": target_label,
    }


@app.post("/api/publish_jobs/control")
@app.post("/publish_jobs/control")
def control_publish_job(
    req: JobControlReq,
    background_tasks: BackgroundTasks,
    x_telegram_init_data: str = Header(default=""),
):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية التحكم في عمليات الإرسال.")

    action = (req.action or "").strip().lower()
    if action not in ("pause", "resume", "cancel"):
        raise HTTPException(status_code=400, detail="إجراء غير صالح (pause / resume / cancel).")

    snap = _read_job_snapshot(req.job_id)
    if not snap:
        raise HTTPException(status_code=404, detail="عملية الإرسال غير موجودة.")
    if actor["role"] != "owner" and not actor.get("can_manage_admins") and int(snap["actor_id"]) != int(actor["user_id"]):
        raise HTTPException(status_code=403, detail="لا تملك صلاحية التحكم في هذه العملية.")

    payload = None
    if action == "resume" and snap["status"] in ("paused", "running"):
        with _active_jobs_lock:
            worker_active = req.job_id in _active_publish_jobs
        if not worker_active:
            # Worker may have died with a restart; we need the persisted
            # payload to restart it. Legacy jobs without one cannot
            # resume — paused or running, reporting success while
            # scheduling nothing would leave the job stuck forever.
            payload = _load_publish_job_payload(req.job_id)
            if not payload:
                raise HTTPException(
                    status_code=409,
                    detail="تعذر استئناف هذه العملية القديمة بعد إعادة التشغيل؛ ألغها ثم أعد الإرسال.",
                )

    ok, status = _transition_publish_job(req.job_id, action)
    if not ok:
        raise HTTPException(
            status_code=409,
            detail=f"لا يمكن تنفيذ الإجراء على عملية بحالة «{status}».",
        )
    if action == "resume" and payload:
        # Schedule via a task on the running loop when available; the
        # worker claim prevents duplicates if another replica owns it.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            background_tasks.add_task(_schedule_publish_job_async, req.job_id, payload)
        else:
            _schedule_publish_job(req.job_id, payload)
    return {"status": status, "job_id": req.job_id}


async def _schedule_publish_job_async(job_id: int, payload: Dict[str, Any]):
    _schedule_publish_job(job_id, payload)


@app.get("/api/publish_jobs")
@app.get("/publish_jobs")
def get_publish_jobs(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    cleanup_old_logs()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            if actor["role"] == "owner" or actor["can_manage_admins"]:
                c.execute("""
                    SELECT id, actor_name, actor_tag, target_label, quiz_title,
                           total_count, sent_count, failed_count, failed_question_ids,
                           uncertain_count, uncertain_question_ids,
                           status, created_at, completed_at, shuffle_questions, is_anonymous,
                           track_responses, written_delivery_method
                    FROM publish_jobs ORDER BY id DESC LIMIT 15
                """)
            else:
                c.execute("""
                    SELECT id, actor_name, actor_tag, target_label, quiz_title,
                           total_count, sent_count, failed_count, failed_question_ids,
                           uncertain_count, uncertain_question_ids,
                           status, created_at, completed_at, shuffle_questions, is_anonymous,
                           track_responses, written_delivery_method
                    FROM publish_jobs WHERE actor_id = %s ORDER BY id DESC LIMIT 15
                """, (actor["user_id"],))
            rows = c.fetchall()

    jobs = []
    for r in rows:
        f_ids = r[8] if isinstance(r[8], list) else (json.loads(r[8]) if r[8] else [])
        uncertain_ids = r[10] if isinstance(r[10], list) else (json.loads(r[10]) if r[10] else [])
        total_c = r[5] or 0
        sent_c = r[6] or 0
        failed_c = r[7] or 0
        rate = round((sent_c / total_c) * 100, 1) if total_c > 0 else 0.0
        jobs.append({
            "id": r[0],
            "actor_name": r[1],
            "actor_tag": r[2],
            "target_label": r[3],
            "quiz_title": r[4] or "",
            "total_count": total_c,
            "sent_count": sent_c,
            "failed_count": failed_c,
            "failed_question_ids": f_ids,
            "uncertain_count": r[9] or 0,
            "uncertain_question_ids": uncertain_ids,
            "success_rate": rate,
            "status": r[11],
            "created_at": r[12].isoformat() if r[12] else None,
            "completed_at": r[13].isoformat() if r[13] else None,
            "shuffle_questions": bool(r[14]),
            "is_anonymous": bool(r[15]) if r[15] is not None else True,
            "track_responses": bool(r[16]) if r[16] is not None else False,
            "written_delivery_method": r[17] or "classic",
        })
    return jobs


@app.get("/api/publish_jobs/{job_id}/responses")
def get_publish_job_responses(job_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT actor_id, track_responses, written_delivery_method
                   FROM publish_jobs WHERE id = %s""",
                (job_id,),
            )
            job = c.fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="عملية الإرسال غير موجودة.")
            if (
                actor["role"] != "owner"
                and not actor.get("can_manage_admins")
                and int(job[0]) != int(actor["user_id"])
            ):
                raise HTTPException(status_code=403, detail="لا تملك صلاحية عرض إجابات هذه العملية.")
            if not job[1] and (job[2] or "classic") != "reveal":
                return {
                    "track_responses": False,
                    "written_delivery_method": job[2] or "classic",
                    "questions": [],
                }
            c.execute(
                """SELECT p.poll_id, p.question_id, p.question, p.options, p.q_type,
                          p.correct_option, r.participant_name, r.username, r.selected_option,
                          r.answered_at
                   FROM publish_job_polls p
                   LEFT JOIN publish_job_responses r ON r.poll_id = p.poll_id
                   WHERE p.job_id = %s
                   ORDER BY p.created_at, p.question_id, r.answered_at DESC""",
                (job_id,),
            )
            rows = c.fetchall()

    questions = {}
    for row in rows:
        poll_id = row[0]
        if poll_id not in questions:
            questions[poll_id] = {
                "question_id": row[1],
                "question": row[2],
                "q_type": row[4],
                "responses": [],
            }
        selected = row[8]
        poll_options = row[3] if isinstance(row[3], list) else json.loads(row[3])
        if selected is not None and 0 <= selected < len(poll_options):
            questions[poll_id]["responses"].append({
                "name": row[6] or "مشارك",
                "username": row[7] or "",
                "answer": poll_options[selected],
                "is_correct": selected == row[5] if row[5] is not None else None,
                "answered_at": row[9].isoformat() if row[9] else None,
            })
    return {
        "track_responses": True,
        "written_delivery_method": job[2] or "classic",
        "questions": list(questions.values()),
    }


def _prepare_failed_publish_retry(job_id: int, actor: Dict[str, Any]) -> Dict[str, Any]:
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT id, actor_id, bank_id, target_type, comm_id, target_label,
                          quiz_title, failed_question_ids, delay_sec, shuffle_options,
                          open_period, shuffle_questions, is_anonymous, track_responses,
                          written_delivery_method, show_question_category, show_section_counts,
                          send_titles
                   FROM publish_jobs WHERE id = %s""",
                (job_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="سجل عملية الإرسال غير موجود.")
            if actor["role"] != "owner" and int(row[1]) != int(actor["user_id"]):
                raise HTTPException(status_code=403, detail="لا تملك صلاحية إعادة إرسال هذه العملية.")

            failed_ids = row[7] if isinstance(row[7], list) else (json.loads(row[7]) if row[7] else [])
            if not failed_ids:
                raise HTTPException(status_code=400, detail="لا توجد أسئلة متعذرة لإعادة إرسالها في هذه العملية.")

            target_type = row[3]
            comm_id = row[4]
            target_label = row[5]
            topic_id = None
            if target_type == "saved_comm" and comm_id:
                c.execute("SELECT title, chat_id, topic_id FROM communities WHERE id = %s", (comm_id,))
                comm_row = c.fetchone()
                if not comm_row:
                    raise HTTPException(status_code=404, detail="الوجهة المحفوظة غير موجودة.")
                target_label = comm_row[0]
                target_chat = comm_row[1].strip()
                topic_id = comm_row[2]
            else:
                target_chat = actor["user_id"]
                target_label = "المحادثة الخاصة"

            c.execute(
                "SELECT id FROM questions WHERE bank_id = %s AND id = ANY(%s)",
                (row[2], failed_ids),
            )
            existing_set = {x[0] for x in c.fetchall()}
            valid_failed_ids = [qid for qid in failed_ids if qid in existing_set]
            if not valid_failed_ids:
                raise HTTPException(status_code=400, detail="الأسئلة المتعذرة لم تعد موجودة في قاعدة البيانات.")

    shuf_q = bool(row[11])
    is_anon = bool(row[12]) if row[12] is not None else True
    track_responses = bool(row[13])
    written_delivery_method = row[14] or "classic"
    if written_delivery_method not in ("classic", "reveal"):
        raise HTTPException(status_code=500, detail="طريقة إرسال الأسئلة المقالية في العملية غير صالحة.")
    delay_sec = row[8] or 0.0
    if not math.isfinite(delay_sec) or not 0 <= delay_sec <= 60:
        raise HTTPException(status_code=400, detail="الفاصل الزمني في العملية الأصلية غير صالح لإعادة الإرسال.")
    if row[10] is not None and not 5 <= row[10] <= 600:
        raise HTTPException(status_code=400, detail="مدة فتح الاستطلاع في العملية الأصلية غير صالحة لإعادة الإرسال.")

    return {
        "source_job_id": job_id,
        "bank_id": row[2],
        "target_type": target_type,
        "comm_id": comm_id,
        "target_label": target_label,
        "topic_id": topic_id,
        "target_chat": target_chat,
        "quiz_title": row[6] or "",
        "valid_failed_ids": valid_failed_ids,
        "delay_sec": row[8] or 0.0,
        "shuffle_options": bool(row[9]),
        "open_period": row[10],
        "shuffle_questions": shuf_q,
        "is_anonymous": is_anon,
        "track_responses": track_responses,
        "written_delivery_method": written_delivery_method,
        "show_question_category": bool(row[15]),
        "show_section_counts": bool(row[16]),
        "send_titles": bool(row[17]),
    }


def _create_failed_publish_retry_job(actor: Dict[str, Any], retry: Dict[str, Any]) -> int:
    """Create the retry job, atomically claiming the source job's failed
    questions so repeated/concurrent clicks cannot duplicate the retry.
    Bank edit access is re-checked under lock in the same transaction."""
    source_job_id = retry.get("source_job_id")
    with PooledConn() as conn:
        with conn.cursor() as c:
            if source_job_id is not None:
                c.execute(
                    "SELECT retry_job_id FROM publish_jobs WHERE id = %s FOR UPDATE",
                    (source_job_id,),
                )
                source_row = c.fetchone()
                if not source_row:
                    raise HTTPException(status_code=404, detail="سجل عملية الإرسال غير موجود.")
                if source_row[0] is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="تمت إعادة إرسال الأسئلة المتعذرة من هذه العملية مسبقاً.",
                    )
            bank = get_bank_record(retry["bank_id"], cursor=c)
            if not bank:
                raise HTTPException(status_code=404, detail="بنك الأسئلة غير موجود.")
            require_bank_edit_access(actor, bank)
            job_payload = {
                "question_ids": retry["valid_failed_ids"],
                "target_chat": retry["target_chat"],
                "target_label": retry["target_label"],
                "topic_id": retry["topic_id"],
                "delay_sec": retry["delay_sec"],
                "shuffle_options": retry["shuffle_options"],
                "shuffle_questions": retry["shuffle_questions"],
                "is_anonymous": retry["is_anonymous"],
                "open_period": retry["open_period"],
                "quiz_title": retry["quiz_title"],
                "actor": {k: actor.get(k) for k in ("user_id", "name", "tag", "role")},
                "is_retry": True,
                "send_titles": retry["send_titles"] or retry["show_section_counts"],
                "track_responses": retry["track_responses"],
                "written_delivery_method": retry["written_delivery_method"],
                "show_question_category": retry["show_question_category"],
                "show_section_counts": retry["show_section_counts"],
            }
            c.execute(
                """INSERT INTO publish_jobs
                   (actor_id, actor_name, actor_tag, bank_id, target_type, comm_id, target_label,
                    quiz_title, total_count, sent_count, failed_count, failed_question_ids,
                    delay_sec, shuffle_options, shuffle_questions, is_anonymous, track_responses,
                     open_period, written_delivery_method, show_question_category,
                     show_section_counts, send_titles, status, job_payload, source_job_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0, '[]'::jsonb,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s::jsonb, %s)
                   RETURNING id""",
                (
                    actor["user_id"],
                    actor["name"],
                    actor["tag"],
                    retry["bank_id"],
                    retry["target_type"],
                    retry["comm_id"],
                    retry["target_label"],
                    retry["quiz_title"],
                    len(retry["valid_failed_ids"]),
                    retry["delay_sec"],
                    retry["shuffle_options"],
                    retry["shuffle_questions"],
                    retry["is_anonymous"] and not retry["track_responses"],
                    retry["track_responses"],
                    retry["open_period"],
                    retry["written_delivery_method"],
                    retry["show_question_category"],
                    retry["show_section_counts"],
                    retry["send_titles"],
                    json.dumps(job_payload, ensure_ascii=False),
                    source_job_id,
                ),
            )
            job_id = c.fetchone()[0]
            if source_job_id is not None:
                c.execute(
                    """UPDATE publish_jobs SET retry_job_id = %s
                       WHERE id = %s AND retry_job_id IS NULL""",
                    (job_id, source_job_id),
                )
                if getattr(c, "rowcount", 1) != 1:
                    raise HTTPException(
                        status_code=409,
                        detail="تمت إعادة إرسال الأسئلة المتعذرة من هذه العملية مسبقاً.",
                    )
        conn.commit()
    return job_id


@app.post("/api/publish_jobs/retry_failed")
@app.post("/publish_jobs/retry_failed")
async def retry_failed_questions(
    req: RetryFailedReq,
    background_tasks: BackgroundTasks,
    x_telegram_init_data: str = Header(default=""),
):
    actor = await run_in_threadpool(verify_actor, x_telegram_init_data)
    require_perm(actor, "can_publish", "لا تملك صلاحية إرسال الاختبارات.")
    retry = await run_in_threadpool(_prepare_failed_publish_retry, req.job_id, actor)

    if retry["track_responses"] and retry["target_type"] == "saved_comm":
        bot_app = build_bot_app()
        try:
            async with bot_app:
                target_info = await bot_app.bot.get_chat(retry["target_chat"])
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"تعذر التحقق من نوع الوجهة لتسجيل الإجابات. ({exc})",
            ) from exc
        if target_info.type == "channel":
            raise HTTPException(status_code=400, detail="لا يمكن تسجيل الإجابات في القنوات.")

    new_job_id = await run_in_threadpool(_create_failed_publish_retry_job, actor, retry)

    _set_job_control(new_job_id, "running")
    background_tasks.add_task(
        execute_publish_job,
        new_job_id,
        retry["valid_failed_ids"],
        retry["target_chat"],
        retry["target_label"],
        retry["topic_id"],
        retry["delay_sec"],
        retry["shuffle_options"],
        retry["shuffle_questions"],
        retry["is_anonymous"],
        retry["open_period"],
        retry["quiz_title"],
        actor,
        True,
        retry["send_titles"] or retry["show_section_counts"],
        retry["track_responses"],
        retry["written_delivery_method"],
        retry["show_question_category"],
        retry["show_section_counts"],
    )
    return {
        "status": "queued",
        "job_id": new_job_id,
        "retried_count": len(retry["valid_failed_ids"]),
        "target_label": retry["target_label"],
    }


@app.get("/api/admins")
@app.get("/admins")
def list_admins(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_admins", "إدارة المشرفين غير متاحة لصلاحياتك الحالية.")
    owner = get_owner_id()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT user_id, name, tag, can_create_bank, can_edit_others_banks, can_delete,
                          can_publish, can_manage_admins, can_view_diagnostics, can_manage_destinations,
                          can_manage_collective_quizzes, can_manage_online_exams
                   FROM admins ORDER BY user_id ASC"""
            )
            rows = c.fetchall()

    return [
        {
            "user_id": r[0],
            "name": r[1],
            "tag": r[2] or ("المالك" if r[0] == owner else "مشرف"),
            "is_owner": r[0] == owner,
            "can_create_bank": bool(r[3]),
            "can_edit_others_banks": bool(r[4]),
            "can_delete": bool(r[5]),
            "can_publish": bool(r[6]),
            "can_manage_admins": bool(r[7]),
            "can_view_diagnostics": True if r[0] == owner else bool(r[8]),
            "can_manage_destinations": True if r[0] == owner else bool(r[9]),
            "can_manage_collective_quizzes": True if r[0] == owner else bool(r[10]),
            "can_manage_online_exams": True if r[0] == owner else bool(r[11]) if len(r) > 11 else False,
        }
        for r in rows
    ]


@app.post("/api/admins")
@app.post("/admins")
def upsert_admin(req: AdminUpsertReq, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_admins", "لا تملك صلاحية إدارة المشرفين.")
    owner = get_owner_id()
    if req.user_id == owner and actor["role"] != "owner":
        raise HTTPException(status_code=403, detail="لا يمكن تعديل بيانات المالك.")

    clean_name = (req.name or "مشرف").strip()
    clean_tag = "المالك" if req.user_id == owner else ((req.tag or "مشرف").strip() or "مشرف")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                """SELECT can_create_bank, can_edit_others_banks, can_delete, can_publish,
                          can_manage_admins, can_view_diagnostics, can_manage_destinations,
                          can_manage_collective_quizzes, can_manage_online_exams
                   FROM admins WHERE user_id = %s""",
                (req.user_id,),
            )
            existing_admin = c.fetchone()
            existed = existing_admin is not None
            # Non-owner managers cannot change anyone's permissions below
            # (existing permissions are preserved verbatim), and remove_admin
            # forbids them removing other managers, so a delegated manager
            # cannot purge or demote fellow admins.
            if req.user_id == owner:
                permissions = (True, True, True, True, True, True, True, True, True)
            elif actor["role"] == "owner":
                permissions = (
                    bool(req.can_create_bank),
                    bool(req.can_edit_others_banks),
                    bool(req.can_delete),
                    bool(req.can_publish),
                    bool(req.can_manage_admins),
                    bool(req.can_view_diagnostics),
                    bool(req.can_manage_destinations),
                    bool(req.can_manage_collective_quizzes),
                    bool(req.can_manage_online_exams),
                )
            else:
                permissions = (
                    tuple(bool(permission) for permission in existing_admin)
                    if existing_admin
                    else (False, False, False, False, False, False, False, False, False)
                )
            c.execute(
                """INSERT INTO admins (user_id, name, tag, can_create_bank, can_edit_others_banks, can_delete, can_publish, can_manage_admins, can_view_diagnostics, can_manage_destinations, can_manage_collective_quizzes, can_manage_online_exams)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (user_id) DO UPDATE SET
                     name = EXCLUDED.name,
                     tag = EXCLUDED.tag,
                     can_create_bank = EXCLUDED.can_create_bank,
                     can_edit_others_banks = EXCLUDED.can_edit_others_banks,
                     can_delete = EXCLUDED.can_delete,
                     can_publish = EXCLUDED.can_publish,
                     can_manage_admins = EXCLUDED.can_manage_admins,
                     can_view_diagnostics = EXCLUDED.can_view_diagnostics,
                     can_manage_destinations = EXCLUDED.can_manage_destinations,
                     can_manage_collective_quizzes = EXCLUDED.can_manage_collective_quizzes,
                     can_manage_online_exams = EXCLUDED.can_manage_online_exams""",
                (
                    req.user_id,
                    clean_name,
                    clean_tag,
                    *permissions,
                ),
            )
        conn.commit()

    _invalidate_actor_cache(req.user_id)
    verb = "حدّث صلاحيات ووسم" if existed else "أضاف المشرف"
    write_audit_log(actor, "manage_admin", f"{verb} «{clean_name}» ({clean_tag}).")
    return {"status": "ok"}


@app.delete("/api/admins/{admin_id}")
@app.delete("/admins/{admin_id}")
def remove_admin(admin_id: int, x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    require_perm(actor, "can_manage_admins", "لا تملك صلاحية إزالة المشرفين.")
    owner = get_owner_id()
    if admin_id == owner:
        raise HTTPException(status_code=403, detail="لا يمكن إزالة حساب المالك.")

    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute(
                "SELECT name, tag, can_manage_admins FROM admins WHERE user_id = %s FOR UPDATE",
                (admin_id,),
            )
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="المشرف غير موجود.")
            if (
                actor["role"] != "owner"
                and row[2]
                and admin_id != actor["user_id"]
            ):
                raise HTTPException(
                    status_code=403,
                    detail="لا يمكن لمشرف مفوَّض إزالة مشرف آخر يملك صلاحية إدارة المشرفين؛ هذا متاح للمالك فقط.",
                )
            c.execute("DELETE FROM admins WHERE user_id = %s", (admin_id,))
            if getattr(c, "rowcount", 1) != 1:
                raise HTTPException(status_code=404, detail="المشرف غير موجود.")
        conn.commit()

    _invalidate_actor_cache(admin_id)
    write_audit_log(actor, "remove_admin", f"أزال المشرف «{row[0]}» ({row[1] or 'مشرف'}).")
    return {"status": "ok"}


@app.get("/api/logs")
@app.get("/logs")
def get_logs(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    cleanup_old_logs()
    with PooledConn(readonly=True) as conn:
        with conn.cursor() as c:
            if actor["role"] == "owner" or actor["can_manage_admins"]:
                c.execute("""
                    SELECT id, actor_name, actor_role, actor_tag, action_type, description, payload->>'undo_kind', undone, created_at
                    FROM audit_logs ORDER BY id DESC LIMIT 120
                """)
            else:
                c.execute("""
                    SELECT id, actor_name, actor_role, actor_tag, action_type, description, payload->>'undo_kind', undone, created_at
                    FROM audit_logs WHERE actor_id = %s ORDER BY id DESC LIMIT 80
                """, (actor["user_id"],))
            rows = c.fetchall()

    items = []
    for r in rows:
        can_undo = bool(r[6] == "restore_bank" and not r[7])
        items.append({
            "id": r[0],
            "actor_name": r[1],
            "actor_role": r[2],
            "actor_tag": _tr_en(r[3] or ("المالك" if r[2] == "owner" else "مشرف")),
            "action_type": r[4],
            "description": _tr_en(r[5]),
            "can_undo": can_undo,
            "undone": bool(r[7]),
            "created_at": r[8].isoformat() if r[8] else None,
        })
    return items


@app.delete("/api/logs")
@app.delete("/logs")
def clear_logs(x_telegram_init_data: str = Header(default="")):
    actor = verify_actor(x_telegram_init_data)
    if actor["role"] != "owner":
        raise HTTPException(status_code=403, detail="مسح السجل بالكامل متاح للمالك فقط.")
    with PooledConn() as conn:
        with conn.cursor() as c:
            c.execute("DELETE FROM audit_logs")
        conn.commit()
    return {"status": "ok"}


@app.api_route("/{full_path:path}", methods=["GET", "POST"])
async def catch_all(full_path: str, request: Request):
    if "webhook" in full_path and request.method == "POST":
        return await telegram_webhook(request)
    raise HTTPException(status_code=404, detail=f"المسار غير موجود: /{full_path}")
