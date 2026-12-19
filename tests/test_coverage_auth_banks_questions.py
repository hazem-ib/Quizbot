"""Coverage tests: auth + banks + questions + validation + route table.

Area A of the coverage pass. Everything here is deterministic and offline:
the DB layer is replaced with a scriptable fake (same patching style as
test_security_regressions.py -- patch api.index.verify_actor /
get_bank_record / PooledConn / write_audit_log), and HTTP-level checks use
FastAPI's TestClient WITHOUT entering its lifespan context, so no startup
DB init / background workers run.

Cases that pin behaviour which looks like a bug are marked BUG-PIN with a
comment; they assert current behaviour so a fix is a deliberate test change.
"""

import hashlib
import hmac
import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from urllib.parse import urlencode

import psycopg2
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import api.index as index_module
from api.index import (
    TELEGRAM_INIT_DATA_FUTURE_TOLERANCE_SECONDS,
    TELEGRAM_INIT_DATA_MAX_AGE_SECONDS,
    BankRenameReq,
    QuestionCreate,
    QuestionOrderUpdate,
    QuestionUpdate,
    TransferQuestionReq,
    _is_valid_telegram_webhook_secret,
    _telegram_webhook_secret,
    _validate_telegram_init_data,
    add_question,
    app,
    copy_question,
    create_bank,
    delete_bank,
    delete_question,
    format_display_name,
    get_actor_profile,
    get_bank_record,
    get_banks,
    get_me,
    get_owner_id,
    get_questions,
    legacy_four_cols,
    move_question,
    normalize_options_list,
    parse_correct_index,
    rename_bank,
    require_bank_edit_access,
    require_perm,
    unpack_row_options,
    update_question,
    update_question_order,
    verify_actor,
)

BOT_TOKEN = "123456:test-bot-token"
NOW = 1_700_000_000
OWNER_ID = 100
ADMIN_ID = 42
OTHER_ID = 99


# --------------------------------------------------------------------------
# Fakes / factories
# --------------------------------------------------------------------------

class FakeState:
    """Shared script + recording for every fake connection in one test."""

    def __init__(self, fetchone=(), fetchall=(), rowcount=1, rowcounts=None,
                 execute_hook=None):
        self.fetchone_queue = list(fetchone)
        self.fetchall_queue = list(fetchall)
        self.rowcount = rowcount
        self.rowcounts = list(rowcounts) if rowcounts is not None else None
        self.execute_hook = execute_hook
        self.queries = []          # [(sql, params)]
        self.commits = 0
        self.rollbacks = 0
        self.connections = 0

    def sql(self):
        return [q for q, _ in self.queries]

    def params_for(self, fragment):
        return [p for q, p in self.queries if fragment in q]


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = state.rowcount

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.state.queries.append((query, params))
        if self.state.rowcounts is not None and self.state.rowcounts:
            self.rowcount = self.state.rowcounts.pop(0)
        if self.state.execute_hook is not None:
            self.state.execute_hook(query, params, self)

    def fetchone(self):
        if self.state.fetchone_queue:
            return self.state.fetchone_queue.pop(0)
        return None

    def fetchall(self):
        if self.state.fetchall_queue:
            return self.state.fetchall_queue.pop(0)
        return []


class FakeConnection:
    def __init__(self, state):
        self.state = state
        state.connections += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self.state)

    def commit(self):
        self.state.commits += 1

    def rollback(self):
        self.state.rollbacks += 1


def pooled(state):
    """Patch target replacing PooledConn; each call gets a fresh conn."""
    return lambda *args, **kwargs: FakeConnection(state)


def make_actor(role="admin", user_id=ADMIN_ID, **perms):
    actor = {
        "user_id": user_id,
        "name": "مشرف تجريبي",
        "role": role,
        "role_label": "المالك" if role == "owner" else "مشرف",
        "tag": "المالك" if role == "owner" else "مشرف",
        "can_create_bank": True,
        "can_edit_others_banks": False,
        "can_delete": False,
        "can_publish": True,
        "can_manage_admins": False,
        "can_view_diagnostics": False,
        "can_manage_destinations": False,
        "can_manage_collective_quizzes": False,
    }
    actor.update(perms)
    return actor


OWNER = make_actor(role="owner", user_id=OWNER_ID, can_edit_others_banks=True,
                   can_delete=True, can_manage_admins=True)
ADMIN = make_actor()
MANAGER = make_actor(user_id=200, can_manage_admins=True, can_delete=True,
                     can_edit_others_banks=True)
OWN_BANK = {"id": 4, "name": "بنك المشرف", "owner_id": ADMIN_ID, "owner_name": "مشرف"}
OTHER_BANK = {"id": 5, "name": "بنك آخر", "owner_id": OTHER_ID, "owner_name": "مشرف آخر"}
UNOWNED_BANK = {"id": 6, "name": "بنك قديم", "owner_id": None, "owner_name": "المالك"}


def sign_init_data(fields, token=BOT_TOKEN):
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signed = dict(fields)
    signed["hash"] = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode(signed)


def init_data_for(user=None, auth_date=NOW, token=BOT_TOKEN, **extra):
    fields = {
        "auth_date": str(auth_date),
        "user": json.dumps(user if user is not None else {"id": ADMIN_ID},
                           separators=(",", ":"), ensure_ascii=False),
    }
    fields.update({k: str(v) for k, v in extra.items()})
    return sign_init_data(fields, token)


class Base(unittest.TestCase):
    def setUp(self):
        index_module._actor_cache.clear()

    def tearDown(self):
        index_module._actor_cache.clear()

    def assert_http(self, status, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.status_code, status)
        self.assertIsInstance(raised.exception.detail, str)
        self.assertTrue(raised.exception.detail)
        return raised.exception

    def patched(self, **patches):
        """ExitStack pre-loaded with patch()es; use as context manager."""
        stack = ExitStack()
        for target, kwargs in patches.items():
            stack.enter_context(patch(f"api.index.{target}", **kwargs))
        return stack


# --------------------------------------------------------------------------
# 1. Telegram initData HMAC validation
# --------------------------------------------------------------------------

class InitDataValidationTests(Base):
    def validate(self, data, token=BOT_TOKEN, now=NOW):
        return _validate_telegram_init_data(data, token, now=now)

    def test_valid_variants_accepted(self):
        cases = {
            "minimal": init_data_for(),
            "owner id": init_data_for({"id": OWNER_ID}),
            "arabic name": init_data_for({"id": 7, "first_name": "حازم",
                                          "last_name": "الصعيدي"}),
            "emoji name": init_data_for({"id": 7, "first_name": "📚 طالب"}),
            "extra query_id": init_data_for(query_id="AAE1"),
            "extra start_param": init_data_for(start_param="quiz_9"),
            "extra chat fields": init_data_for(chat_instance="-123", chat_type="group"),
            "signature field signed too": init_data_for(signature="abc123"),
            "empty extra field": init_data_for(start_param=""),
            "user with many fields": init_data_for({
                "id": 7, "is_bot": False, "language_code": "ar",
                "allows_write_to_pm": True, "photo_url": "https://t.me/i.jpg"}),
            "auth_date exactly max age": init_data_for(
                auth_date=NOW - TELEGRAM_INIT_DATA_MAX_AGE_SECONDS),
            "auth_date at future tolerance": init_data_for(
                auth_date=NOW + TELEGRAM_INIT_DATA_FUTURE_TOLERANCE_SECONDS),
            "auth_date now": init_data_for(auth_date=NOW),
            "auth_date one second old": init_data_for(auth_date=NOW - 1),
        }
        for label, data in cases.items():
            with self.subTest(label):
                parsed = self.validate(data)
                self.assertIn("user", parsed)
                self.assertNotIn("hash", parsed)  # hash stripped from result

    def test_field_order_in_query_string_irrelevant(self):
        data = init_data_for(query_id="q1")
        parts = data.split("&")
        for label, reordered in {
            "reversed": "&".join(reversed(parts)),
            "hash first": "&".join([parts[-1]] + parts[:-1]),
            "rotated": "&".join(parts[1:] + parts[:1]),
        }.items():
            with self.subTest(label):
                self.assertEqual(self.validate(reordered)["query_id"], "q1")

    def test_tampering_any_signed_field_rejected(self):
        base = init_data_for({"id": ADMIN_ID, "first_name": "Hazem"},
                             query_id="q1", start_param="s1")
        for label, tampered in {
            "user id": base.replace(str(ADMIN_ID), str(OTHER_ID)),
            "first name": base.replace("Hazem", "Mallory"),
            "auth_date fresher": base.replace(str(NOW), str(NOW + 60)),
            "auth_date older": base.replace(str(NOW), str(NOW - 60)),
            "query_id": base.replace("q1", "q2"),
            "start_param": base.replace("s1", "s2"),
            "appended unsigned field": base + "&is_admin=1",
            "appended empty field": base + "&extra=",
            "removed field": base.split("&start_param")[0] if "&start_param" in base
                             else base.replace("&query_id=q1", ""),
        }.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.validate(tampered)

    def test_wrong_token_and_hash_shapes_rejected(self):
        good = init_data_for()
        hash_value = good.rsplit("hash=", 1)[1]
        cases = {
            "signed with other bot token": (init_data_for(token="999:other"), BOT_TOKEN),
            "validated with other token": (good, "999:other"),
            "validated with empty token": (good, ""),
            "hash all zeros": (good.replace(hash_value, "0" * 64), BOT_TOKEN),
            "hash uppercase": (good.replace(hash_value, hash_value.upper()), BOT_TOKEN),
            "hash truncated": (good.replace(hash_value, hash_value[:63]), BOT_TOKEN),
            "hash extended": (good.replace(hash_value, hash_value + "a"), BOT_TOKEN),
            "hash non-hex": (good.replace(hash_value, "z" * 64), BOT_TOKEN),
            "hash empty": (good.replace(hash_value, ""), BOT_TOKEN),
            "hash missing": (good.rsplit("&hash=", 1)[0], BOT_TOKEN),
        }
        for label, (data, token) in cases.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.validate(data, token=token)

    def test_expiry_matrix(self):
        for label, auth_date in {
            "one second past max age": NOW - TELEGRAM_INIT_DATA_MAX_AGE_SECONDS - 1,
            "two days old": NOW - 2 * 24 * 3600,
            "epoch": 0,
            "negative": -100,
            "one second past future tolerance":
                NOW + TELEGRAM_INIT_DATA_FUTURE_TOLERANCE_SECONDS + 1,
            "far future": NOW + 365 * 24 * 3600,
        }.items():
            with self.subTest(label):
                with self.assertRaisesRegex(ValueError, "انتهت صلاحية"):
                    self.validate(init_data_for(auth_date=auth_date))

    def test_malformed_payloads_rejected(self):
        for label, data in {
            "empty": "",
            "blank spaces": "   ",
            "bare word no equals": "hello",
            "only hash": "hash=" + "a" * 64,
            "duplicate auth_date": init_data_for() + f"&auth_date={NOW}",
            "duplicate user": init_data_for() + "&user=%7B%7D",
            "duplicate hash": init_data_for() + "&hash=" + "b" * 64,
            "semicolon separator": init_data_for().replace("&", ";"),
            "oversized payload": init_data_for(start_param="x" * 9000),
            "just over size cap": init_data_for(start_param="x" * 8100),
        }.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.validate(data)

    def test_auth_date_must_be_integer(self):
        for label, auth_date in {
            "letters": "tomorrow", "float": f"{NOW}.5", "empty": "",
            "hex": hex(NOW), "plus sign ok? no": f"+{NOW}x",
        }.items():
            with self.subTest(label):
                fields = {"auth_date": auth_date,
                          "user": json.dumps({"id": ADMIN_ID})}
                with self.assertRaises(ValueError):
                    self.validate(sign_init_data(fields))

    def test_missing_user_or_auth_date(self):
        # _validate_* itself only enforces hash + auth_date freshness; a
        # missing user passes here and is rejected later by verify_actor.
        with self.subTest("missing user passes HMAC layer"):
            parsed = self.validate(sign_init_data({"auth_date": str(NOW)}))
            self.assertNotIn("user", parsed)
        with self.subTest("missing auth_date rejected"):
            with self.assertRaises(ValueError):
                self.validate(sign_init_data({"user": json.dumps({"id": 1})}))

    def test_webhook_secret_matrix(self):
        secret = _telegram_webhook_secret(BOT_TOKEN)
        cases = [
            ("correct", secret, BOT_TOKEN, True),
            ("empty received", "", BOT_TOKEN, False),
            ("None-ish empty token", secret, "", False),
            ("other bot", secret, "999:other", False),
            ("truncated", secret[:-1], BOT_TOKEN, False),
            ("extended", secret + "x", BOT_TOKEN, False),
            ("uppercased", secret.upper(), BOT_TOKEN, False),
            ("token itself is not secret", BOT_TOKEN, BOT_TOKEN, False),
        ]
        for label, received, token, expected in cases:
            with self.subTest(label):
                self.assertIs(_is_valid_telegram_webhook_secret(received, token),
                              expected)
        with self.subTest("secret is deterministic and token-bound"):
            self.assertEqual(secret, _telegram_webhook_secret(BOT_TOKEN))
            self.assertNotEqual(secret, _telegram_webhook_secret("999:other"))


# --------------------------------------------------------------------------
# 2. verify_actor / actor profile / permissions
# --------------------------------------------------------------------------

ADMIN_ROW = (ADMIN_ID, "مشرف مسجل", "مشرف", True, False, False, True,
             False, False, False, False)


class VerifyActorTests(Base):
    def run_verify(self, data, state=None, owner_env=str(OWNER_ID),
                   token=BOT_TOKEN):
        state = state if state is not None else FakeState()
        index_module._actor_cache.clear()
        with self.patched(
            BOT_TOKEN={"new": token},
            OWNER_ID={"new": owner_env},
            PooledConn={"new": pooled(state)},
            _wait_for_db_init={"new": lambda *a, **k: None},
        ), patch("api.index.time.time", return_value=NOW):
            return verify_actor(data), state

    def test_owner_from_stored_config(self):
        state = FakeState(fetchone=[(str(OWNER_ID),)])
        actor, _ = self.run_verify(
            init_data_for({"id": OWNER_ID, "first_name": "حازم"}), state)
        self.assertEqual(actor["role"], "owner")
        self.assertEqual(actor["name"], "حازم")
        for perm in ("can_create_bank", "can_edit_others_banks", "can_delete",
                     "can_publish", "can_manage_admins", "can_view_diagnostics",
                     "can_manage_destinations", "can_manage_collective_quizzes"):
            with self.subTest(perm):
                self.assertTrue(actor[perm])

    def test_admin_profile_mapping_each_permission(self):
        # Flip one permission column at a time and check the mapping.
        perm_keys = ["can_create_bank", "can_edit_others_banks", "can_delete",
                     "can_publish", "can_manage_admins", "can_view_diagnostics",
                     "can_manage_destinations", "can_manage_collective_quizzes"]
        for i, key in enumerate(perm_keys):
            with self.subTest(key):
                row = list(ADMIN_ROW)
                for j in range(8):
                    row[3 + j] = (j == i)
                state = FakeState(fetchone=[(str(OWNER_ID),), tuple(row)])
                actor, _ = self.run_verify(init_data_for(), state)
                self.assertEqual(actor["role"], "admin")
                for j, other in enumerate(perm_keys):
                    self.assertIs(actor[other], j == i, other)

    def test_manager_is_admin_with_manage_flag(self):
        row = (200, "مدير", "مدير", True, True, True, True, True, False, False, False)
        state = FakeState(fetchone=[(str(OWNER_ID),), row])
        actor, _ = self.run_verify(init_data_for({"id": 200}), state)
        self.assertEqual(actor["role"], "admin")
        self.assertTrue(actor["can_manage_admins"])

    def test_admin_name_tag_fallbacks(self):
        for label, row, expected_name, expected_tag in [
            ("stored name/tag win",
             (ADMIN_ID, "اسم مسجل", "وسم", *([True] * 8)), "اسم مسجل", "وسم"),
            ("empty stored falls back",
             (ADMIN_ID, "", "", *([True] * 8)), "من تيليجرام", "مشرف"),
            ("None stored falls back",
             (ADMIN_ID, None, None, *([True] * 8)), "من تيليجرام", "مشرف"),
        ]:
            with self.subTest(label):
                state = FakeState(fetchone=[(str(OWNER_ID),), row])
                actor, _ = self.run_verify(
                    init_data_for({"id": ADMIN_ID, "first_name": "من تيليجرام"}), state)
                self.assertEqual(actor["name"], expected_name)
                self.assertEqual(actor["tag"], expected_tag)

    def test_stranger_denied_403(self):
        state = FakeState(fetchone=[(str(OWNER_ID),), None])
        with self.assertRaises(HTTPException) as raised:
            self.run_verify(init_data_for({"id": 555}), state)
        self.assertEqual(raised.exception.status_code, 403)

    def test_missing_bot_token_is_500_not_403(self):
        state = FakeState()
        with self.assertRaises(HTTPException) as raised:
            self.run_verify(init_data_for(), state, token="")
        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(state.queries, [])

    def test_bad_init_data_is_403_and_never_touches_db(self):
        for label, data in {
            "empty": "",
            "tampered": init_data_for().replace(str(ADMIN_ID), "1"),
            "expired": init_data_for(auth_date=NOW - 10 * 24 * 3600),
            "wrong token": init_data_for(token="999:other"),
            "garbage": "not-a-query-string",
        }.items():
            with self.subTest(label):
                state = FakeState()
                # verify_actor uses wall clock; expired case is old enough
                # for any real "now" after NOW. Others fail HMAC first.
                with self.assertRaises(HTTPException) as raised:
                    self.run_verify(data, state)
                self.assertEqual(raised.exception.status_code, 403)
                self.assertEqual(state.queries, [])

    def test_malformed_user_json_matrix(self):
        # Correctly signed, but the user payload itself is unusable.
        payloads = {
            "not json": "hello",
            "json list": "[1,2]",
            "json string": '"admin"',
            "json number": "42",
            "json null": "null",
            "empty object": "{}",
            "id null": json.dumps({"id": None}),
            "id zero": json.dumps({"id": 0}),
            "id negative": json.dumps({"id": -5}),
            "id letters": json.dumps({"id": "abc"}),
            "id empty string": json.dumps({"id": ""}),
            "missing user field": None,
        }
        for label, user_value in payloads.items():
            with self.subTest(label):
                fields = {"auth_date": str(NOW)}
                if user_value is not None:
                    fields["user"] = user_value
                state = FakeState()
                with self.assertRaises(HTTPException) as raised:
                    self.run_verify(sign_init_data(fields), state)
                self.assertEqual(raised.exception.status_code, 403)
                self.assertEqual(state.queries, [])

    def test_user_id_coercion_quirks(self):
        # BUG-PIN (low severity; Telegram always sends an int id, and the
        # payload is HMAC-signed): float/bool/string ids are coerced with
        # int() instead of rejected -- 42.9 truncates to admin 42.
        for label, raw_id in [("numeric string", str(ADMIN_ID)),
                              ("float truncates", ADMIN_ID + 0.9),
                              ("bool true is 1... but not admin", True)]:
            with self.subTest(label):
                fields = {"auth_date": str(NOW),
                          "user": json.dumps({"id": raw_id})}
                state = FakeState(fetchone=[(str(OWNER_ID),), ADMIN_ROW, None])
                try:
                    actor, _ = self.run_verify(sign_init_data(fields), state)
                    self.assertEqual(actor["user_id"], ADMIN_ID)
                except HTTPException as exc:  # bool case: id 1, stranger
                    self.assertEqual(exc.status_code, 403)

    def test_owner_bootstrap_from_env_when_config_empty(self):
        state = FakeState(fetchone=[None, (str(OWNER_ID),)])
        actor, state = self.run_verify(
            init_data_for({"id": OWNER_ID}, auth_date=NOW), state)
        self.assertEqual(actor["role"], "owner")
        sql = "\n".join(state.sql())
        self.assertIn("INSERT INTO config", sql)
        self.assertIn("INSERT INTO admins", sql)
        self.assertEqual(state.commits, 1)

    def test_corrupt_stored_owner_repaired_from_env(self):
        state = FakeState(fetchone=[("not-a-number",), (str(OWNER_ID),)])
        actor, state = self.run_verify(
            init_data_for({"id": OWNER_ID}, auth_date=NOW), state)
        self.assertEqual(actor["role"], "owner")
        self.assertTrue(any("UPDATE config" in q for q in state.sql()))

    def test_unconfigured_owner_is_503(self):
        for label, stored, env in [
            ("nothing stored, no env", None, ""),
            ("corrupt stored, no env", ("junk",), ""),
            ("zero stored, bad env", ("0",), "abc"),
            ("negative env", None, "-3"),
        ]:
            with self.subTest(label):
                state = FakeState(fetchone=[stored])
                with self.assertRaises(HTTPException) as raised:
                    self.run_verify(init_data_for(auth_date=NOW), state,
                                    owner_env=env)
                self.assertEqual(raised.exception.status_code, 503)

    def test_db_down_is_503_not_403(self):
        for label, exc in [
            ("pool raises HTTP 503", HTTPException(503, "db down")),
            ("psycopg2 operational", psycopg2.OperationalError("down")),
            ("psycopg2 interface", psycopg2.InterfaceError("closed")),
        ]:
            with self.subTest(label):
                index_module._actor_cache.clear()
                with self.patched(
                    BOT_TOKEN={"new": BOT_TOKEN},
                    OWNER_ID={"new": str(OWNER_ID)},
                    PooledConn={"side_effect": exc},
                    _wait_for_db_init={"new": lambda *a, **k: None},
                ), patch("api.index.time.time", return_value=NOW):
                    with self.assertRaises(type(exc)) as raised:
                        verify_actor(init_data_for(auth_date=NOW))
                if isinstance(exc, HTTPException):
                    self.assertEqual(raised.exception.status_code, 503)

    def test_actor_cache_hit_skips_db_and_returns_copy(self):
        state = FakeState(fetchone=[(str(OWNER_ID),), ADMIN_ROW])
        actor1, _ = self.run_verify(init_data_for(auth_date=NOW), state)
        queries_after_first = len(state.queries)
        actor1["role"] = "mutated"
        # Second call: DB would explode if touched.
        with self.patched(
            BOT_TOKEN={"new": BOT_TOKEN},
            OWNER_ID={"new": str(OWNER_ID)},
            PooledConn={"side_effect": AssertionError("DB touched")},
            _wait_for_db_init={"new": lambda *a, **k: None},
        ), patch("api.index.time.time", return_value=NOW):
            actor2 = verify_actor(init_data_for(auth_date=NOW))
        self.assertEqual(actor2["role"], "admin")  # copy, not the mutated dict
        self.assertEqual(len(state.queries), queries_after_first)

    def test_get_me_delegates_to_verify_actor(self):
        with patch("api.index.verify_user", return_value=OWNER) as verify:
            self.assertIs(get_me("signed"), OWNER)
            verify.assert_called_once_with("signed")


class DisplayNameAndPermTests(Base):
    def test_format_display_name_matrix(self):
        cases = [
            ({"first_name": "حازم", "last_name": "أحمد"}, "حازم أحمد"),
            ({"first_name": "حازم"}, "حازم"),
            ({"last_name": "أحمد"}, "أحمد"),
            ({"first_name": "  حازم  ", "last_name": "  أحمد "}, "حازم أحمد"),
            ({"username": "hazem"}, "@hazem"),
            ({"first_name": "", "username": "hazem"}, "@hazem"),
            ({"first_name": " ", "last_name": " ", "username": "hazem"}, "@hazem"),
            ({}, "مستخدم"),
            ({"first_name": None, "username": None}, "مستخدم"),
            ({"first_name": "📚"}, "📚"),
        ]
        for user_info, expected in cases:
            with self.subTest(repr(user_info)):
                self.assertEqual(format_display_name(user_info), expected)

    def test_format_display_name_non_string_ignored(self):
        # Non-string name fields (malformed-but-signed payload) are
        # ignored rather than raising AttributeError.
        for label, user_info in [("int first_name", {"first_name": 5}),
                                 ("list username", {"username": ["x"]})]:
            with self.subTest(label):
                self.assertEqual(format_display_name(user_info), "مستخدم")

    def test_require_perm_matrix(self):
        perms = ["can_create_bank", "can_delete", "can_publish",
                 "can_manage_admins", "can_edit_others_banks"]
        for perm in perms:
            with self.subTest(f"owner always allowed: {perm}"):
                require_perm(make_actor(role="owner", **{perm: False}), perm, "no")
            with self.subTest(f"admin with perm: {perm}"):
                require_perm(make_actor(**{perm: True}), perm, "no")
            with self.subTest(f"admin without perm: {perm}"):
                exc = self.assert_http(403, require_perm,
                                       make_actor(**{perm: False}), perm, "ممنوع")
                self.assertEqual(exc.detail, "ممنوع")
            with self.subTest(f"admin missing perm key: {perm}"):
                actor = make_actor()
                del actor[perm]
                self.assert_http(403, require_perm, actor, perm, "no")

    def test_get_owner_id_precedence(self):
        cases = [
            ("stored wins over env", [("777",)], "100", 777),
            ("corrupt stored falls back to env", [("junk",)], "100", 100),
            ("no stored, env used", [None], "100", 100),
            ("neither", [None], "", None),
            ("stored zero ignored", [("0",)], "", None),
            ("env with spaces", [None], " 100 ", 100),
        ]
        for label, fetchone, env, expected in cases:
            with self.subTest(label):
                state = FakeState(fetchone=fetchone)
                with self.patched(PooledConn={"new": pooled(state)},
                                  OWNER_ID={"new": env}):
                    self.assertEqual(get_owner_id(), expected)

    def test_get_actor_profile_matrix(self):
        with self.subTest("owner without DB admin lookup"):
            state = FakeState()
            with self.patched(PooledConn={"new": pooled(state)}):
                profile = get_actor_profile(OWNER_ID, "المالك", owner_id=OWNER_ID)
            self.assertEqual(profile["role"], "owner")
            self.assertEqual(state.queries, [])
        with self.subTest("no owner configured -> None"):
            with patch("api.index.get_owner_id", return_value=None):
                self.assertIsNone(get_actor_profile(ADMIN_ID))
        with self.subTest("admin row"):
            state = FakeState(fetchone=[ADMIN_ROW])
            with self.patched(PooledConn={"new": pooled(state)}):
                profile = get_actor_profile(ADMIN_ID, owner_id=OWNER_ID)
            self.assertEqual(profile["role"], "admin")
            self.assertTrue(profile["can_create_bank"])
            self.assertFalse(profile["can_delete"])
        with self.subTest("stranger -> None"):
            state = FakeState(fetchone=[None])
            with self.patched(PooledConn={"new": pooled(state)}):
                self.assertIsNone(get_actor_profile(555, owner_id=OWNER_ID))


# --------------------------------------------------------------------------
# 3. Banks: access matrix, CRUD, name validation
# --------------------------------------------------------------------------

class BankAccessMatrixTests(Base):
    def test_require_bank_edit_access_matrix(self):
        cases = [
            ("owner edits own", OWNER, dict(OWN_BANK, owner_id=OWNER_ID), True),
            ("owner edits admin bank", OWNER, OTHER_BANK, True),
            ("owner edits unowned legacy", OWNER, UNOWNED_BANK, True),
            ("admin edits own", ADMIN, OWN_BANK, True),
            ("admin own bank owner_id as str", ADMIN,
             dict(OWN_BANK, owner_id=str(ADMIN_ID)), True),
            ("manager edits other's (flag)", MANAGER, OTHER_BANK, True),
            ("admin edits other's with flag",
             make_actor(can_edit_others_banks=True), OTHER_BANK, True),
            ("admin edits other's without flag", ADMIN, OTHER_BANK, False),
            ("admin edits unowned legacy", ADMIN, UNOWNED_BANK, False),
            # Even can_edit_others_banks does not unlock unowned banks.
            ("manager edits unowned legacy", MANAGER, UNOWNED_BANK, False),
            ("stranger-ish admin, no flags",
             make_actor(user_id=555, can_create_bank=False), OWN_BANK, False),
        ]
        for label, actor, bank, allowed in cases:
            with self.subTest(label):
                if allowed:
                    require_bank_edit_access(actor, bank)
                else:
                    self.assert_http(403, require_bank_edit_access, actor, bank)

    def test_get_bank_record_shapes(self):
        with self.subTest("found"):
            state = FakeState(fetchone=[(4, "بنك", ADMIN_ID, "مشرف")])
            with self.patched(PooledConn={"new": pooled(state)}):
                self.assertEqual(get_bank_record(4),
                                 {"id": 4, "name": "بنك", "owner_id": ADMIN_ID,
                                  "owner_name": "مشرف"})
        with self.subTest("owner_name None falls back to owner label"):
            state = FakeState(fetchone=[(6, "قديم", None, None)])
            with self.patched(PooledConn={"new": pooled(state)}):
                self.assertEqual(get_bank_record(6)["owner_name"], "المالك")
        with self.subTest("missing -> None"):
            state = FakeState(fetchone=[None])
            with self.patched(PooledConn={"new": pooled(state)}):
                self.assertIsNone(get_bank_record(404))
        with self.subTest("cursor reuse locks row and opens no connection"):
            state = FakeState(fetchone=[(4, "بنك", ADMIN_ID, "مشرف")])
            cursor = FakeCursor(state)
            with self.patched(PooledConn={"side_effect": AssertionError}):
                bank = get_bank_record(4, cursor=cursor)
            self.assertEqual(bank["id"], 4)
            self.assertIn("FOR UPDATE", state.sql()[0])

    def test_get_banks_can_edit_can_delete_matrix(self):
        rows = [
            (1, "بنك المالك", OWNER_ID, "المالك", 10, 6, 3, 1),
            (2, "بنكي", ADMIN_ID, "مشرف", 5, 5, 0, 0),
            (3, "بنك غيري", OTHER_ID, "آخر", 2, 1, 1, 0),
            (4, "بنك قديم", None, "المالك", 0, 0, 0, 0),
        ]
        # (actor, [(can_edit, can_delete) per row])
        matrix = [
            ("owner", OWNER, [(True, True)] * 4),
            ("plain admin", ADMIN,
             [(False, False), (True, False), (False, False), (False, False)]),
            ("admin with delete", make_actor(can_delete=True),
             [(False, False), (True, True), (False, False), (False, False)]),
            ("manager edit-others+delete", MANAGER,
             [(True, True), (True, True), (True, True), (False, False)]),
            ("edit-others without delete",
             make_actor(can_edit_others_banks=True),
             [(True, False), (True, False), (True, False), (False, False)]),
        ]
        for label, actor, expected in matrix:
            with self.subTest(label):
                state = FakeState(fetchall=[rows])
                with self.patched(verify_actor={"return_value": actor},
                                  PooledConn={"new": pooled(state)}):
                    banks = get_banks("valid")
                self.assertEqual([(b["can_edit"], b["can_delete"]) for b in banks],
                                 expected)

    def test_get_banks_field_mapping_and_empty(self):
        with self.subTest("counts mapped, order preserved as returned"):
            rows = [(9, "جديد", ADMIN_ID, "مشرف", 7, 4, 2, 1),
                    (8, "أقدم", ADMIN_ID, "مشرف", 0, 0, 0, 0)]
            state = FakeState(fetchall=[rows])
            with self.patched(verify_actor={"return_value": ADMIN},
                              PooledConn={"new": pooled(state)}):
                banks = get_banks("valid")
            self.assertEqual([b["id"] for b in banks], [9, 8])
            self.assertEqual(
                {k: banks[0][k] for k in
                 ("count", "mcq_count", "written_count", "title_count")},
                {"count": 7, "mcq_count": 4, "written_count": 2, "title_count": 1})
            self.assertIn("ORDER BY b.id DESC", state.sql()[0])
        with self.subTest("no banks -> empty list"):
            state = FakeState(fetchall=[[]])
            with self.patched(verify_actor={"return_value": ADMIN},
                              PooledConn={"new": pooled(state)}):
                self.assertEqual(get_banks("valid"), [])


class CreateBankTests(Base):
    def create(self, name, actor=ADMIN, state=None):
        state = state if state is not None else FakeState(fetchone=[(21,)])
        with self.patched(verify_actor={"return_value": actor},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}) as stack:
            result = create_bank(BankRenameReq(name=name), "valid")
        return result, state

    def test_valid_names_accepted_and_trimmed(self):
        cases = [
            ("arabic", "بنك الأحياء", "بنك الأحياء"),
            ("arabic with diacritics", "بَنْكُ الأَحْيَاء", "بَنْكُ الأَحْيَاء"),
            ("english", "Biology 101", "Biology 101"),
            ("emoji", "📚 بنك المراجعة 🧪", "📚 بنك المراجعة 🧪"),
            ("emoji only", "📚📚", "📚📚"),
            ("single char", "أ", "أ"),
            ("digits", "2026", "2026"),
            ("surrounding spaces trimmed", "   بنك   ", "بنك"),
            ("surrounding tabs/newlines trimmed", "\t\nبنك\r\n", "بنك"),
            ("internal spaces kept", "بنك   الأحياء   العام", "بنك   الأحياء   العام"),
            ("punctuation", "بنك (الفصل-1)!", "بنك (الفصل-1)!"),
            ("rtl/ltr mix", "Bank بنك 2", "Bank بنك 2"),
            ("long name 500 chars", "ب" * 500, "ب" * 500),
            # BUG-PIN: no length bound at all (name is TEXT); a 10k-char
            # bank name is accepted by the handler.
            ("very long name 10000 chars", "ب" * 10000, "ب" * 10000),
        ]
        for label, raw, expected in cases:
            with self.subTest(label):
                result, state = self.create(raw)
                self.assertEqual(result, {"id": 21, "name": expected})
                insert_params = state.params_for("INSERT INTO banks")[0]
                self.assertEqual(insert_params[0], expected)
                self.assertEqual(insert_params[1], ADMIN_ID)

    def test_empty_names_rejected_400_before_db(self):
        for label, raw in [("empty", ""), ("spaces", "   "), ("tabs", "\t\t"),
                           ("newlines", "\n\r\n"), ("mixed blank", " \t\n ")]:
            with self.subTest(label):
                state = FakeState()
                with self.patched(verify_actor={"return_value": ADMIN},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(400, create_bank,
                                     BankRenameReq(name=raw), "valid")
                self.assertEqual(state.queries, [])

    def test_permission_gate(self):
        for label, actor, allowed in [
            ("owner", OWNER, True),
            ("admin with can_create_bank", ADMIN, True),
            ("admin without can_create_bank",
             make_actor(can_create_bank=False), False),
            ("manager", MANAGER, True),
        ]:
            with self.subTest(label):
                state = FakeState(fetchone=[(21,)])
                with self.patched(verify_actor={"return_value": actor},
                                  PooledConn={"new": pooled(state)},
                                  write_audit_log={}):
                    if allowed:
                        self.assertEqual(
                            create_bank(BankRenameReq(name="بنك"), "valid")["id"], 21)
                    else:
                        self.assert_http(403, create_bank,
                                         BankRenameReq(name="بنك"), "valid")
                        self.assertEqual(state.queries, [])

    def test_duplicate_name_is_400_with_rollback(self):
        def boom(query, params, cursor):
            raise psycopg2.IntegrityError("duplicate key")
        state = FakeState(execute_hook=boom)
        with self.patched(verify_actor={"return_value": ADMIN},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            self.assert_http(400, create_bank, BankRenameReq(name="موجود"), "valid")
        self.assertEqual(state.rollbacks, 1)
        self.assertEqual(state.commits, 0)

    def test_owner_label_recorded(self):
        for label, actor, expected_label in [
            ("admin label name+tag", ADMIN, "مشرف تجريبي (مشرف)"),
            ("owner label", OWNER, "المالك"),
        ]:
            with self.subTest(label):
                _, state = self.create("بنك", actor=actor)
                self.assertEqual(state.params_for("INSERT INTO banks")[0][2],
                                 expected_label)


class RenameBankTests(Base):
    def rename(self, actor, bank, new_name, state=None):
        state = state if state is not None else FakeState()
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            return rename_bank(bank["id"] if bank else 404,
                               BankRenameReq(name=new_name), "valid"), state

    def test_rename_matrix(self):
        cases = [
            ("owner renames other's", OWNER, OTHER_BANK, "جديد", None),
            ("owner renames unowned", OWNER, UNOWNED_BANK, "جديد", None),
            ("admin renames own", ADMIN, OWN_BANK, "  اسم جديد  ", None),
            ("manager renames other's", MANAGER, OTHER_BANK, "جديد", None),
            ("admin renames other's denied", ADMIN, OTHER_BANK, "جديد", 403),
            ("admin renames unowned denied", ADMIN, UNOWNED_BANK, "جديد", 403),
            ("manager renames unowned denied", MANAGER, UNOWNED_BANK, "جديد", 403),
            ("missing bank", ADMIN, None, "جديد", 404),
            ("empty new name", ADMIN, OWN_BANK, "", 400),
            ("blank new name", ADMIN, OWN_BANK, "   ", 400),
            # Access is checked before name validation: 403 wins over 400.
            ("denied + empty name -> 403 first", ADMIN, OTHER_BANK, "", 403),
            ("missing + empty name -> 404 first", ADMIN, None, "", 404),
        ]
        for label, actor, bank, new_name, error in cases:
            with self.subTest(label):
                if error is None:
                    result, state = self.rename(actor, bank, new_name)
                    self.assertEqual(result, {"status": "ok"})
                    params = state.params_for("UPDATE banks")[0]
                    self.assertEqual(params, (new_name.strip(), bank["id"]))
                    self.assertEqual(state.commits, 1)
                else:
                    state = FakeState()
                    with self.patched(
                            verify_actor={"return_value": actor},
                            get_bank_record={"return_value": bank},
                            PooledConn={"new": pooled(state)},
                            write_audit_log={}):
                        self.assert_http(error, rename_bank,
                                         bank["id"] if bank else 404,
                                         BankRenameReq(name=new_name), "valid")
                    self.assertEqual(state.queries, [])

    def test_rename_duplicate_is_409_not_400(self):
        # Note the inconsistency with create_bank (400 for the same clash).
        def boom(query, params, cursor):
            raise psycopg2.IntegrityError("duplicate key")
        state = FakeState(execute_hook=boom)
        with self.assertRaises(HTTPException) as raised:
            self.rename(ADMIN, OWN_BANK, "موجود", state)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(state.rollbacks, 1)

    def test_rename_rowcount_zero_is_404(self):
        state = FakeState(rowcount=0)
        with self.assertRaises(HTTPException) as raised:
            self.rename(ADMIN, OWN_BANK, "جديد", state)
        self.assertEqual(raised.exception.status_code, 404)

    def test_rename_unicode_names(self):
        for label, name in [("arabic", "بنك الفيزياء"), ("emoji", "⚛️ فيزياء"),
                            ("long", "ف" * 1000)]:
            with self.subTest(label):
                result, state = self.rename(ADMIN, OWN_BANK, name)
                self.assertEqual(result, {"status": "ok"})
                self.assertEqual(state.params_for("UPDATE banks")[0][0], name)


class DeleteBankTests(Base):
    QUESTION_ROWS = [
        ("سؤال اختيار؟", "أ", "ب", "-", "-", '["أ", "ب"]', 1, "شرح", "mcq", "فصل", ""),
        ("سؤال مقالي؟", "-", "-", "-", "-", None, 0, "", "written", "", "الإجابة"),
        ("عنوان محاضرة", "-", "-", "-", "-", None, 0, "", "title", "", ""),
    ]

    def delete(self, actor, bank_row, question_rows=(), rowcounts=None):
        state = FakeState(fetchone=[bank_row], fetchall=[list(question_rows)],
                          rowcounts=rowcounts)
        with self.patched(verify_actor={"return_value": actor},
                          PooledConn={"new": pooled(state)},
                          cleanup_old_logs={}):
            return delete_bank(bank_row[0] if bank_row else 404, "valid"), state

    def test_delete_matrix(self):
        own_row = (OWN_BANK["id"], OWN_BANK["name"], ADMIN_ID, "مشرف")
        other_row = (OTHER_BANK["id"], OTHER_BANK["name"], OTHER_ID, "آخر")
        unowned_row = (UNOWNED_BANK["id"], UNOWNED_BANK["name"], None, None)
        cases = [
            ("owner deletes other's", OWNER, other_row, None),
            ("owner deletes unowned", OWNER, unowned_row, None),
            ("admin+delete deletes own", make_actor(can_delete=True), own_row, None),
            ("manager deletes other's", MANAGER, other_row, None),
            ("admin without can_delete denied even own", ADMIN, own_row, 403),
            ("admin+delete cannot delete other's",
             make_actor(can_delete=True), other_row, 403),
            ("manager cannot delete unowned", MANAGER, unowned_row, 403),
            ("missing bank", OWNER, None, 404),
        ]
        for label, actor, row, error in cases:
            with self.subTest(label):
                if error is None:
                    result, state = self.delete(actor, row, self.QUESTION_ROWS)
                    self.assertEqual(result, {"status": "ok"})
                    self.assertTrue(any(q.startswith("DELETE FROM banks")
                                        for q in state.sql()))
                    self.assertEqual(state.commits, 1)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.delete(actor, row)
                    self.assertEqual(raised.exception.status_code, error)

    def test_delete_permission_checked_before_existence(self):
        # No can_delete -> 403 even for a bank id that does not exist.
        state = FakeState()
        with self.patched(verify_actor={"return_value": ADMIN},
                          PooledConn={"new": pooled(state)},
                          cleanup_old_logs={}):
            self.assert_http(403, delete_bank, 999999, "valid")
        self.assertEqual(state.queries, [])

    def test_delete_snapshot_payload_for_undo(self):
        row = (OWN_BANK["id"], OWN_BANK["name"], ADMIN_ID, "مشرف")
        _, state = self.delete(make_actor(can_delete=True), row,
                               self.QUESTION_ROWS)
        audit_params = state.params_for("INSERT INTO audit_logs")[0]
        payload = json.loads(audit_params[5])
        self.assertEqual(payload["undo_kind"], "restore_bank")
        self.assertEqual(payload["bank_name"], OWN_BANK["name"])
        self.assertEqual(payload["owner_id"], ADMIN_ID)
        self.assertEqual(len(payload["questions"]), 3)
        mcq, written, title = payload["questions"]
        with self.subTest("mcq snapshot"):
            self.assertEqual(mcq["options"], ["أ", "ب"])
            self.assertEqual(mcq["correct_idx"], 1)
            self.assertEqual(mcq["q_type"], "mcq")
        with self.subTest("written snapshot keeps answer"):
            self.assertEqual(written["written_answer"], "الإجابة")
            self.assertEqual(written["options"], [])
        with self.subTest("title snapshot"):
            self.assertEqual(title["q_type"], "title")
        with self.subTest("audit written before delete, same transaction"):
            sql = state.sql()
            audit_at = next(i for i, q in enumerate(sql)
                            if "INSERT INTO audit_logs" in q)
            delete_at = next(i for i, q in enumerate(sql)
                             if q.startswith("DELETE FROM banks"))
            self.assertLess(audit_at, delete_at)

    def test_delete_empty_bank_snapshot(self):
        row = (OWN_BANK["id"], OWN_BANK["name"], ADMIN_ID, "مشرف")
        result, state = self.delete(OWNER, row, [])
        self.assertEqual(result, {"status": "ok"})
        payload = json.loads(state.params_for("INSERT INTO audit_logs")[0][5])
        self.assertEqual(payload["questions"], [])


# --------------------------------------------------------------------------
# 4. Option helpers (normalize / unpack / legacy cols / correct index)
# --------------------------------------------------------------------------

class NormalizeOptionsTests(Base):
    def test_options_list_matrix(self):
        cases = [
            (["أ", "ب"], ["أ", "ب"]),
            ([" أ ", "  ب"], ["أ", "ب"]),
            (["أ", "", "ب"], ["أ", "ب"]),
            (["", "أ", "ب", ""], ["أ", "ب"]),
            (["أ", "   ", "ب", "\t"], ["أ", "ب"]),
            ([None, "أ", None, "ب"], ["أ", "ب"]),
            ([], []),
            ([""], []),
            (["أ"], ["أ"]),
            # Duplicates are kept (two identical options stay two options).
            (["أ", "أ"], ["أ", "أ"]),
            # Non-strings are stringified.
            ([1, 2], ["1", "2"]),
            # Cap at 10.
            ([f"خ{i}" for i in range(15)], [f"خ{i}" for i in range(10)]),
            ([f"خ{i}" for i in range(10)], [f"خ{i}" for i in range(10)]),
            ([f"خ{i}" for i in range(11)], [f"خ{i}" for i in range(10)]),
            # "-" placeholder is dropped from the options list, as it is
            # from legacy opt1..opt4 below.
            (["-", "أ", "ب"], ["أ", "ب"]),
            (["أ", "-", "ب"], ["أ", "ب"]),
        ]
        for raw, expected in cases:
            with self.subTest(repr(raw)[:60]):
                self.assertEqual(normalize_options_list(raw), expected)

    def test_legacy_opt_columns_matrix(self):
        cases = [
            (("أ", "ب", "ج", "د"), ["أ", "ب", "ج", "د"]),
            (("أ", "ب", "-", "-"), ["أ", "ب"]),
            (("أ", "-", "ج", "-"), ["أ", "ج"]),
            (("-", "-", "-", "-"), []),
            (("", "", "", ""), []),
            ((" أ ", " ب ", "", ""), ["أ", "ب"]),
            ((None, "ب", None, "د"), ["ب", "د"]),
        ]
        for raw, expected in cases:
            with self.subTest(repr(raw)):
                self.assertEqual(
                    normalize_options_list(None, *raw), expected)
                self.assertEqual(
                    normalize_options_list([], *raw), expected)  # empty list -> legacy

    def test_options_list_wins_over_legacy_columns(self):
        self.assertEqual(
            normalize_options_list(["س", "ص"], "أ", "ب", "ج", "د"), ["س", "ص"])


class UnpackRowOptionsTests(Base):
    def test_unpack_matrix(self):
        cases = [
            # (o1,o2,o3,o4,options_json) -> options
            (("أ", "ب", "-", "-", '["س", "ص", "ع"]'), ["س", "ص", "ع"]),
            (("أ", "ب", "-", "-", ["س", "ص"]), ["س", "ص"]),       # already parsed
            (("أ", "ب", "ج", "د", None), ["أ", "ب", "ج", "د"]),  # legacy fallback
            (("أ", "ب", "-", "-", None), ["أ", "ب"]),
            (("أ", "-", "ج", "-", ""), ["أ", "ج"]),
            # options_json with <2 usable entries falls back to legacy cols.
            (("أ", "ب", "-", "-", '["س"]'), ["أ", "ب"]),
            (("أ", "ب", "-", "-", '[]'), ["أ", "ب"]),
            (("أ", "ب", "-", "-", '["-", ""]'), ["أ", "ب"]),
            # "-" and blanks filtered from JSON options.
            (("-", "-", "-", "-", '["س", "-", "", "ص"]'), ["س", "ص"]),
            # Whitespace trimmed.
            (("-", "-", "-", "-", '[" س ", " ص"]'), ["س", "ص"]),
            # No silent cap: >10 options surface to caller validation.
            (("-", "-", "-", "-", json.dumps([f"خ{i}" for i in range(12)])),
             [f"خ{i}" for i in range(12)]),
            # Nothing usable anywhere -> [] (not a 1-option list).
            (("أ", "-", "-", "-", None), []),
            ((None, None, None, None, None), []),
            (("-", "-", "-", "-", '["س"]'), []),
        ]
        for row, expected in cases:
            with self.subTest(repr(row)[:70]):
                self.assertEqual(unpack_row_options(row), expected)

    def test_unpack_malformed_json_falls_back_to_legacy(self):
        # A corrupt options_json falls back to the legacy columns instead
        # of raising (which 500'd get_questions/copy/delete-bank snapshot).
        for label, bad in [("not json", "not json"), ("truncated", '["أ",'),
                           ("bare word", "abc")]:
            with self.subTest(label):
                self.assertEqual(
                    unpack_row_options(("أ", "ب", "-", "-", bad)),
                    ["أ", "ب"])

    def test_unpack_json_object_falls_back_to_legacy(self):
        # options_json stored as a JSON object (non-list) falls back to
        # the legacy columns instead of being iterated as its keys.
        self.assertEqual(
            unpack_row_options(("أ", "ب", "-", "-", '{"س": 1, "ص": 2}')),
            ["أ", "ب"])

    def test_legacy_four_cols_matrix(self):
        cases = [
            ([], ("-", "-", "-", "-")),
            (["أ"], ("أ", "-", "-", "-")),
            (["أ", "ب"], ("أ", "ب", "-", "-")),
            (["أ", "ب", "ج"], ("أ", "ب", "ج", "-")),
            (["أ", "ب", "ج", "د"], ("أ", "ب", "ج", "د")),
            (["أ", "ب", "ج", "د", "هـ", "و"], ("أ", "ب", "ج", "د")),  # 5th+ only in JSON
        ]
        for opts, expected in cases:
            with self.subTest(repr(opts)):
                self.assertEqual(legacy_four_cols(opts), expected)


class ParseCorrectIndexTests(Base):
    OPTS = ["القاهرة", "الرياض", "بغداد", "دمشق"]

    def test_parse_matrix(self):
        cases = [
            ("القاهرة", 0), ("الرياض", 1), ("  بغداد  ", 2),
            ("1", 0), ("2", 1), ("4", 3), ("2.0", 1), (3, 2), (1.0, 0),
            ("A", 0), ("b", 1), ("C.", 2), ("D)", 3),
            ("أ", 0), ("ا", 0), ("ب", 1), ("ج", 2), ("د", 3),
            ("هـ", None),          # 5th letter but only 4 options
            ("5", None), ("0", None), ("-1", None), ("99", None),
            ("E", None), ("ز", None),
            ("", None), ("   ", None), (None, None), ("nan", None),
            ("NaN", None), ("-", None), ("غير موجود", None),
            ("القاهره", None),      # ة/ه mismatch is not normalised
        ]
        for raw, expected in cases:
            with self.subTest(repr(raw)):
                self.assertEqual(parse_correct_index(raw, self.OPTS), expected)

    def test_text_match_beats_number_and_letter(self):
        # An option literally named "B" or "2" wins over letter/number parsing.
        with self.subTest("option named B"):
            self.assertEqual(parse_correct_index("B", ["x", "y", "B"]), 2)
        with self.subTest("option named 2"):
            self.assertEqual(parse_correct_index("2", ["x", "y", "2"]), 2)
        with self.subTest("case/space-insensitive text"):
            self.assertEqual(parse_correct_index("new   york", ["New York", "Boston"]), 0)


# --------------------------------------------------------------------------
# 5. Questions: list / add
# --------------------------------------------------------------------------

def question_row(qid=7, question="سؤال؟", opts=("أ", "ب", "-", "-"),
                 options_json=None, correct_idx=0, explanation="",
                 q_type="mcq", category="", written_answer=""):
    return (qid, question, *opts, options_json, correct_idx, explanation,
            q_type, category, written_answer)


class GetQuestionsTests(Base):
    def fetch(self, rows, actor=ADMIN, bank=OWN_BANK):
        state = FakeState(fetchall=[rows])
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)}):
            response = get_questions(bank["id"] if bank else 404, "valid")
        return json.loads(response.body), state

    def test_access_and_existence(self):
        for label, actor, bank, error in [
            ("missing bank", ADMIN, None, 404),
            ("other admin's bank", ADMIN, OTHER_BANK, 403),
            ("unowned legacy bank", ADMIN, UNOWNED_BANK, 403),
            ("manager on unowned", MANAGER, UNOWNED_BANK, 403),
        ]:
            with self.subTest(label):
                state = FakeState()
                with self.patched(verify_actor={"return_value": actor},
                                  get_bank_record={"return_value": bank},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(error, get_questions, 4, "valid")
                self.assertEqual(state.queries, [])
        for label, actor, bank in [("owner on other's", OWNER, OTHER_BANK),
                                   ("manager on other's", MANAGER, OTHER_BANK),
                                   ("admin on own", ADMIN, OWN_BANK)]:
            with self.subTest(label):
                result, _ = self.fetch([], actor=actor, bank=bank)
                self.assertEqual(result, [])

    def test_row_shaping_matrix(self):
        rows = [
            question_row(1, "اختيار؟", options_json='["أ", "ب", "ج"]',
                         correct_idx=2, explanation="لأن", category=" فصل 1 "),
            question_row(2, "قديم؟", opts=("س", "ص", "-", "-"), correct_idx=1),
            question_row(3, "مقالي؟", q_type="written", written_answer=" الإجابة ",
                         correct_idx=0),
            question_row(4, "عنوان", q_type="title"),
            question_row(5, "نوع غريب؟", q_type="MCQ", correct_idx=0),
            question_row(6, "صحيح خارج النطاق؟", correct_idx=9),
            question_row(7, "صحيح سالب؟", correct_idx=-1),
            question_row(8, "صحيح نصي؟", correct_idx="1"),
        ]
        result, _ = self.fetch(rows)
        by_id = {r["id"]: r for r in result}
        with self.subTest("mcq from options_json"):
            r = by_id[1]
            self.assertEqual(r["options"], ["أ", "ب", "ج"])
            self.assertEqual((r["opt1"], r["opt2"], r["opt3"], r["opt4"]),
                             ("أ", "ب", "ج", "-"))
            self.assertEqual(r["correct_idx"], 2)
            self.assertEqual(r["category"], "فصل 1")
            self.assertEqual(r["explanation"], "لأن")
        with self.subTest("mcq legacy columns"):
            self.assertEqual(by_id[2]["options"], ["س", "ص"])
            self.assertEqual(by_id[2]["correct_idx"], 1)
        with self.subTest("written has no options, keeps answer"):
            r = by_id[3]
            self.assertEqual(r["options"], [])
            self.assertEqual(r["written_answer"], "الإجابة")
            self.assertEqual((r["opt1"], r["opt4"]), ("-", "-"))
        with self.subTest("title"):
            self.assertEqual(by_id[4]["q_type"], "title")
            self.assertEqual(by_id[4]["options"], [])
        with self.subTest("q_type case normalised"):
            self.assertEqual(by_id[5]["q_type"], "mcq")
            self.assertEqual(by_id[5]["options"], ["أ", "ب"])
        with self.subTest("correct_idx out of range clamped to 0"):
            self.assertEqual(by_id[6]["correct_idx"], 0)
            self.assertEqual(by_id[7]["correct_idx"], 0)
        with self.subTest("correct_idx non-int clamped to 0"):
            self.assertEqual(by_id[8]["correct_idx"], 0)

    def test_correct_idx_bool_passes_through(self):
        # BUG-PIN (cosmetic): isinstance(True, int) is True, so a stored
        # boolean correct_idx is returned as-is instead of clamped.
        result, _ = self.fetch([question_row(1, correct_idx=True)])
        self.assertIs(result[0]["correct_idx"], True)


class AddQuestionTests(Base):
    def add(self, req, actor=ADMIN, bank=OWN_BANK, existing_ids=(7, 9),
            new_id=12):
        state = FakeState(fetchone=[(new_id,)],
                          fetchall=[[(i,) for i in existing_ids]])
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = add_question(req, "valid")
        return result, state

    def inserted_params(self, state):
        return state.params_for("INSERT INTO questions")[0]

    def test_access_and_existence(self):
        req = QuestionCreate(bank_id=4, question="س؟", options=["أ", "ب"])
        for label, actor, bank, error in [
            ("missing bank", ADMIN, None, 404),
            ("other's bank", ADMIN, OTHER_BANK, 403),
            ("unowned bank", ADMIN, UNOWNED_BANK, 403),
        ]:
            with self.subTest(label):
                state = FakeState()
                with self.patched(verify_actor={"return_value": actor},
                                  get_bank_record={"return_value": bank},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(error, add_question, req, "valid")
                self.assertEqual(state.queries, [])

    def test_mcq_happy_path_stored_fields(self):
        req = QuestionCreate(bank_id=4, question="  ما العاصمة؟  ",
                             options=[" القاهرة ", "الرياض", "بغداد"],
                             correct_idx=1, explanation=" شرح ",
                             category=" جغرافيا ")
        result, state = self.add(req)
        self.assertEqual(result, {"status": "ok"})
        params = self.inserted_params(state)
        # (bank, q, o1..o4, options_json, correct, expl, type, cat, written)
        self.assertEqual(params[1], "ما العاصمة؟")
        self.assertEqual(params[2:6], ("القاهرة", "الرياض", "بغداد", "-"))
        self.assertEqual(json.loads(params[6]), ["القاهرة", "الرياض", "بغداد"])
        self.assertEqual(params[7], 1)
        self.assertEqual(params[8], "شرح")
        self.assertEqual(params[9], "mcq")
        self.assertEqual(params[10], "جغرافيا")
        self.assertEqual(state.commits, 1)

    def test_empty_option_remap_every_position(self):
        # Contract (frontend remaps before sending): correct_idx indexes
        # the CLEANED option list. For every empty-slot position and every
        # correct choice among the survivors, the stored correct_idx must
        # point at that same text in the stored options.
        survivors = ["أ", "ب", "ج"]
        for empty_at in range(5):
            raw = survivors[:empty_at] + [""] + survivors[empty_at:]
            for correct_text in survivors:
                with self.subTest(empty_at=empty_at, correct=correct_text):
                    cleaned = [o for o in raw if o]
                    req = QuestionCreate(
                        bank_id=4, question="س؟", options=raw,
                        correct_idx=cleaned.index(correct_text))
                    _, state = self.add(req)
                    params = self.inserted_params(state)
                    stored_opts = json.loads(params[6])
                    self.assertEqual(stored_opts, survivors)
                    self.assertEqual(stored_opts[params[7]], correct_text)

    def test_multiple_empty_options_remap(self):
        for label, raw, correct_idx, expected_text in [
            ("empties both ends", ["", "أ", "ب", ""], 1, "ب"),
            ("whitespace empties", ["  ", "أ", "\t", "ب"], 0, "أ"),
            ("all but two empty", ["", "", "أ", "", "ب", ""], 0, "أ"),
        ]:
            with self.subTest(label):
                req = QuestionCreate(bank_id=4, question="س؟", options=raw,
                                     correct_idx=correct_idx)
                _, state = self.add(req)
                params = self.inserted_params(state)
                self.assertEqual(json.loads(params[6]), ["أ", "ب"])
                self.assertEqual(json.loads(params[6])[params[7]], expected_text)

    def test_pre_remap_index_is_not_corrected_by_backend(self):
        # BUG-PIN / contract hazard: if a client sends the RAW index
        # (before empty removal), the backend silently stores it against
        # the cleaned list -- here raw index 2 meant "ب" but stored
        # correct_idx=2 points at "ج". Only the frontend remap prevents
        # a wrong answer key.
        req = QuestionCreate(bank_id=4, question="س؟",
                             options=["أ", "", "ب", "ج"], correct_idx=2)
        _, state = self.add(req)
        params = self.inserted_params(state)
        self.assertEqual(json.loads(params[6]), ["أ", "ب", "ج"])
        self.assertEqual(json.loads(params[6])[params[7]], "ج")  # not "ب"

    def test_validation_matrix(self):
        bad = [
            ("empty question", dict(question="", options=["أ", "ب"])),
            ("blank question", dict(question="   ", options=["أ", "ب"])),
            ("no options", dict(question="س؟", options=[])),
            ("one option", dict(question="س؟", options=["أ"])),
            ("options all empty", dict(question="س؟", options=["", " ", ""])),
            ("options one real one empty", dict(question="س؟", options=["أ", ""])),
            ("correct_idx negative",
             dict(question="س؟", options=["أ", "ب"], correct_idx=-1)),
            ("correct_idx == len",
             dict(question="س؟", options=["أ", "ب"], correct_idx=2)),
            ("correct_idx huge",
             dict(question="س؟", options=["أ", "ب"], correct_idx=999)),
            # 11 options truncate to 10 first, so index 10 is then invalid.
            ("correct_idx past truncation",
             dict(question="س؟", options=[f"خ{i}" for i in range(11)],
                  correct_idx=10)),
            ("written empty text",
             dict(question=" ", q_type="written", written_answer="ج")),
            ("title empty text", dict(question="", q_type="title")),
        ]
        for label, kwargs in bad:
            with self.subTest(label):
                state = FakeState()
                with self.patched(verify_actor={"return_value": ADMIN},
                                  get_bank_record={"return_value": OWN_BANK},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(400, add_question,
                                     QuestionCreate(bank_id=4, **kwargs), "valid")
                self.assertEqual(state.queries, [])

    def test_option_count_bounds(self):
        for label, count, correct in [("2 options", 2, 1), ("4 options", 4, 3),
                                      ("10 options", 10, 9),
                                      ("11 options truncated", 11, 9),
                                      ("20 options truncated", 20, 0)]:
            with self.subTest(label):
                opts = [f"خ{i}" for i in range(count)]
                req = QuestionCreate(bank_id=4, question="س؟", options=opts,
                                     correct_idx=correct)
                _, state = self.add(req)
                stored = json.loads(self.inserted_params(state)[6])
                self.assertEqual(stored, opts[:10])

    def test_legacy_opt_columns_input(self):
        for label, kwargs, expected in [
            ("opt1..opt4", dict(opt1="أ", opt2="ب", opt3="ج", opt4="د"),
             ["أ", "ب", "ج", "د"]),
            ("dashes dropped", dict(opt1="أ", opt2="ب", opt3="-", opt4="-"),
             ["أ", "ب"]),
            ("gap dropped", dict(opt1="أ", opt2="-", opt3="ج", opt4="-"),
             ["أ", "ج"]),
        ]:
            with self.subTest(label):
                req = QuestionCreate(bank_id=4, question="س؟", correct_idx=0,
                                     **kwargs)
                _, state = self.add(req)
                self.assertEqual(json.loads(self.inserted_params(state)[6]),
                                 expected)

    def test_q_type_matrix(self):
        cases = [
            # (raw q_type, stored type, options stored, written stored)
            # Note: mcq rows keep a stray written_answer as sent; only
            # title clears it.
            ("mcq", "mcq", ["أ", "ب"], "الإجابة"),
            ("MCQ", "mcq", ["أ", "ب"], "الإجابة"),
            (" mcq ", "mcq", ["أ", "ب"], "الإجابة"),
            ("written", "written", [], "الإجابة"),
            ("Written", "written", [], "الإجابة"),
            ("title", "title", [], ""),
            ("TITLE", "title", [], ""),
            ("essay", "mcq", ["أ", "ب"], "الإجابة"),  # unknown -> mcq
            ("", "mcq", ["أ", "ب"], "الإجابة"),
            (None, "mcq", ["أ", "ب"], "الإجابة"),
        ]
        for raw_type, stored_type, stored_opts, stored_written in cases:
            with self.subTest(repr(raw_type)):
                req = QuestionCreate(
                    bank_id=4, question="نص", q_type=raw_type,
                    options=["أ", "ب"], correct_idx=1,
                    written_answer="الإجابة")
                _, state = self.add(req)
                params = self.inserted_params(state)
                self.assertEqual(params[9], stored_type)
                self.assertEqual(json.loads(params[6]), stored_opts)
                self.assertEqual(params[11], stored_written)
                if stored_type != "mcq":
                    self.assertEqual(params[7], 0)  # correct_idx reset

    def test_written_and_title_ignore_option_validation(self):
        for label, kwargs in [
            ("written no options", dict(q_type="written", options=[])),
            ("written one option", dict(q_type="written", options=["أ"])),
            ("written bad correct_idx",
             dict(q_type="written", options=["أ", "ب"], correct_idx=99)),
            ("written empty answer", dict(q_type="written", written_answer="")),
            ("title with options", dict(q_type="title", options=["أ", "ب"])),
        ]:
            with self.subTest(label):
                req = QuestionCreate(bank_id=4, question="نص", **kwargs)
                result, _ = self.add(req)
                self.assertEqual(result, {"status": "ok"})

    def test_insert_position_matrix(self):
        # existing ids [7, 9], new id 12; positions are rewritten 1..n.
        cases = [
            ("append (None)", None, [(1, 7, 4), (2, 9, 4), (3, 12, 4)]),
            ("at start (0)", 0, [(1, 12, 4), (2, 7, 4), (3, 9, 4)]),
            ("after first", 7, [(1, 7, 4), (2, 12, 4), (3, 9, 4)]),
            ("after last", 9, [(1, 7, 4), (2, 9, 4), (3, 12, 4)]),
        ]
        for label, insert_after, expected_updates in cases:
            with self.subTest(label):
                req = QuestionCreate(bank_id=4, question="س؟",
                                     options=["أ", "ب"],
                                     insert_after_id=insert_after)
                _, state = self.add(req)
                updates = state.params_for("UPDATE questions SET position")
                self.assertEqual(updates, expected_updates)
        with self.subTest("into empty bank"):
            req = QuestionCreate(bank_id=4, question="س؟", options=["أ", "ب"])
            _, state = self.add(req, existing_ids=())
            self.assertEqual(state.params_for("UPDATE questions SET position"),
                             [(1, 12, 4)])

    def test_insert_after_unknown_id_rejected(self):
        for label, insert_after in [("unknown id", 12345), ("negative", -1),
                                    ("id from another bank", 555)]:
            with self.subTest(label):
                req = QuestionCreate(bank_id=4, question="س؟",
                                     options=["أ", "ب"],
                                     insert_after_id=insert_after)
                state = FakeState(fetchall=[[(7,), (9,)]])
                with self.patched(verify_actor={"return_value": ADMIN},
                                  get_bank_record={"return_value": OWN_BANK},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(400, add_question, req, "valid")
                self.assertFalse(any("INSERT INTO questions" in q
                                     for q in state.sql()))

    def test_no_length_bounds_on_text_fields(self):
        # BUG-PIN: question/options/explanation/category/written_answer
        # have no length validation (all TEXT). Telegram poll limits
        # (300-char question / 100-char option) are only hit at publish.
        req = QuestionCreate(
            bank_id=4, question="س" * 5000,
            options=["أ" * 2000, "ب" * 2000], correct_idx=0,
            explanation="ش" * 5000, category="ف" * 1000)
        result, state = self.add(req)
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(len(self.inserted_params(state)[1]), 5000)


# --------------------------------------------------------------------------
# 6. Questions: update / move / copy / delete / reorder
# --------------------------------------------------------------------------

class UpdateQuestionTests(Base):
    def update(self, req, actor=ADMIN, bank=OWN_BANK, question_bank_id=4,
               rowcount=1):
        state = FakeState(
            fetchone=[(question_bank_id,) if question_bank_id else None],
            rowcount=rowcount)
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = update_question(7, req, "valid")
        return result, state

    def test_existence_and_access_matrix(self):
        req = QuestionUpdate(question="س؟", options=["أ", "ب"])
        cases = [
            ("question missing", ADMIN, OWN_BANK, None, 404),
            ("bank missing", ADMIN, None, 4, 404),
            ("other's bank", ADMIN, OTHER_BANK, 5, 403),
            ("unowned bank", ADMIN, UNOWNED_BANK, 6, 403),
            ("manager unowned", MANAGER, UNOWNED_BANK, 6, 403),
        ]
        for label, actor, bank, q_bank, error in cases:
            with self.subTest(label):
                with self.assertRaises(HTTPException) as raised:
                    self.update(req, actor=actor, bank=bank,
                                question_bank_id=q_bank)
                self.assertEqual(raised.exception.status_code, error)
        for label, actor, bank in [("owner other's", OWNER, OTHER_BANK),
                                   ("manager other's", MANAGER, OTHER_BANK),
                                   ("admin own", ADMIN, OWN_BANK)]:
            with self.subTest(label):
                result, _ = self.update(req, actor=actor, bank=bank,
                                        question_bank_id=bank["id"])
                self.assertEqual(result, {"status": "ok"})

    def test_update_validation_matrix(self):
        bad = [
            ("empty question", dict(question="", options=["أ", "ب"])),
            ("blank question", dict(question="  ", options=["أ", "ب"])),
            ("one option", dict(question="س؟", options=["أ"])),
            ("no options", dict(question="س؟", options=[])),
            ("correct out of range",
             dict(question="س؟", options=["أ", "ب"], correct_idx=2)),
            ("correct negative",
             dict(question="س؟", options=["أ", "ب"], correct_idx=-1)),
        ]
        for label, kwargs in bad:
            with self.subTest(label):
                with self.assertRaises(HTTPException) as raised:
                    self.update(QuestionUpdate(**kwargs))
                self.assertEqual(raised.exception.status_code, 400)

    def test_update_stored_fields_and_type_conversion(self):
        cases = [
            ("mcq edit", dict(question="جديد؟", options=["أ", "", "ب", "ج"],
                              correct_idx=2, explanation="ش", category="ف"),
             (["أ", "ب", "ج"], 2, "mcq", "")),
            ("mcq -> written clears options",
             dict(question="مقالي؟", q_type="written", options=["أ", "ب"],
                  correct_idx=1, written_answer="جواب"),
             ([], 0, "written", "جواب")),
            ("written -> mcq", dict(question="اختيار؟", q_type="mcq",
                                    options=["أ", "ب"], correct_idx=1),
             (["أ", "ب"], 1, "mcq", "")),
            ("mcq -> title clears answer",
             dict(question="عنوان", q_type="title", written_answer="جواب"),
             ([], 0, "title", "")),
            ("unknown type -> mcq",
             dict(question="س؟", q_type="essay", options=["أ", "ب"]),
             (["أ", "ب"], 0, "mcq", "")),
        ]
        for label, kwargs, (opts, correct, q_type, written) in cases:
            with self.subTest(label):
                _, state = self.update(QuestionUpdate(**kwargs))
                params = state.params_for("UPDATE questions")[0]
                # (q,o1..o4,json,correct,expl,type,cat,written,q_id,bank_id)
                self.assertEqual(json.loads(params[5]), opts)
                self.assertEqual(params[6], correct)
                self.assertEqual(params[8], q_type)
                self.assertEqual(params[10], written)
                self.assertEqual(params[11:], (7, OWN_BANK["id"]))

    def test_update_rowcount_zero_is_409(self):
        req = QuestionUpdate(question="س؟", options=["أ", "ب"])
        with self.assertRaises(HTTPException) as raised:
            self.update(req, rowcount=0)
        self.assertEqual(raised.exception.status_code, 409)


class MoveCopyDeleteQuestionTests(Base):
    SRC = {"id": 4, "name": "مصدر", "owner_id": ADMIN_ID, "owner_name": "مشرف"}
    DST = {"id": 8, "name": "هدف", "owner_id": ADMIN_ID, "owner_name": "مشرف"}
    DST_OTHER = {"id": 9, "name": "هدف غيري", "owner_id": OTHER_ID,
                 "owner_name": "آخر"}
    SRC_OTHER = {"id": 5, "name": "مصدر غيري", "owner_id": OTHER_ID,
                 "owner_name": "آخر"}

    def bank_lookup(self, mapping):
        return lambda bank_id, cursor=None: mapping.get(bank_id)

    def move(self, actor=ADMIN, src=SRC, dst=DST, q_bank_id=4, rowcount=1):
        state = FakeState(fetchone=[(q_bank_id,) if q_bank_id else None],
                          rowcount=rowcount)
        mapping = {b["id"]: b for b in (src, dst) if b}
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"new": self.bank_lookup(mapping)},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = move_question(7, TransferQuestionReq(
                target_bank_id=dst["id"] if dst else 404), "valid")
        return result, state

    def test_move_matrix(self):
        cases = [
            ("own -> own", ADMIN, self.SRC, self.DST, 4, None),
            ("same bank move allowed", ADMIN, self.SRC, self.SRC, 4, None),
            ("owner moves other's", OWNER, self.SRC_OTHER, self.DST_OTHER, 5, None),
            ("manager moves other's", MANAGER, self.SRC_OTHER, self.DST, 5, None),
            ("question missing", ADMIN, self.SRC, self.DST, None, 404),
            ("source bank missing", ADMIN, None, self.DST, 4, 404),
            ("target bank missing", ADMIN, self.SRC, None, 4, 404),
            ("no access to source", ADMIN, self.SRC_OTHER, self.DST, 5, 403),
            ("no access to target", ADMIN, self.SRC, self.DST_OTHER, 4, 403),
            ("unowned source", ADMIN, UNOWNED_BANK, self.DST, 6, 403),
            ("unowned target", ADMIN, self.SRC, UNOWNED_BANK, 4, 403),
        ]
        for label, actor, src, dst, q_bank, error in cases:
            with self.subTest(label):
                if error is None:
                    result, state = self.move(actor, src, dst, q_bank)
                    self.assertEqual(result, {"status": "ok"})
                    params = state.params_for("UPDATE questions SET bank_id")[0]
                    self.assertEqual(params, (dst["id"], 7, src["id"]))
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.move(actor, src, dst, q_bank)
                    self.assertEqual(raised.exception.status_code, error)

    def test_move_rowcount_zero_is_409(self):
        with self.assertRaises(HTTPException) as raised:
            self.move(rowcount=0)
        self.assertEqual(raised.exception.status_code, 409)

    # copy ------------------------------------------------------------
    COPY_ROW = (4, "سؤال؟", "أ", "ب", "-", "-", '["أ", "ب", "ج"]', 2,
                "شرح", "mcq", "فصل", "")

    def copy(self, actor=ADMIN, src=SRC, dst=DST, row=COPY_ROW,
             locked_bank_id=4):
        state = FakeState(fetchone=[row, (locked_bank_id,)])
        mapping = {b["id"]: b for b in (src, dst) if b}
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"new": self.bank_lookup(mapping)},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = copy_question(7, TransferQuestionReq(
                target_bank_id=dst["id"] if dst else 404), "valid")
        return result, state

    def test_copy_matrix(self):
        cases = [
            ("own -> own", ADMIN, self.SRC, self.DST, self.COPY_ROW, None),
            ("same bank copy", ADMIN, self.SRC, self.SRC, self.COPY_ROW, None),
            ("owner copies other's", OWNER, self.SRC_OTHER, self.DST,
             (5,) + self.COPY_ROW[1:], None),
            ("question missing", ADMIN, self.SRC, self.DST, None, 404),
            ("source bank missing", ADMIN, None, self.DST, self.COPY_ROW, 404),
            ("target bank missing", ADMIN, self.SRC, None, self.COPY_ROW, 404),
            ("no access to source", ADMIN, self.SRC_OTHER, self.DST,
             (5,) + self.COPY_ROW[1:], 403),
            ("no access to target", ADMIN, self.SRC, self.DST_OTHER,
             self.COPY_ROW, 403),
        ]
        for label, actor, src, dst, row, error in cases:
            with self.subTest(label):
                locked = row[0] if row else 4
                if error is None:
                    result, state = self.copy(actor, src, dst, row, locked)
                    self.assertEqual(result, {"status": "ok"})
                    params = state.params_for("INSERT INTO questions")[0]
                    self.assertEqual(params[0], dst["id"])
                    self.assertEqual(params[1], "سؤال؟")
                    self.assertEqual(json.loads(params[6]), ["أ", "ب", "ج"])
                    self.assertEqual(params[7], 2)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.copy(actor, src, dst, row, locked)
                    self.assertEqual(raised.exception.status_code, error)

    def test_copy_preserves_written_and_title(self):
        for label, row in [
            ("written", (4, "مقالي؟", "-", "-", "-", "-", None, 0, "",
                         "written", "فصل", "الجواب")),
            ("title", (4, "عنوان", "-", "-", "-", "-", None, 0, "",
                       "title", "", "")),
        ]:
            with self.subTest(label):
                _, state = self.copy(row=row)
                params = state.params_for("INSERT INTO questions")[0]
                self.assertEqual(json.loads(params[6]), [])
                self.assertEqual(params[9], row[9])
                self.assertEqual(params[11], row[11])

    def test_copy_concurrent_move_is_409(self):
        with self.assertRaises(HTTPException) as raised:
            self.copy(locked_bank_id=999)
        self.assertEqual(raised.exception.status_code, 409)

    def test_copy_inconsistent_row_keeps_bad_correct_idx(self):
        # BUG-PIN: copying a legacy row whose options unpack to [] keeps
        # correct_idx=3 verbatim, producing an mcq with no options and an
        # out-of-range answer key in the target bank.
        row = (4, "تالف؟", "أ", "-", "-", "-", None, 3, "", "mcq", "", "")
        _, state = self.copy(row=row)
        params = state.params_for("INSERT INTO questions")[0]
        self.assertEqual(json.loads(params[6]), [])
        self.assertEqual(params[7], 3)

    # delete ----------------------------------------------------------
    def delete_q(self, actor, bank=OWN_BANK, q_bank_id=4, rowcount=1):
        state = FakeState(fetchone=[(q_bank_id,) if q_bank_id else None],
                          rowcount=rowcount)
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = delete_question(7, "valid")
        return result, state

    def test_delete_question_matrix(self):
        deleter = make_actor(can_delete=True)
        cases = [
            ("owner deletes other's", OWNER, OTHER_BANK, 5, None),
            ("admin+delete own", deleter, OWN_BANK, 4, None),
            ("manager other's", MANAGER, OTHER_BANK, 5, None),
            ("no can_delete", ADMIN, OWN_BANK, 4, 403),
            ("can_delete but other's bank", deleter, OTHER_BANK, 5, 403),
            ("can_delete but unowned", deleter, UNOWNED_BANK, 6, 403),
            ("question missing", deleter, OWN_BANK, None, 404),
            ("bank missing", deleter, None, 4, 404),
        ]
        for label, actor, bank, q_bank, error in cases:
            with self.subTest(label):
                if error is None:
                    result, state = self.delete_q(actor, bank, q_bank)
                    self.assertEqual(result, {"status": "ok"})
                    self.assertEqual(
                        state.params_for("DELETE FROM questions")[0],
                        (7, bank["id"]))
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.delete_q(actor, bank, q_bank)
                    self.assertEqual(raised.exception.status_code, error)

    def test_delete_permission_before_lookup(self):
        state = FakeState()
        with self.patched(verify_actor={"return_value": ADMIN},
                          PooledConn={"new": pooled(state)}):
            self.assert_http(403, delete_question, 7, "valid")
        self.assertEqual(state.queries, [])

    def test_delete_rowcount_zero_is_409(self):
        with self.assertRaises(HTTPException) as raised:
            self.delete_q(make_actor(can_delete=True), rowcount=0)
        self.assertEqual(raised.exception.status_code, 409)


class ReorderQuestionsTests(Base):
    def reorder(self, ids, current, actor=ADMIN, bank=OWN_BANK):
        state = FakeState(fetchall=[[(i,) for i in current]])
        with self.patched(verify_actor={"return_value": actor},
                          get_bank_record={"return_value": bank},
                          PooledConn={"new": pooled(state)},
                          write_audit_log={}):
            result = update_question_order(
                bank["id"] if bank else 404,
                QuestionOrderUpdate(question_ids=ids), "valid")
        return result, state

    def test_reorder_matrix(self):
        cases = [
            ("identity", [7, 9, 11], [7, 9, 11], None),
            ("reverse", [11, 9, 7], [7, 9, 11], None),
            ("rotate", [9, 11, 7], [7, 9, 11], None),
            ("single", [7], [7], None),
            ("empty bank, empty order", [], [], None),
            ("missing one", [7, 9], [7, 9, 11], 400),
            ("extra unknown", [7, 9, 11, 13], [7, 9, 11], 400),
            ("completely different", [1, 2], [7, 9], 400),
            ("empty order, non-empty bank", [], [7], 400),
            ("order for empty bank", [7], [], 400),
        ]
        for label, ids, current, error in cases:
            with self.subTest(label):
                if error is None:
                    result, state = self.reorder(ids, current)
                    self.assertEqual(result, {"status": "ok"})
                    updates = state.params_for("UPDATE questions SET position")
                    if ids:
                        self.assertEqual(updates, [(ids, OWN_BANK["id"], ids)])
                    else:
                        self.assertEqual(updates, [])  # no UPDATE for empty
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.reorder(ids, current)
                    self.assertEqual(raised.exception.status_code, error)

    def test_reorder_duplicates_rejected_before_db(self):
        for label, ids in [("pair dup", [7, 7]), ("dup in longer", [7, 9, 7]),
                           ("all same", [7, 7, 7])]:
            with self.subTest(label):
                state = FakeState()
                with self.patched(verify_actor={"return_value": ADMIN},
                                  get_bank_record={"return_value": OWN_BANK},
                                  PooledConn={"new": pooled(state)}):
                    self.assert_http(400, update_question_order, 4,
                                     QuestionOrderUpdate(question_ids=ids),
                                     "valid")
                self.assertEqual(state.queries, [])

    def test_reorder_access_matrix(self):
        for label, actor, bank, error in [
            ("missing bank", ADMIN, None, 404),
            ("other's bank", ADMIN, OTHER_BANK, 403),
            ("unowned", ADMIN, UNOWNED_BANK, 403),
        ]:
            with self.subTest(label):
                with self.assertRaises(HTTPException) as raised:
                    self.reorder([7], [7], actor=actor, bank=bank)
                self.assertEqual(raised.exception.status_code, error)
        with self.subTest("manager reorders other's"):
            result, _ = self.reorder([9, 7], [7, 9], actor=MANAGER,
                                     bank=OTHER_BANK)
            self.assertEqual(result, {"status": "ok"})


class RequestModelValidationTests(Base):
    def test_question_create_defaults(self):
        req = QuestionCreate(bank_id=4, question="س؟")
        self.assertEqual(req.q_type, "mcq")
        self.assertEqual(req.correct_idx, 0)
        self.assertIsNone(req.options)
        self.assertIsNone(req.insert_after_id)
        self.assertEqual((req.opt1, req.opt2, req.opt3, req.opt4),
                         ("", "", "", ""))

    def test_model_rejects_bad_shapes(self):
        cases = [
            ("question missing", lambda: QuestionCreate(bank_id=4)),
            ("bank_id missing", lambda: QuestionCreate(question="س؟")),
            ("bank_id letters", lambda: QuestionCreate(bank_id="x", question="س؟")),
            ("question int", lambda: QuestionCreate(bank_id=4, question=5)),
            ("options not list",
             lambda: QuestionCreate(bank_id=4, question="س؟", options="أب")),
            ("options with None",
             lambda: QuestionCreate(bank_id=4, question="س؟",
                                    options=["أ", None])),
            ("options with int",
             lambda: QuestionCreate(bank_id=4, question="س؟", options=["أ", 2])),
            ("correct_idx letters",
             lambda: QuestionCreate(bank_id=4, question="س؟", correct_idx="x")),
            ("bank name missing", lambda: BankRenameReq()),
            ("bank name int", lambda: BankRenameReq(name=5)),
            ("bank name None", lambda: BankRenameReq(name=None)),
            ("transfer target missing", lambda: TransferQuestionReq()),
            ("order ids not list",
             lambda: QuestionOrderUpdate(question_ids="7")),
            ("order ids letters",
             lambda: QuestionOrderUpdate(question_ids=[7, "x"])),
        ]
        for label, build in cases:
            with self.subTest(label):
                with self.assertRaises(ValidationError):
                    build()

    def test_model_coercions(self):
        cases = [
            ("bank_id numeric string",
             QuestionCreate(bank_id="4", question="س؟").bank_id, 4),
            ("correct_idx numeric string",
             QuestionCreate(bank_id=4, question="س؟",
                            correct_idx="1").correct_idx, 1),
            ("order ids numeric strings",
             QuestionOrderUpdate(question_ids=["7", "9"]).question_ids, [7, 9]),
            ("transfer target string",
             TransferQuestionReq(target_bank_id="8").target_bank_id, 8),
        ]
        for label, actual, expected in cases:
            with self.subTest(label):
                self.assertEqual(actual, expected)


# --------------------------------------------------------------------------
# 7. Route inventory
# --------------------------------------------------------------------------

# Exact public route table (OpenAPI view). Adding/removing a route or a
# method must update this table deliberately.
EXPECTED_ROUTES = {
    '/': ['GET'],
    '/admins': ['GET', 'POST'],
    '/admins/{admin_id}': ['DELETE'],
    '/api/admins': ['GET', 'POST'],
    '/api/admins/{admin_id}': ['DELETE'],
    '/api/banks': ['GET', 'POST'],
    '/api/banks/{bank_id}': ['DELETE', 'PUT'],
    '/api/banks/{bank_id}/questions': ['GET'],
    '/api/banks/{bank_id}/questions/order': ['PUT'],
    '/api/broadcast_message': ['POST'],
    '/api/collective_quiz_settings': ['GET', 'PUT'],
    '/api/collective_quizzes': ['GET', 'POST'],
    '/api/collective_quizzes/{quiz_id}': ['DELETE', 'GET', 'PUT'],
    '/api/collective_quizzes/{quiz_id}/participants': ['GET'],
    '/api/collective_quizzes/{quiz_id}/status': ['PATCH'],
    '/api/communities': ['GET', 'POST'],
    '/api/communities/{comm_id}': ['DELETE', 'PUT'],
    '/api/export_csv': ['POST'],
    '/api/export_pdf_pair': ['POST'],
    '/api/export_pdf_pair/jobs/{job_id}': ['GET'],
    '/api/health': ['GET'],
    '/api/health/cron-config': ['GET'],
    '/api/language': ['POST'],
    '/api/logs': ['DELETE', 'GET'],
    '/api/logs/{log_id}/undo': ['POST'],
    '/api/me': ['GET'],
    '/api/publish_batch': ['POST'],
    '/api/publish_jobs': ['GET'],
    '/api/publish_jobs/control': ['POST'],
    '/api/publish_jobs/retry_failed': ['POST'],
    '/api/publish_jobs/{job_id}/responses': ['GET'],
    '/api/questions': ['POST'],
    '/api/questions/{q_id}': ['DELETE', 'PUT'],
    '/api/questions/{q_id}/copy': ['POST'],
    '/api/questions/{q_id}/move': ['POST'],
    '/api/setup_webhook': ['POST'],
    '/api/system/diagnostics': ['GET'],
    '/api/system/diagnostics/run': ['POST'],
    '/api/system/diagnostics/tests/run': ['POST'],
    '/api/templates': ['GET', 'POST'],
    '/api/templates/{tpl_id}': ['DELETE', 'PUT'],
    '/api/test_community': ['POST'],
    '/api/upload_csv': ['POST'],
    '/api/upload_pdf': ['POST'],
    '/api/webhook': ['POST'],
    '/banks': ['GET', 'POST'],
    '/banks/{bank_id}': ['DELETE', 'PUT'],
    '/banks/{bank_id}/questions': ['GET'],
    '/banks/{bank_id}/questions/order': ['PUT'],
    '/broadcast_message': ['POST'],
    '/communities': ['GET', 'POST'],
    '/communities/{comm_id}': ['DELETE', 'PUT'],
    '/export_csv': ['POST'],
    '/export_pdf_pair': ['POST'],
    '/health': ['GET'],
    '/health/cron-config': ['GET'],
    '/language': ['POST'],
    '/logs': ['DELETE', 'GET'],
    '/logs/{log_id}/undo': ['POST'],
    '/me': ['GET'],
    '/publish_batch': ['POST'],
    '/publish_jobs': ['GET'],
    '/publish_jobs/control': ['POST'],
    '/publish_jobs/retry_failed': ['POST'],
    '/questions': ['POST'],
    '/questions/{q_id}': ['DELETE', 'PUT'],
    '/questions/{q_id}/copy': ['POST'],
    '/questions/{q_id}/move': ['POST'],
    '/setup_webhook': ['POST'],
    '/templates': ['GET', 'POST'],
    '/templates/{tpl_id}': ['DELETE', 'PUT'],
    '/test_community': ['POST'],
    '/upload_csv': ['POST'],
    '/upload_pdf': ['POST'],
    '/webhook': ['POST'],
    '/api/exam-categories': ['GET'],
    '/api/exams': ['GET', 'POST'],
    '/api/exams/{exam_id}': ['DELETE', 'PUT'],
    '/api/exams/{exam_id}/attempts': ['GET', 'POST'],
    '/api/exams/{exam_id}/sections': ['GET'],
    '/api/exams/{exam_id}/preview-count': ['POST'],
    '/api/exams/history': ['GET'],
    '/api/exams/history/delete': ['POST'],
    '/api/exam_attempts/{attempt_id}/review': ['GET'],
    '/api/exam_attempts/{attempt_id}/progress': ['POST'],
    '/api/exam_attempts/{attempt_id}': ['DELETE', 'GET'],
    '/api/saved-questions': ['GET', 'POST'],
    '/api/saved-questions/attempt': ['POST'],
    '/api/saved-questions/export-pdf': ['POST'],
    '/api/saved-questions/{question_id}': ['DELETE'],
    '/api/exams/{exam_id}/status': ['PATCH'],
    '/api/exam_attempts/{attempt_id}/answer': ['POST'],
    '/api/exam_attempts/{attempt_id}/answers': ['POST'],
    '/api/exam_attempts/{attempt_id}/submit': ['POST'],
    '/exam-categories': ['GET'],
    '/exams': ['GET', 'POST'],
    '/exams/{exam_id}': ['DELETE', 'PUT'],
    '/exams/{exam_id}/attempts': ['GET', 'POST'],
    '/exams/{exam_id}/sections': ['GET'],
    '/exams/{exam_id}/preview-count': ['POST'],
    '/exams/history': ['GET'],
    '/exams/history/delete': ['POST'],
    '/exam_attempts/{attempt_id}/review': ['GET'],
    '/exam_attempts/{attempt_id}/progress': ['POST'],
    '/exam_attempts/{attempt_id}': ['DELETE', 'GET'],
    '/saved-questions': ['GET', 'POST'],
    '/saved-questions/attempt': ['POST'],
    '/saved-questions/export-pdf': ['POST'],
    '/saved-questions/{question_id}': ['DELETE'],
    '/exams/{exam_id}/status': ['PATCH'],
    '/exam_attempts/{attempt_id}/answer': ['POST'],
    '/exam_attempts/{attempt_id}/answers': ['POST'],
    '/exam_attempts/{attempt_id}/submit': ['POST'],
    '/{full_path}': ['GET', 'POST'],
}

# /api routes that intentionally(?) have no bare alias. Everything else
# under /api must have an identical bare twin.
API_ONLY_ROUTES = {
    "/api/system/diagnostics",
    "/api/system/diagnostics/run",
    "/api/system/diagnostics/tests/run",
    "/api/export_pdf_pair/jobs/{job_id}",
    "/api/collective_quizzes",
    "/api/collective_quiz_settings",
    "/api/collective_quizzes/{quiz_id}",
    "/api/collective_quizzes/{quiz_id}/participants",
    "/api/collective_quizzes/{quiz_id}/status",
    "/api/publish_jobs/{job_id}/responses",
}


def flatten_routes(routes):
    flat = []
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:  # included router (health)
            flat.extend(flatten_routes(original.routes))
        else:
            flat.append(route)
    return flat


class RouteInventoryTests(Base):
    @classmethod
    def setUpClass(cls):
        cls.spec_paths = app.openapi()["paths"]
        cls.routes = flatten_routes(app.routes)

    def test_exact_route_table(self):
        actual = {path: sorted(m.upper() for m in ops)
                  for path, ops in self.spec_paths.items()}
        self.assertEqual(actual, EXPECTED_ROUTES)

    def test_every_api_route_has_bare_alias_or_is_known_exception(self):
        for path, methods in EXPECTED_ROUTES.items():
            if not path.startswith("/api/"):
                continue
            with self.subTest(path):
                bare = path[len("/api"):]
                if path in API_ONLY_ROUTES:
                    self.assertNotIn(bare, EXPECTED_ROUTES)
                else:
                    self.assertEqual(EXPECTED_ROUTES.get(bare), methods)

    def test_alias_pairs_share_endpoint_and_methods(self):
        by_path = {}
        for route in self.routes:
            path = getattr(route, "path", None)
            if path:
                by_path.setdefault(path, []).append(route)
        for path in EXPECTED_ROUTES:
            if not path.startswith("/api/") or path in API_ONLY_ROUTES:
                continue
            bare = path[len("/api"):]
            if bare not in by_path:
                continue
            with self.subTest(path):
                api_route = by_path[path][0]
                bare_route = by_path[bare][0]
                self.assertIs(api_route.endpoint, bare_route.endpoint)

    def test_no_duplicate_registrations(self):
        # No route may be registered twice with the same path+methods
        # (move/copy/delete-question once duplicated the /api decorator
        # instead of registering the bare alias).
        seen = {}
        for route in self.routes:
            path = getattr(route, "path", None)
            methods = tuple(sorted(getattr(route, "methods", None) or ()))
            if not path or not methods:
                continue
            seen.setdefault((path, methods), 0)
            seen[(path, methods)] += 1
        duplicates = {k: v for k, v in seen.items() if v > 1}
        self.assertEqual(duplicates, {})

    def test_auth_banks_questions_routes_present(self):
        expected = {
            "/api/me": ["GET"], "/me": ["GET"],
            "/api/banks": ["GET", "POST"], "/banks": ["GET", "POST"],
            "/api/banks/{bank_id}": ["DELETE", "PUT"],
            "/banks/{bank_id}": ["DELETE", "PUT"],
            "/api/banks/{bank_id}/questions": ["GET"],
            "/banks/{bank_id}/questions": ["GET"],
            "/api/banks/{bank_id}/questions/order": ["PUT"],
            "/banks/{bank_id}/questions/order": ["PUT"],
            "/api/questions": ["POST"], "/questions": ["POST"],
            "/api/questions/{q_id}": ["DELETE", "PUT"],
            "/questions/{q_id}": ["DELETE", "PUT"],
            "/api/questions/{q_id}/move": ["POST"],
            "/api/questions/{q_id}/copy": ["POST"],
        }
        for path, methods in expected.items():
            with self.subTest(path):
                self.assertEqual(EXPECTED_ROUTES[path], methods)
                self.assertEqual(
                    sorted(m.upper() for m in self.spec_paths[path]), methods)

    def test_no_backend_search_or_filter_params(self):
        # Search/filter is frontend-only: list endpoints take no query
        # parameters at all (auth travels in the header).
        for route in self.routes:
            path = getattr(route, "path", "")
            if path in ("/api/banks", "/banks", "/api/banks/{bank_id}/questions",
                        "/banks/{bank_id}/questions", "/api/me", "/me"):
                with self.subTest(path):
                    required = [p.name for p in route.dependant.query_params
                                if p.required]
                    self.assertEqual(required, [])
                    names = [p.name for p in route.dependant.query_params]
                    self.assertEqual(names, [])

    def test_catch_all_is_last_and_get_post_only(self):
        last = self.routes[-1]
        self.assertEqual(last.path, "/{full_path:path}")
        self.assertEqual(sorted(last.methods), ["GET", "POST"])

    def test_webhook_and_setup_are_post_only(self):
        for path in ("/api/webhook", "/webhook",
                     "/api/setup_webhook", "/setup_webhook"):
            with self.subTest(path):
                self.assertEqual(EXPECTED_ROUTES[path], ["POST"])


# --------------------------------------------------------------------------
# 8. HTTP layer: error shapes, aliases, DB-down (TestClient, no lifespan)
# --------------------------------------------------------------------------

class HttpShapeTests(Base):
    @classmethod
    def setUpClass(cls):
        # Not used as a context manager -> lifespan/startup never runs.
        cls.client = TestClient(app, raise_server_exceptions=False)

    def test_health_both_aliases(self):
        for path in ("/health", "/api/health"):
            with self.subTest(path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(body["service"], "quizbot")

    def test_unknown_path_404_shape(self):
        for method, path in [("GET", "/nope"), ("GET", "/api/nope"),
                             ("POST", "/api/does/not/exist"),
                             ("GET", "/banks/4/unknown")]:
            with self.subTest(f"{method} {path}"):
                resp = self.client.request(method, path)
                self.assertEqual(resp.status_code, 404)
                self.assertIn("detail", resp.json())
                self.assertIsInstance(resp.json()["detail"], str)

    def test_wrong_method_405_shape(self):
        # Catch-all only covers GET/POST, so other verbs on unknown or
        # known paths surface as 405 with the standard detail shape.
        for method, path in [("PUT", "/api/banks"), ("PATCH", "/api/banks"),
                             ("DELETE", "/api/me"), ("PUT", "/nope"),
                             ("PATCH", "/questions/7"),
                             ("DELETE", "/questions/7/move"),
                             ("DELETE", "/questions/7/copy")]:
            with self.subTest(f"{method} {path}"):
                resp = self.client.request(method, path)
                self.assertIn(resp.status_code, (404, 405))
                self.assertIn("detail", resp.json())

    def test_validation_422_shape(self):
        cases = [
            ("create bank missing name", "POST", "/api/banks", {}),
            ("create bank name int", "POST", "/api/banks", {"name": 5}),
            ("rename missing name", "PUT", "/api/banks/4", {}),
            ("add question missing fields", "POST", "/api/questions", {}),
            ("add question bank_id letters", "POST", "/api/questions",
             {"bank_id": "x", "question": "س؟"}),
            ("order ids letters", "PUT", "/api/banks/4/questions/order",
             {"question_ids": ["x"]}),
            ("move missing target", "POST", "/api/questions/7/move", {}),
            ("bank_id path not int", "GET", "/api/banks/abc/questions", None),
            ("q_id path not int", "PUT", "/api/questions/abc",
             {"question": "س؟"}),
        ]
        for label, method, path, payload in cases:
            with self.subTest(label):
                resp = self.client.request(method, path, json=payload)
                self.assertEqual(resp.status_code, 422)
                detail = resp.json()["detail"]
                self.assertIsInstance(detail, list)
                self.assertTrue(detail)
                self.assertIn("loc", detail[0])
                self.assertIn("msg", detail[0])

    def test_auth_failure_403_shape_both_aliases(self):
        with patch("api.index.verify_actor",
                   side_effect=HTTPException(403, "عذراً، أنت لست مشرفاً في البوت.")), \
                patch("api.index.verify_user",
                      side_effect=HTTPException(403, "عذراً، أنت لست مشرفاً في البوت.")):
            for path in ("/api/me", "/me", "/api/banks", "/banks"):
                with self.subTest(path):
                    resp = self.client.get(
                        path, headers={"x-telegram-init-data": "bad"})
                    self.assertEqual(resp.status_code, 403)
                    self.assertEqual(resp.json(),
                                     {"detail": "عذراً، أنت لست مشرفاً في البوت."})

    def test_me_success_shape_both_aliases(self):
        with patch("api.index.verify_user", return_value=OWNER):
            for path in ("/api/me", "/me"):
                with self.subTest(path):
                    resp = self.client.get(path)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.json()["role"], "owner")
                    self.assertEqual(resp.json()["user_id"], OWNER_ID)

    def test_banks_list_both_aliases_same_payload(self):
        rows = [(2, "بنكي", ADMIN_ID, "مشرف", 3, 2, 1, 0)]
        payloads = []
        for path in ("/api/banks", "/banks"):
            with self.subTest(path):
                state = FakeState(fetchall=[rows])
                with self.patched(verify_actor={"return_value": ADMIN},
                                  PooledConn={"new": pooled(state)}):
                    resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                payloads.append(resp.json())
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(payloads[0][0]["can_edit"], True)

    def test_db_down_is_503_shape_not_403_or_500(self):
        for label, exc in [
            ("operational", psycopg2.OperationalError("connection refused")),
            ("interface", psycopg2.InterfaceError("connection closed")),
        ]:
            with self.subTest(label):
                with patch("api.index.verify_actor", side_effect=exc):
                    resp = self.client.get("/api/banks")
                self.assertEqual(resp.status_code, 503)
                self.assertIn("قاعدة البيانات", resp.json()["detail"])

    def test_server_timing_header_present(self):
        resp = self.client.get("/health")
        self.assertIn("server-timing", resp.headers)
        self.assertIn("app;dur=", resp.headers["server-timing"])

    def test_questions_list_http_shape(self):
        rows = [question_row(1, "س؟", options_json='["أ", "ب"]', correct_idx=1)]
        state = FakeState(fetchall=[rows])
        with self.patched(verify_actor={"return_value": ADMIN},
                          get_bank_record={"return_value": OWN_BANK},
                          PooledConn={"new": pooled(state)}):
            resp = self.client.get("/api/banks/4/questions")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body), 1)
        self.assertEqual(body[0]["options"], ["أ", "ب"])
        self.assertEqual(body[0]["correct_idx"], 1)


if __name__ == "__main__":
    unittest.main()
