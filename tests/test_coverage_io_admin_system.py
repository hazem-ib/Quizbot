"""Coverage area C: CSV/PDF import-export, templates, communities, admins,
logs/undo, settings, diagnostics/health, DB layer, startup, gzip/ETag.

New tests only. Deterministic, no network: DB / Telegram / bot are faked,
PDFs are generated in-memory with PyMuPDF, limits are patched down instead
of building multi-megabyte fixtures.

Known bugs are encoded as @unittest.expectedFailure with a BUG comment so
the suite stays green today and flags the day the behaviour is fixed.
"""
import asyncio
import csv
import gzip
import hashlib
import io
import json
import math
import os
import pathlib
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg2
import pymupdf
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS
from starlette.datastructures import UploadFile

import api.index as index
from api import health as health_module
from api import pdf_bank_exporter as exporter
from api import pdf_mcq_importer as importer

OWNER_ID = 100
OWNER = {"user_id": OWNER_ID, "name": "Owner", "tag": "المالك", "role": "owner"}
PERMS = (
    "can_create_bank", "can_edit_others_banks", "can_delete", "can_publish",
    "can_manage_admins", "can_view_diagnostics", "can_manage_destinations",
    "can_manage_collective_quizzes",
)


def admin(user_id=200, **perms):
    actor = {"user_id": user_id, "name": "Admin", "tag": "مشرف", "role": "admin"}
    actor.update({p: False for p in PERMS})
    actor.update(perms)
    return actor


class FakeCursor:
    """Queue-driven cursor: fetchone pops, fetchall returns preset rows."""

    def __init__(self, fetchone_results=(), fetchall_rows=(), rowcount=1,
                 execute_error=None):
        self.fetchone_results = list(fetchone_results)
        self.fetchall_rows = list(fetchall_rows)
        self.rowcount = rowcount
        self.execute_error = execute_error  # callable(query, params) -> exc|None
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.statements.append((query, params))
        if self.execute_error is not None:
            exc = self.execute_error(query, params)
            if exc is not None:
                raise exc

    def fetchone(self):
        return self.fetchone_results.pop(0) if self.fetchone_results else None

    def fetchall(self):
        return list(self.fetchall_rows)

    @property
    def queries(self):
        return [q for q, _ in self.statements]


class FakeConn:
    def __init__(self, cursor=None):
        self._cursor = cursor if cursor is not None else FakeCursor()
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def pooled(conn):
    """Patch target for api.index.PooledConn serving one fake connection."""
    return patch("api.index.PooledConn", lambda readonly=False: conn)


class FakeBot:
    def __init__(self, fail=False):
        self.sent_messages = []
        self.sent_documents = []
        self.fail = fail

    async def send_message(self, **kwargs):
        if self.fail:
            raise RuntimeError("chat not found")
        self.sent_messages.append(kwargs)

    async def send_document(self, **kwargs):
        if self.fail:
            raise RuntimeError("bot blocked")
        self.sent_documents.append(kwargs)


class FakeBotApp:
    def __init__(self, fail=False):
        self.bot = FakeBot(fail=fail)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


# --------------------------------------------------------------------------
# CSV cell safety + correct-answer parsing
# --------------------------------------------------------------------------
class CsvSafeCellTests(unittest.TestCase):
    def test_formula_injection_prefixes_are_escaped(self):
        cases = [
            ("=2+2", "'=2+2"), ("+2+2", "'+2+2"), ("-2+2", "'-2+2"),
            ("@SUM(A1:A9)", "'@SUM(A1:A9)"), ("=", "'="), ("@", "'@"),
            ("-", "'-"), ("+", "'+"),
            # Leading whitespace/tab/CR before a formula char (OWASP list).
            ("\t=2+2", "'\t=2+2"), ("\r=2+2", "'\r=2+2"),
            (" =2+2", "' =2+2"), ("  +cmd", "'  +cmd"),
            (" \t@cmd", "' \t@cmd"), ("\tplain", "'\tplain"),
            ("\rplain", "'\rplain"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(index._csv_safe_cell(raw), expected)

    def test_safe_cells_pass_through_unchanged(self):
        cases = [
            ("", ""), (None, ""), (0, "0"), (123, "123"), (1.5, "1.5"),
            ("hello", "hello"), ("a=b", "a=b"), ("x@y", "x@y"),
            ("' =already quoted", "' =already quoted"),
            ("سؤال عربي؟", "سؤال عربي؟"), ("emoji 🧠", "emoji 🧠"),
            ("a,b", "a,b"), ('say "hi"', 'say "hi"'), ("line1\nline2", "line1\nline2"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(index._csv_safe_cell(raw), expected)

    def test_newline_prefixed_formula_is_escaped(self):
        # "\n=2+2" must be escaped; spreadsheets that trim the leading
        # newline could otherwise evaluate it as a formula.
        self.assertEqual(index._csv_safe_cell("\n=2+2"), "'\n=2+2")


class ParseCorrectIndexTests(unittest.TestCase):
    OPTS = ["Alpha", "Beta", "Gamma", "Delta"]

    def test_answer_text_matching_is_case_and_space_insensitive(self):
        cases = [("Alpha", 0), (" alpha ", 0), ("ALPHA", 0), ("Beta", 1),
                 ("gamma", 2), ("Delta", 3), ("  Delta  ", 3)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(index.parse_correct_index(raw, self.OPTS), expected)

    def test_numeric_and_letter_answers(self):
        cases = [("1", 0), ("2", 1), ("4", 3), ("2.0", 1), ("01", 0),
                 ("A", 0), ("b", 1), ("b.", 1), ("C)", 2), ("D ", 3),
                 ("أ", 0), ("ا", 0), ("ب", 1), ("ج", 2), ("د", 3)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(index.parse_correct_index(raw, self.OPTS), expected)

    def test_unresolvable_answers_return_none(self):
        cases = [None, "", "  ", "nan", "NaN", "0", "5", "2.5", "+2", "-1",
                 "E", "Z", "-", "Epsilon", "هـ"]  # هـ = 5th, only 4 options
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertIsNone(index.parse_correct_index(raw, self.OPTS))

    def test_text_match_wins_over_numeric_and_letter(self):
        # Option literally named "2" / "A" must match by text first.
        self.assertEqual(index.parse_correct_index("2", ["1", "2"]), 1)
        self.assertEqual(index.parse_correct_index("A", ["B", "A"]), 1)
        # Arabic 5th letter resolves when a 5th option exists.
        self.assertEqual(
            index.parse_correct_index("هـ", ["a", "b", "c", "d", "e"]), 4)
        self.assertEqual(
            index.parse_correct_index("E", ["a", "b", "c", "d", "e"]), 4)


# --------------------------------------------------------------------------
# CSV import
# --------------------------------------------------------------------------
def run_csv(data, structure="auto", request_id="", bank_name="Bank", bank_id=None):
    """Call upload_csv with DB insert faked; return (result, rows, kwargs)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    upload = UploadFile(filename="q.csv", file=io.BytesIO(data))
    captured = {}

    def fake_insert(actor, rows, **kwargs):
        captured["rows"] = rows
        captured["kwargs"] = kwargs
        return {"bank_id": 8, "bank_name": bank_name, "added": len(rows),
                **(kwargs.get("import_result") or {})}

    with patch("api.index.verify_actor", return_value={"user_id": 42}), \
            patch("api.index._insert_questions_into_bank", side_effect=fake_insert):
        result = index.upload_csv(
            bank_name=bank_name, bank_id=bank_id, structure=structure,
            request_id=request_id, file=upload, x_telegram_init_data="valid")
    return result, captured["rows"], captured["kwargs"]


def csv_error(data, **kwargs):
    try:
        run_csv(data, **kwargs)
    except HTTPException as exc:
        return exc
    raise AssertionError("upload_csv did not raise")


HDR = "question,option1,option2,answer\n"


class CsvImportValidTests(unittest.TestCase):
    def test_named_header_variants(self):
        cases = [
            ("english", HDR + "Q1,A,B,A\n", "Q1", ["A", "B"], 0),
            ("arabic",
             "السؤال,الخيار 1,الخيار 2,الإجابة الصحيحة نصًا\nسؤال؟,أ,ب,ب\n",
             "سؤال؟", ["أ", "ب"], 1),
            ("header case/space", " QUESTION , Option1 , OPTION2 , Answer \nQ,A,B,B\n",
             "Q", ["A", "B"], 1),
            ("semicolon", "question;option1;option2;answer\nQ;A;B;A\n",
             "Q", ["A", "B"], 0),
            ("tab", "question\toption1\toption2\tanswer\nQ\tA\tB\tB\n",
             "Q", ["A", "B"], 1),
            ("crlf", HDR.replace("\n", "\r\n") + "Q,A,B,A\r\n", "Q", ["A", "B"], 0),
            ("bom", "\ufeff" + HDR + "Q,A,B,A\n", "Q", ["A", "B"], 0),
            ("arabic+emoji", HDR + "ما العاصمة؟ 🧠,القاهرة,الرياض,القاهرة\n",
             "ما العاصمة؟ 🧠", ["القاهرة", "الرياض"], 0),
            ("formula text kept verbatim on import", HDR + "=2+2,A,B,A\n",
             "=2+2", ["A", "B"], 0),
            ("numeric answer", HDR + "Q,A,B,2\n", "Q", ["A", "B"], 1),
            ("letter answer", HDR + "Q,A,B,B\n", "Q", ["A", "B"], 1),
        ]
        for name, data, question, options, correct in cases:
            with self.subTest(name=name):
                result, rows, _ = run_csv(data)
                self.assertEqual(result["added"], 1)
                self.assertEqual(rows[0]["question"], question)
                self.assertEqual(rows[0]["options"], options)
                self.assertEqual(rows[0]["correct_idx"], correct)
                self.assertEqual(rows[0]["q_type"], "mcq")

    def test_quoted_commas_newlines_and_quotes(self):
        data = (HDR + '"Q, with\nnewline","A, x","B ""quoted""","A, x"\n')
        _, rows, _ = run_csv(data)
        self.assertEqual(rows[0]["question"], "Q, with\nnewline")
        self.assertEqual(rows[0]["options"], ["A, x", 'B "quoted"'])
        self.assertEqual(rows[0]["correct_idx"], 0)

    def test_encodings(self):
        arabic = HDR + "سؤال,أ,ب,أ\n"
        cases = [
            ("utf-8", arabic.encode("utf-8"), "سؤال"),
            ("utf-8-sig", arabic.encode("utf-8-sig"), "سؤال"),
            ("cp1256", arabic.encode("cp1256"), "سؤال"),
            ("windows-1256", arabic.encode("windows-1256"), "سؤال"),
            ("latin1", (HDR + "Café?,oui,non,oui\n").encode("latin1"), "Café?"),
        ]
        for name, data, question in cases:
            with self.subTest(encoding=name):
                _, rows, _ = run_csv(data)
                self.assertEqual(rows[0]["question"], question)

    def test_type_inference_and_explicit_types(self):
        data = ("question,option1,option2,answer,type,category\n"
                "Section 1,,,,title,Cat1\n"
                "Essay?,,,My answer,written,Cat2\n"
                "Inferred title,,,,,\n"
                "Inferred written,,,Ans,,\n"
                "Q,A,B,A,MCQ,Cat3\n")
        result, rows, _ = run_csv(data)
        self.assertEqual(
            (result["mcq_added"], result["written_added"], result["titles_added"]),
            (1, 2, 2))
        self.assertEqual([r["q_type"] for r in rows],
                         ["title", "written", "title", "written", "mcq"])
        self.assertEqual(rows[1]["written_answer"], "My answer")
        self.assertEqual(rows[4]["category"], "Cat3")

    def test_empty_rows_and_placeholder_options_are_skipped(self):
        data = ("question,option1,option2,option3,answer\n"
                "\nQ,-,B,C,C\n,,\nQ2,X,Y,-,X\n")
        _, rows, _ = run_csv(data)
        self.assertEqual(len(rows), 2)
        # "-" placeholder dropped; correct index remapped onto kept options.
        self.assertEqual(rows[0]["options"], ["B", "C"])
        self.assertEqual(rows[0]["correct_idx"], 1)
        self.assertEqual(rows[1]["options"], ["X", "Y"])

    def test_ten_options_accepted(self):
        header = "question," + ",".join(f"option{i}" for i in range(1, 11)) + ",answer\n"
        row = "Q," + ",".join(f"O{i}" for i in range(1, 11)) + ",O10\n"
        _, rows, _ = run_csv(header + row)
        self.assertEqual(len(rows[0]["options"]), 10)
        self.assertEqual(rows[0]["correct_idx"], 9)

    @unittest.expectedFailure
    def test_bug_reordered_option_columns_keep_column_order(self):
        # BUG (minor): option1/option2 columns swapped in the file import in
        # column order (["B", "A"]) instead of numbered order, so the
        # displayed option order differs from the source spreadsheet.
        _, rows, _ = run_csv("answer,option2,question,option1\nA,B,Q,A\n")
        self.assertEqual(rows[0]["options"], ["A", "B"])
        self.assertEqual(rows[0]["correct_idx"], 0)

    def test_unnamed_structures(self):
        cases = [
            ("auto no header", "Q1,A,B,A\nQ2,C,D,D\n", "auto", 2),
            ("auto with junk header", "Question,Opt A,Opt B,Correct\nQ1,A,B,A\n", "auto", 1),
            ("q_opts_expl_ans", "Q,A,B,because A,A\n", "q_opts_expl_ans", 1),
            ("num_q_opts_ans_expl", "1,Q,A,B,A,because\n", "num_q_opts_ans_expl", 1),
            ("structure case-insensitive", "Q,A,B,because,A\n", "Q_OPTS_EXPL_ANS", 1),
            ("unknown structure falls back to auto", "Q,A,B,A\n", "banana", 1),
        ]
        for name, data, structure, count in cases:
            with self.subTest(name=name):
                result, rows, _ = run_csv(data, structure=structure)
                self.assertEqual(result["added"], count)
        _, rows, _ = run_csv("Q,A,B,because A,A\n", structure="q_opts_expl_ans")
        self.assertEqual(rows[0][3], "because A")  # explanation slot of tuple rows

    def test_request_id_forwarded_for_idempotency(self):
        _, _, kwargs = run_csv(HDR + "Q,A,B,A\n", request_id="req_1234567890-AB")
        self.assertEqual(kwargs["import_request_id"], "req_1234567890-AB")
        self.assertEqual(kwargs["import_result"],
                         {"mcq_added": 1, "written_added": 0, "titles_added": 0})


class CsvImportInvalidTests(unittest.TestCase):
    def test_malformed_files_rejected_400(self):
        cases = [
            ("empty", b""),
            ("only header", HDR),
            ("header + blank rows", HDR + ",,,\n,,\n"),
            ("unclosed quote", HDR + '"Q,A,B,A\n'),
            ("ragged long row", HDR + "Q,A,B,A,extra,more\n"),
            ("one option mcq", "question,option1,option2,answer,type\nQ,A,,A,mcq\n"),
            ("answer not an option", HDR + "Q,A,B,C\n"),
            ("answer letter beyond options", HDR + "Q,A,B,D\n"),
            ("eleven options",
             "question," + ",".join(f"option{i}" for i in range(1, 12)) + ",answer\n"
             "Q," + ",".join(f"O{i}" for i in range(1, 12)) + ",O1\n"),
        ]
        for name, data in cases:
            with self.subTest(name=name):
                self.assertEqual(csv_error(data).status_code, 400)

    def test_request_id_validation(self):
        for bad in ["short", "a" * 15, "a" * 129, "a" * 16 + "!", "has space in it ok?"]:
            with self.subTest(request_id=bad):
                self.assertEqual(
                    csv_error(HDR + "Q,A,B,A\n", request_id=bad).status_code, 400)
        for good in ["", "a" * 16, "A-_" * 10, "z" * 128]:
            with self.subTest(request_id=good):
                run_csv(HDR + "Q,A,B,A\n", request_id=good)  # must not raise

    def test_byte_and_row_limits(self):
        self.assertEqual(index._CSV_MAX_BYTES, 10 * 1024 * 1024)
        self.assertEqual(index._CSV_MAX_ROWS, 5000)
        with patch.object(index, "_CSV_MAX_BYTES", 40):
            self.assertEqual(csv_error(HDR + "Q,A,B,A\n" + "x" * 50).status_code, 413)
        with patch.object(index, "_CSV_MAX_ROWS", 3):
            run_csv(HDR + "Q1,A,B,A\nQ2,A,B,A\nQ3,A,B,A\n")  # exactly at limit
            self.assertEqual(
                csv_error(HDR + "".join(f"Q{i},A,B,A\n" for i in range(4))).status_code,
                413)

    @unittest.expectedFailure
    def test_bug_row_limit_off_by_one_without_header(self):
        # BUG: limit check is shape > MAX+1 (allowing for a header row), so a
        # headerless file with MAX+1 data rows is imported over the limit.
        with patch.object(index, "_CSV_MAX_ROWS", 3):
            exc = csv_error("".join(f"Q{i},A,B,A\n" for i in range(4)))
            self.assertEqual(exc.status_code, 413)

    @unittest.expectedFailure
    def test_bug_pipe_delimited_file_is_garbled_not_rejected(self):
        # BUG: sep=None sniffing picks a letter inside "question" as the
        # separator for pipe-delimited input and imports nonsense rows
        # (question="questi", options=["n|", ...]) instead of parsing/rejecting.
        _, rows, _ = run_csv("question|option1|option2|answer\nQ|A|B|A\n")
        self.assertEqual(rows[0]["question"], "Q")

    @unittest.expectedFailure
    def test_bug_single_column_file_is_garbled_not_rejected(self):
        # BUG: same sniffing splits "question" on "u"; the explicit
        # "single column" 400 never fires and garbage is imported/rejected
        # with the wrong message.
        exc = csv_error("question\nhello\n")
        self.assertIn("عمود واحد", exc.detail)

    @unittest.expectedFailure
    def test_bug_utf16_and_nul_bytes_imported_as_garbage(self):
        # BUG: utf-16 is not in the encoding list; the latin1 fallback
        # "succeeds" and NUL-laden text is handed to the DB layer (Postgres
        # text cannot contain NUL). Same for embedded NUL bytes in utf-8.
        _, rows, _ = run_csv((HDR + "Q,A,B,A\n").encode("utf-16"))
        self.assertNotIn("\x00", rows[0][0])

    @unittest.expectedFailure
    def test_bug_unknown_type_silently_treated_as_mcq(self):
        # BUG: type="banana" (typo for title/written) silently becomes mcq.
        exc = csv_error("question,option1,option2,answer,type\nQ,A,B,A,banana\n")
        self.assertEqual(exc.status_code, 400)

    @unittest.expectedFailure
    def test_bug_written_row_without_answer_accepted(self):
        # BUG: explicit written row with empty answer imports an
        # unanswerable question instead of a row error.
        exc = csv_error("question,option1,option2,answer,type\nEssay,,,,written\n")
        self.assertEqual(exc.status_code, 400)


# --------------------------------------------------------------------------
# CSV export
# --------------------------------------------------------------------------
def export_row(qid, question, opts=(), correct=0, expl="", q_type="mcq",
               category="", written=""):
    legacy = list(opts[:4]) + [None] * max(0, 4 - len(opts))
    return (qid, question, *legacy, json.dumps(list(opts)) if opts else None,
            correct, expl, q_type, category, written)


class CsvExportTests(unittest.IsolatedAsyncioTestCase):
    async def _export(self, rows, bank="default", actor=None, qids=None, bot_fail=False):
        if bank == "default":
            bank = {"id": 1, "name": "My Bank!", "owner_id": 42}
        actor = actor if actor is not None else {"user_id": 42, "role": "owner"}
        cursor = FakeCursor(fetchall_rows=rows)
        bot_app = FakeBotApp(fail=bot_fail)
        with patch("api.index.verify_actor", return_value=actor), \
                patch("api.index.get_bank_record", return_value=bank), \
                pooled(FakeConn(cursor)), \
                patch("api.index.build_bot_app", return_value=bot_app), \
                patch("api.index.write_audit_log") as audit:
            result = await index.export_questions_csv(
                index.ExportCsvReq(bank_id=1, question_ids=qids), "valid")
        return result, bot_app, audit

    async def test_export_escaping_bom_and_shape(self):
        rows = [
            export_row(1, "=SUM(A1)", ["A, x", 'B "q"', "C\nline", "@opt",
                                         "+plus", "-minus"],
                       correct=0, expl="=expl", category="=cat"),
            export_row(2, "Essay? 🧠", q_type="written", written="=written ans",
                       expl="note", category="Cat"),
            export_row(3, "Q2", ["A", "B"], correct=5),  # correct_idx out of range
        ]
        result, bot_app, audit = await self._export(rows)
        self.assertEqual(result, {"status": "ok", "exported_count": 3,
                                  "filename": "My_Bank.csv"})
        sent = bot_app.bot.sent_documents[0]
        self.assertEqual(sent["chat_id"], 42)
        raw = sent["document"].getvalue()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # utf-8-sig BOM for Excel
        parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        # Header widens to the widest option list (6), at least 5 columns.
        self.assertEqual(parsed[0][:2], ["السؤال", "الخيار 1"])
        self.assertEqual(len(parsed[0]), 1 + 6 + 4)
        self.assertEqual(parsed[1][0], "'=SUM(A1)")
        self.assertEqual(parsed[1][1:7],
                         ["A, x", 'B "q"', "C\nline", "'@opt", "'+plus", "'-minus"])
        self.assertEqual(parsed[1][7], "A, x")       # correct answer as text
        self.assertEqual(parsed[1][8], "'=expl")
        self.assertEqual(parsed[1][10], "'=cat")
        self.assertEqual(parsed[2][7], "'=written ans")
        self.assertEqual(parsed[3][7], "")           # OOB correct_idx -> blank
        audit.assert_called_once()

    async def test_export_question_id_order_duplicates_and_missing(self):
        rows = [export_row(1, "First", ["A", "B"]),
                export_row(3, "Third", ["A", "B"], q_type="written", written="w")]
        result, bot_app, _ = await self._export(rows, qids=[3, 1, 3, 999])
        self.assertEqual(result["exported_count"], 3)
        text = bot_app.bot.sent_documents[0]["document"].getvalue().decode("utf-8-sig")
        parsed = list(csv.reader(io.StringIO(text)))
        self.assertEqual([r[0] for r in parsed[1:]], ["Third", "First", "Third"])

    async def test_export_permission_matrix(self):
        rows = [export_row(1, "Q", ["A", "B"])]
        cases = [
            ("owner", {"user_id": 42, "role": "owner"},
             {"id": 1, "name": "B", "owner_id": 42}, None),
            ("bank owner admin", admin(42), {"id": 1, "name": "B", "owner_id": 42}, None),
            ("other admin no edit", admin(99), {"id": 1, "name": "B", "owner_id": 42}, 403),
            ("other admin can edit", admin(99, can_edit_others_banks=True),
             {"id": 1, "name": "B", "owner_id": 42}, None),
            ("legacy unowned bank admin", admin(99, can_edit_others_banks=True),
             {"id": 1, "name": "B", "owner_id": None}, 403),
            ("missing bank", OWNER, None, 404),
        ]
        for name, actor, bank, status in cases:
            with self.subTest(name=name):
                if status is None:
                    result, _, _ = await self._export(rows, bank=bank, actor=actor)
                    self.assertEqual(result["status"], "ok")
                else:
                    with self.assertRaises(HTTPException) as raised:
                        await self._export(rows, bank=bank, actor=actor)
                    self.assertEqual(raised.exception.status_code, status)

    async def test_export_empty_and_bot_failure(self):
        with self.assertRaises(HTTPException) as raised:
            await self._export([])
        self.assertEqual(raised.exception.status_code, 400)
        with self.assertRaises(HTTPException) as raised:
            await self._export([export_row(1, "Q", ["A", "B"])], bot_fail=True)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("بدء محادثة", raised.exception.detail)

    async def test_export_filename_slug(self):
        cases = [("My Bank!", "My_Bank.csv"), ("بنك الأسئلة 2024!", "بنك_الأسئلة_2024.csv"),
                 ("!!!", "bank_questions.csv"), ("  spaced  name ", "spaced_name.csv")]
        for bank_name, filename in cases:
            with self.subTest(bank_name=bank_name):
                result, _, _ = await self._export(
                    [export_row(1, "Q", ["A", "B"])],
                    bank={"id": 1, "name": bank_name, "owner_id": 42})
                self.assertEqual(result["filename"], filename)

    @unittest.expectedFailure
    async def test_bug_export_title_loses_category_and_explanation(self):
        # BUG: title rows are exported with blank category/explanation even
        # when stored, so an export->import round trip loses them.
        rows = [export_row(1, "Section", q_type="title", expl="intro",
                           category="Lectures")]
        _, bot_app, _ = await self._export(rows)
        text = bot_app.bot.sent_documents[0]["document"].getvalue().decode("utf-8-sig")
        parsed = list(csv.reader(io.StringIO(text)))
        self.assertEqual(parsed[1][-1], "Lectures")


# --------------------------------------------------------------------------
# PDF importer (api/pdf_mcq_importer.py)
# --------------------------------------------------------------------------
class PdfImporterHelperTests(unittest.TestCase):
    def test_int_to_rgb_and_red_signal(self):
        cases = [(0xFF0000, (255, 0, 0), 1.0), (0x000000, (0, 0, 0), 0.0),
                 (0xFFFFFF, (255, 255, 255), 0.0), (0x808080, (128, 128, 128), 0.0),
                 (0x00FF00, (0, 255, 0), 0.0), (0x0000FF, (0, 0, 255), 0.0),
                 (0xFF8080, (255, 128, 128), 0.0)]  # pink: g/b too high
        for color, rgb, score in cases:
            with self.subTest(color=hex(color)):
                self.assertEqual(importer._int_to_rgb(color), rgb)
                self.assertEqual(importer._red_signal_score(color), score)
        # Dark / medium reds score strictly between 0 and 1, monotonic-ish.
        self.assertGreater(importer._red_signal_score(0xC00000), 0.4)
        self.assertLess(importer._red_signal_score(0xC00000), 1.0)
        self.assertGreater(importer._red_signal_score(0xFF6E6E),
                           importer._red_signal_score(0xC00000))

    def test_overlap_ratio(self):
        cases = [((0, 0, 10, 10), (0, 0, 10, 10), 1.0),
                 ((0, 0, 10, 10), (5, 0, 15, 10), 0.5),
                 ((0, 0, 10, 10), (2, 2, 8, 8), 0.36),
                 ((0, 0, 10, 10), (20, 20, 30, 30), 0.0),
                 ((0, 0, 10, 10), (10, 0, 20, 10), 0.0),   # touching edge
                 ((0, 0, 0, 0), (0, 0, 10, 10), 0.0)]      # degenerate
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(importer._overlap_ratio(a, b), expected)

    def test_letter_to_idx(self):
        cases = [("A", 0), ("b", 1), ("C", 2), ("d", 3), ("أ", 0), ("ب", 1),
                 ("ج", 2), ("د", 3), ("E", None), ("", None), (" ", None)]
        for label, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(importer._letter_to_idx(label), expected)

    def test_relative_contrast_check(self):
        cases = [([], None), ([0.9], None), ([0.0, 0.0], None),
                 ([0.9, 0.1, 0.0], 0), ([0.1, 0.9, 0.0], 1),
                 ([0.9, 0.9, 0.0], None),   # tie
                 ([0.5, 0.4, 0.0], None)]   # margin too small
        for signals, expected_idx in cases:
            with self.subTest(signals=signals):
                idx, _sig, _notes = importer._apply_relative_contrast_check(signals)
                self.assertEqual(idx, expected_idx)

    def test_sanitize_cell_text(self):
        cases = [("=x", "'=x"), ("+x", "'+x"), ("-x", "'-x"), ("@x", "'@x"),
                 ("\tx", "x"), ("\rx", "x"), ("a\x00b\x07c", "abc"),
                 ("  spaced   out  ", "spaced out"), ("", ""), (None, "")]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(importer._sanitize_cell_text(raw), expected)

    def test_fingerprint_ignores_case_and_punctuation(self):
        a = importer._compute_question_fingerprint("What is X?", ["One", "Two"])
        b = importer._compute_question_fingerprint("what is x", ["one", "two"])
        c = importer._compute_question_fingerprint("What is Y?", ["One", "Two"])
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 16)

    def test_intro_detection(self):
        cases = [("Welcome to the exam", 1, False, True),
                 ("Instructions", 1, False, True),
                 ("Essay Questions", 5, True, True),
                 ("1. Real question?", 1, False, False),
                 ("A. option", 1, False, False),
                 ("Explanation: why", 1, True, False),
                 ("", 1, False, True),
                 ("A long unnumbered statement that continues the question?",
                  9, True, False)]
        for text, line_idx, active, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    importer._is_non_question_intro(text, line_idx, active), expected)


def pdf_line(text, marked=False, sig=0.0, page=1, idx=5, **extra):
    line = {"page": page, "page_line_idx": idx, "text": text,
            "marked": marked, "signal_strength": sig}
    line.update(extra)
    return line


def mcq_lines(marked_idx=0, sig=0.9, question="1. Capital of France?"):
    opts = ["A. Paris", "B. Rome", "C. Berlin", "D. Madrid"]
    lines = [pdf_line(question)]
    lines += [pdf_line(t, marked=(i == marked_idx), sig=sig if i == marked_idx else 0.0)
              for i, t in enumerate(opts)]
    return lines


class PdfImporterParseTests(unittest.TestCase):
    def test_marked_option_is_the_answer(self):
        for marked in range(4):
            with self.subTest(marked=marked):
                result = importer.parse_mcq_to_csv_rows(mcq_lines(marked_idx=marked))
                self.assertEqual(result["total_extracted"], 1)
                self.assertEqual(result["verified_count"], 1)
                self.assertEqual(result["csv_rows"][0][5], marked)
                self.assertEqual(result["csv_rows"][0][0], "Capital of France?")

    def test_review_flagging_matrix(self):
        cases = [
            ("no mark", mcq_lines(marked_idx=None), 0, 1),
            ("weak mark", mcq_lines(sig=0.5), 0, 1),
            ("strong mark", mcq_lines(sig=0.95), 0, 0),
        ]
        for name, lines, correct, review in cases:
            with self.subTest(name=name):
                result = importer.parse_mcq_to_csv_rows(lines)
                self.assertEqual(result["csv_rows"][0][5], correct)
                self.assertEqual(result["needs_review_count"], review)
                if review:
                    self.assertIn("مراجعة مطلوبة", result["csv_rows"][0][6])

    def test_two_marked_options_need_review_highest_wins(self):
        lines = mcq_lines(marked_idx=1, sig=0.8)
        lines[1] = pdf_line("A. Paris", marked=True, sig=0.95)
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][5], 0)
        self.assertEqual(result["needs_review_count"], 1)

    def test_contrast_only_inference(self):
        lines = [pdf_line("1. Q?"), pdf_line("A. x", sig=0.1),
                 pdf_line("B. y", sig=0.9), pdf_line("C. z"), pdf_line("D. w")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][5], 1)
        self.assertEqual(result["needs_review_count"], 1)

    def test_partial_options_and_gaps(self):
        two = importer.parse_mcq_to_csv_rows(
            [pdf_line("1. Q?"), pdf_line("A. x", True, 0.9), pdf_line("B. y")])
        self.assertEqual(two["csv_rows"][0][1:5], ("x", "y", "-", "-"))
        self.assertEqual(two["needs_review_count"], 1)
        gap = importer.parse_mcq_to_csv_rows(
            [pdf_line("1. Q?"), pdf_line("A. x"),
             pdf_line("C. z", True, 0.9), pdf_line("D. w")])
        self.assertEqual(gap["csv_rows"][0][1:5], ("x", "-", "z", "w"))
        self.assertEqual(gap["csv_rows"][0][5], 2)

    def test_essay_isolation(self):
        cases = [
            ("no options", [pdf_line("1. Discuss at length")], 1),
            ("one option", [pdf_line("1. Discuss"), pdf_line("A. x")], 1),
            ("essay section", mcq_lines() + [pdf_line("Essay Questions"),
                                             pdf_line("2. Discuss X"),
                                             pdf_line("3. Discuss Y")], 2),
        ]
        for name, lines, essay_count in cases:
            with self.subTest(name=name):
                result = importer.parse_mcq_to_csv_rows(lines)
                self.assertEqual(result["essay_count"], essay_count)

    def test_answer_key_and_explanation_lines(self):
        lines = mcq_lines(marked_idx=None) + [pdf_line("Answer Key: C")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][5], 2)
        self.assertEqual(result["verified_count"], 1)
        lines = mcq_lines() + [pdf_line("Explanation: because Paris")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][6], "because Paris")

    @unittest.expectedFailure
    def test_bug_numeric_answer_key_ignored(self):
        # BUG: ANSWER_KEY_LINE_RE accepts digits 1-4 but _letter_to_idx
        # returns None for them, so "Correct answer: 2" is silently dropped
        # and the question is flagged/unanswered instead of B.
        lines = mcq_lines(marked_idx=None) + [pdf_line("Correct answer: 2")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][5], 1)

    @unittest.expectedFailure
    def test_bug_fifth_option_merged_into_fourth(self):
        # BUG: OPT_START_RE only knows A-D; an "E. ..." line is treated as a
        # continuation of option D, corrupting it ("w E. v") with no review flag.
        lines = mcq_lines() + [pdf_line("E. Vienna")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertNotIn("Vienna", result["csv_rows"][0][4])

    def test_continuation_lines_and_repeated_option_letter(self):
        lines = [pdf_line("1. Long question"), pdf_line("continues here?"),
                 pdf_line("A. Paris", True, 0.9), pdf_line("B. Rome"),
                 pdf_line("C. Berlin"), pdf_line("D. Madrid")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][0],
                         "Long question continues here?")
        lines = mcq_lines()
        lines.insert(2, pdf_line("A. again"))
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][1], "Paris again")

    def test_arabic_options_and_formula_sanitising(self):
        lines = [pdf_line("1. ما العاصمة؟"), pdf_line("أ. القاهرة", True, 0.9),
                 pdf_line("ب. الرياض"), pdf_line("ج. دمشق"), pdf_line("د. بغداد")]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["csv_rows"][0][1], "القاهرة")
        self.assertEqual(result["csv_rows"][0][5], 0)
        lines = [pdf_line("1. =SUM(A1:A2)"), pdf_line("A. +x", True, 0.9),
                 pdf_line("B. @y"), pdf_line("C. -z"), pdf_line("D. w")]
        row = importer.parse_mcq_to_csv_rows(lines)["csv_rows"][0]
        self.assertEqual(row[0], "'=SUM(A1:A2)")
        self.assertEqual(row[1:4], ("'+x", "'@y", "'-z"))

    def test_duplicate_question_flagged(self):
        result = importer.parse_mcq_to_csv_rows(mcq_lines() + mcq_lines())
        self.assertEqual(result["total_extracted"], 2)
        self.assertEqual(result["verified_count"], 1)
        self.assertEqual(result["needs_review_count"], 1)
        self.assertIn("مكرر", result["csv_rows"][1][6])

    def test_intro_skipped_and_scanned_pages_reported(self):
        lines = [pdf_line("Welcome to the exam", idx=1)] + mcq_lines() + [
            pdf_line("", page=3, idx=0, scanned_page=True)]
        result = importer.parse_mcq_to_csv_rows(lines)
        self.assertEqual(result["skipped_intro_count"], 1)
        self.assertEqual(result["scanned_pages"], [3])
        self.assertEqual(result["total_extracted"], 1)

    def test_no_extractable_text_raises(self):
        cases = [[], [pdf_line("", page=2, idx=0, scanned_page=True)],
                 [pdf_line("Welcome", idx=1)]]
        for lines in cases:
            with self.subTest(lines=lines):
                with self.assertRaises(ValueError):
                    importer.parse_mcq_to_csv_rows(lines)


class PdfImporterRealPdfTests(unittest.TestCase):
    @staticmethod
    def _make_pdf(lines):
        doc = pymupdf.open()
        page = doc.new_page()
        y = 72
        for text, color in lines:
            page.insert_text((72, y), text, fontsize=12, color=color)
            y += 20
        data = doc.tobytes()
        doc.close()
        return data

    def test_red_option_detected_in_real_pdf(self):
        pdf = self._make_pdf([("1. Capital?", (0, 0, 0)), ("A. Paris", (1, 0, 0)),
                              ("B. Rome", (0, 0, 0)), ("C. Berlin", (0, 0, 0)),
                              ("D. Madrid", (0, 0, 0))])
        lines = importer.extract_pdf_lines(pdf)
        self.assertEqual([ln["marked"] for ln in lines],
                         [False, True, False, False, False])
        result = importer.extract_pdf_mcq_rows(pdf)
        self.assertEqual(result["csv_rows"][0][5], 0)
        self.assertEqual(result["verified_count"], 1)

    def test_blank_page_is_scanned_page(self):
        doc = pymupdf.open()
        doc.new_page()
        lines = importer.extract_pdf_lines(doc.tobytes())
        doc.close()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["scanned_page"])

    def test_empty_garbage_and_encrypted_pdfs(self):
        with self.assertRaises(ValueError):
            importer.extract_pdf_lines(b"")
        with self.assertRaises(Exception):
            importer.extract_pdf_mcq_rows(b"not a pdf at all")
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "1. Q?")
        encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                                owner_pw="owner", user_pw="user")
        doc.close()
        with self.assertRaises(ValueError) as raised:
            importer.extract_pdf_lines(encrypted)
        self.assertIn("كلمة مرور", str(raised.exception))

    def test_pdf_limits(self):
        self.assertEqual(importer.MAX_PDF_BYTES, 25 * 1024 * 1024)
        self.assertEqual(importer.MAX_PDF_PAGES, 250)

        class FakeDoc:
            def __init__(self, pages, needs_pass=False):
                self.page_count = pages
                self.is_encrypted = needs_pass
                self.needs_pass = needs_pass

        with self.assertRaises(ValueError):
            importer._enforce_pdf_limits(b"x" * (importer.MAX_PDF_BYTES + 1),
                                         FakeDoc(1))
        with self.assertRaises(ValueError):
            importer._enforce_pdf_limits(b"x", FakeDoc(251))
        importer._enforce_pdf_limits(b"x", FakeDoc(250))  # at limit: ok
        with self.assertRaises(ValueError):
            importer.extract_pdf_lines(b"x" * (importer.MAX_PDF_BYTES + 1))

    def test_upload_pdf_endpoint_disabled_and_enabled_paths(self):
        upload = UploadFile(filename="q.pdf", file=io.BytesIO(b"%PDF-fake"))
        with patch("api.index.verify_actor", return_value={"user_id": 1}):
            with self.assertRaises(HTTPException) as raised:
                index.upload_pdf(file=upload, x_telegram_init_data="v")
        self.assertEqual(raised.exception.status_code, 503)

        parsed = {"csv_rows": [("Q", "A", "B", "C", "D", 0, "")],
                  "total_extracted": 1, "verified_count": 1,
                  "needs_review_count": 0, "essay_count": 0,
                  "essay_questions": [], "review_items": [], "scanned_pages": []}
        cases = [
            ("bad extension", "q.txt", b"data", None, 400),
            ("parser ValueError", "q.pdf", b"data", ValueError("bad pdf"), 400),
            ("parser crash", "q.pdf", b"data", RuntimeError("boom"), 400),
        ]
        for name, filename, data, error, status in cases:
            with self.subTest(name=name):
                up = UploadFile(filename=filename, file=io.BytesIO(data))
                with patch.object(index, "PDF_WEB_IMPORT_ENABLED", True), \
                        patch("api.index.verify_actor", return_value={"user_id": 1}), \
                        patch("api.index.extract_pdf_mcq_rows", side_effect=error):
                    with self.assertRaises(HTTPException) as raised:
                        index.upload_pdf(file=up, x_telegram_init_data="v")
                self.assertEqual(raised.exception.status_code, status)
        with patch.object(index, "PDF_WEB_IMPORT_ENABLED", True), \
                patch.object(index, "_PDF_MAX_BYTES", 4), \
                patch("api.index.verify_actor", return_value={"user_id": 1}):
            up = UploadFile(filename="q.pdf", file=io.BytesIO(b"12345"))
            with self.assertRaises(HTTPException) as raised:
                index.upload_pdf(file=up, x_telegram_init_data="v")
            self.assertEqual(raised.exception.status_code, 413)
        up = UploadFile(filename="Q.PDF", file=io.BytesIO(b"%PDF"))
        with patch.object(index, "PDF_WEB_IMPORT_ENABLED", True), \
                patch("api.index.verify_actor", return_value={"user_id": 1}), \
                patch("api.index.extract_pdf_mcq_rows", return_value=parsed), \
                patch("api.index._insert_questions_into_bank",
                      return_value={"bank_id": 9, "bank_name": "B"}), \
                patch("api.index.write_audit_log"):
            result = index.upload_pdf(bank_name="B", file=up, x_telegram_init_data="v")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["bank_id"], 9)
        self.assertEqual(result["added"], 1)


# --------------------------------------------------------------------------
# PDF exporter (api/pdf_bank_exporter.py)
# --------------------------------------------------------------------------
class PdfExporterHelperTests(unittest.TestCase):
    def test_safe_float_matrix(self):
        cases = [(None, 7.0), ("", 7.0), (True, 7.0), (False, 7.0),
                 (0, 0.0), (2.5, 2.5), ("3", 3.0), (" 3.5 ", 3.5),
                 ("abc", 7.0), ("nan", 7.0), ("inf", 7.0),
                 (float("nan"), 7.0), (float("inf"), 7.0), ([], 7.0), ({}, 7.0),
                 (99, 10.0), (-5, 0.0)]  # clamped to [0, 10]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    exporter._safe_float(raw, 7.0, lo=0.0, hi=10.0), expected)

    def test_safe_int_and_bool_matrix(self):
        int_cases = [(None, 7), (True, 7), (0, 0), (2.9, 2), ("3", 3),
                     ("3.9", 3), ("abc", 7), (float("nan"), 7), ([], 7)]
        for raw, expected in int_cases:
            with self.subTest(kind="int", raw=raw):
                self.assertEqual(exporter._safe_int(raw, 7), expected)
        bool_cases = [(True, True), (False, False), (1, True), (0, False),
                      ("true", True), ("YES", True), ("on", True), ("1", True),
                      ("false", False), ("no", False), ("off", False),
                      ("0", False), ("", False), ("banana", True), (None, True),
                      (float("nan"), True)]
        for raw, expected in bool_cases:
            with self.subTest(kind="bool", raw=raw):
                self.assertEqual(exporter._safe_bool(raw, True), expected)

    def test_hex_to_rgb_matrix(self):
        default = (0.1, 0.2, 0.3)
        cases = [("#ff0000", (1.0, 0.0, 0.0)), ("f00", (1.0, 0.0, 0.0)),
                 ("#F00", (1.0, 0.0, 0.0)), (" #00ff00 ", (0.0, 1.0, 0.0)),
                 ("#gg0000", default), ("#12345", default),
                 ("#1234567", default), ("", default), (None, default),
                 (123, default)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(exporter._hex_to_rgb(raw, default), expected)

    def test_arabic_detection(self):
        cases = [("Hello", False, False), ("مرحبا", True, True),
                 ("Hello مرحبا", True, False), ("123", False, False),
                 ("", False, False), ("🧠", False, False)]
        for text, has, dominant in cases:
            with self.subTest(text=text):
                self.assertEqual(exporter._has_arabic(text), has)
                self.assertEqual(exporter._is_arabic_dominant(text), dominant)

    def test_clean_question_text_strips_numbering(self):
        cases = [("1. Question...", "Question"), ("Q2) Question", "Question"),
                 ("#3: Question", "Question"), ("10 - سؤال", "سؤال"),
                 ("Plain question?", "Plain question?")]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(exporter._clean_question_text(raw), expected)

    @unittest.expectedFailure
    def test_bug_clean_question_text_eats_leading_year_and_dose(self):
        # BUG: numbering stripper also eats content: "2024 was a year" ->
        # "was a year" and "3.5 mg dose?" -> "5 mg dose?" in exported PDFs.
        self.assertEqual(exporter._clean_question_text("2024 was a year"),
                         "2024 was a year")
        self.assertEqual(exporter._clean_question_text("3.5 mg dose?"),
                         "3.5 mg dose?")

    def test_option_labels(self):
        for idx, expected in enumerate(["A", "B", "C", "D", "E"]):
            with self.subTest(idx=idx):
                self.assertEqual(exporter._option_label(idx, "A"), expected)
                self.assertEqual(exporter._option_label(idx, "a"), expected.lower())
                self.assertEqual(exporter._option_label(idx, "1"), str(idx + 1))
        self.assertEqual([exporter._option_label(i, "ar") for i in range(5)],
                         ["أ", "ب", "ج", "د", "هـ"])
        self.assertEqual(exporter._option_label(0, "A", is_ar=True), "أ")
        self.assertEqual(exporter._option_label(10, "A"), "11")  # beyond J
        self.assertEqual(exporter._option_label(0, "unknown-style"), "A")

    def test_sanitize_glyphs_and_shaping(self):
        self.assertEqual(exporter._sanitize_glyphs("a\u200bb\x00c\td\ufffd"),
                         "ab c d")
        self.assertEqual(exporter._sanitize_glyphs(""), "")
        self.assertEqual(exporter._shape_single_line("hello"), "hello")
        shaped = exporter._shape_single_line("مرحبا بالعالم")
        self.assertTrue(shaped)
        self.assertNotEqual(shaped, "مرحبا بالعالم")  # presentation forms

    def test_wrap_text(self):
        font = exporter._pick_font("clean_sans")
        self.assertEqual(exporter._wrap_text("", font, 12, 100), [])
        self.assertEqual(exporter._wrap_text("one two\n\nthree", font, 12, 500),
                         ["one two", "three"])
        lines = exporter._wrap_text("x" * 100, font, 12, 50)
        self.assertGreater(len(lines), 5)
        self.assertEqual("".join(lines), "x" * 100)  # long word hard-split
        for line in lines:
            self.assertLessEqual(font.text_length(line, fontsize=12), 50 + 1)

    def test_category_colors_stable_and_junk_tolerant(self):
        questions = [{"category": f"Cat{i}"} for i in range(20)]
        colors = exporter._category_colors(questions)
        self.assertEqual(len(colors), 20)
        self.assertEqual(len({bg for bg, _ in colors.values()}), 20)
        self.assertEqual(colors, exporter._category_colors(questions))
        junk = exporter._category_colors(
            [None, "x", {"category": None}, {"category": "  "},
             {"category": " A "}, {"category": "a"}])
        self.assertEqual(list(junk), ["a"])  # case/space-insensitive dedupe
        self.assertEqual(exporter._category_colors(None), {})

    def test_font_fallback_chain(self):
        # Bundled Amiri (base64) covers Latin + Arabic presentation forms.
        for style in ["clean_sans", "bold_friendly", "soft_rounded", "unknown", "", None]:
            for bold in [False, True]:
                with self.subTest(style=style, bold=bold):
                    font = exporter._pick_font(style, bold=bold)
                    self.assertTrue(font.has_glyph(ord("A")))
                    self.assertTrue(font.has_glyph(0x627))  # Arabic alef
        bundled = pathlib.Path(exporter.__file__).parent / "fonts" / "Amiri-Regular.ttf.b64"
        self.assertTrue(exporter._bundled_font_bytes(str(bundled))[:4]
                        in (b"\x00\x01\x00\x00", b"OTTO", b"true"))
        # No font files at all -> built-in Helvetica fallback, never a crash.
        with patch("api.pdf_bank_exporter.os.path.exists", return_value=False):
            self.assertEqual(exporter._pick_font("clean_sans").name, "Helvetica")
            self.assertIn("Bold", exporter._pick_font("clean_sans", bold=True).name)


def build_pdf(questions, settings=None, solved=False, name="Demo"):
    base = {"show_index": False, "cover_enabled": False}
    if settings:
        base.update(settings)
    data = exporter.build_bank_pdf_bytes(name, questions, solved=solved,
                                         settings=base)
    assert data.startswith(b"%PDF")
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        pages = [page.get_text() for page in doc]
        spans = [(s["text"], s["color"]) for page in doc
                 for block in page.get_text("dict")["blocks"]
                 for line in block.get("lines", [])
                 for s in line.get("spans", [])]
    return pages, spans


class PdfExporterBuildTests(unittest.TestCase):
    MCQ = {"question": "Pick one?", "options": ["RIGHTONE", "WRONGONE"],
           "correct_idx": 0, "explanation": "WHYEXPL"}

    def test_solved_vs_unsolved_colour_spans_and_answer_leak(self):
        _, solved_spans = build_pdf([self.MCQ], solved=True)
        colours = dict(solved_spans)
        self.assertEqual(colours["RIGHTONE"], 0x2E626D)   # answer colour
        self.assertEqual(colours["WRONGONE"], 0x282C31)   # body colour
        self.assertIn("WHYEXPL", colours)
        _, unsolved_spans = build_pdf([self.MCQ], solved=False)
        colours = dict(unsolved_spans)
        self.assertEqual(colours["RIGHTONE"], colours["WRONGONE"])
        self.assertNotIn("WHYEXPL", colours)
        # Written answer must not leak into the unsolved PDF.
        written = {"q_type": "written", "question": "Essay?",
                   "written_answer": "SECRETANS"}
        pages, _ = build_pdf([written], solved=False)
        self.assertNotIn("SECRETANS", "".join(pages))
        pages, _ = build_pdf([written], solved=True)
        self.assertIn("SECRETANS", "".join(pages))

    def test_custom_colours_and_settings_typing(self):
        _, spans = build_pdf([self.MCQ], solved=True,
                             settings={"col_answer": "#ff0000",
                                       "col_text": "#0000ff"})
        colours = dict(spans)
        self.assertEqual(colours["RIGHTONE"], 0xFF0000)
        self.assertEqual(colours["Pick one?"], 0x0000FF)
        # Junk-typed settings must not crash the export job.
        junk_settings = [
            {"body_font": "abc", "gap_questions": float("nan"),
             "col_text": "junk", "show_category": "yes"},
            {"body_font": 9999, "cover_size": -1, "sec_font_size": None},
            {"custom_headings": "not-a-list"},
            {"custom_headings": ["junk", {"text": "H", "placement": "before_q_x"},
                                 {"text": "H", "placement": "bogus"},
                                 {"text": "", "placement": "before_q_1"}]},
        ]
        for settings in junk_settings:
            with self.subTest(settings=settings):
                pages, _ = build_pdf([self.MCQ], settings=settings)
                self.assertIn("Pick one?", "".join(pages))
        data = exporter.build_bank_pdf_bytes("Demo", [self.MCQ], solved="false",
                                             settings="not-a-dict")
        self.assertTrue(data.startswith(b"%PDF"))

    def test_question_input_typing(self):
        cases = [
            ("empty list", []), ("None", None), ("single dict", self.MCQ),
            ("junk rows mixed", ["junk", None, 42, self.MCQ]),
            ("correct_idx oob", [{**self.MCQ, "correct_idx": 99}]),
            ("correct_idx negative", [{**self.MCQ, "correct_idx": -1}]),
            ("correct_idx string", [{**self.MCQ, "correct_idx": "0"}]),
        ]
        for name, questions in cases:
            with self.subTest(name=name):
                pages, _ = build_pdf(questions, solved=True)
                self.assertGreaterEqual(len(pages), 1)

    def test_tall_card_splits_across_pages_without_losing_text(self):
        tall = {"question": "TALLSTART " + "word " * 800 + "TALLEND",
                "options": ["optone " * 100, "B"], "correct_idx": 0,
                "explanation": "expl " * 200}
        pages, _ = build_pdf([tall], solved=True)
        self.assertGreater(len(pages), 1)
        joined = "".join(pages)
        self.assertIn("TALLSTART", joined)
        self.assertIn("TALLEND", joined)
        # No text drawn outside the page box on any page.
        data = exporter.build_bank_pdf_bytes(
            "Demo", [tall], solved=True,
            settings={"show_index": False, "cover_enabled": False})
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            for page in doc:
                for block in page.get_text("dict")["blocks"]:
                    x0, y0, x1, y1 = block["bbox"]
                    self.assertGreaterEqual(y0, -1)
                    self.assertLessEqual(y1, page.rect.height + 1)

    def test_adjacent_titles_and_index(self):
        questions = [
            {"q_type": "title", "question": "TITLEONE"},
            {"q_type": "title", "question": "TITLETWO"},
            {"question": "After titles?", "options": ["A", "B"], "correct_idx": 0},
            {"q_type": "title", "question": "TITLEEND"},
        ]
        pages, _ = build_pdf(questions, settings={"show_index": True})
        joined = "".join(pages)
        for marker in ["TITLEONE", "TITLETWO", "After titles?", "TITLEEND"]:
            self.assertIn(marker, joined)
        # Adjacent titles stay together with the following question.
        self.assertTrue(any("TITLEONE" in p and "TITLETWO" in p
                            and "After titles?" in p for p in pages))
        # Title-only bank still renders.
        pages, _ = build_pdf([{"q_type": "title", "question": "ONLYTITLE"}])
        self.assertIn("ONLYTITLE", "".join(pages))

    def test_custom_heading_placement(self):
        pages, _ = build_pdf(
            [self.MCQ, {**self.MCQ, "question": "Second?"}],
            settings={"custom_headings": [
                {"text": "HEADINGMARK", "placement": "before_q_2"}]})
        self.assertTrue(any("HEADINGMARK" in p and "Second?" in p for p in pages))
        self.assertFalse(any("HEADINGMARK" in p and "Pick one?" in p
                             and "Second?" not in p for p in pages))


# --------------------------------------------------------------------------
# Templates
# --------------------------------------------------------------------------
class TemplateButtonTests(unittest.TestCase):
    def test_sanitize_button_url_matrix(self):
        good = ["https://example.com", "http://example.com/x?y=1",
                "tg://resolve?domain=bot", "HTTPS://EXAMPLE.COM",
                "  https://example.com  "]
        for url in good:
            with self.subTest(url=url):
                self.assertEqual(index._sanitize_button_url(url), url.strip())
        bad = ["", "   ", "javascript:alert(1)", "data:text/html,hi",
               "//example.com", "ftp://example.com", "example.com"]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(HTTPException) as raised:
                    index._sanitize_button_url(url)
                self.assertEqual(raised.exception.status_code, 400)

    def test_normalize_buttons_caps_and_cleaning(self):
        btn = index.BroadcastButtonItem
        self.assertEqual(index._normalize_buttons_payload([]), [])
        self.assertEqual(
            index._normalize_buttons_payload([[btn(text=" Go ", url=" https://e.com ")]]),
            [[{"text": "Go", "url": "https://e.com"}]])
        # Blank-label buttons and empty rows drop out.
        self.assertEqual(
            index._normalize_buttons_payload([[btn(text=" ", url="https://e.com")]]), [])
        # Caps: 12 rows x 4 buttons, label truncated to 64 chars.
        grid = [[btn(text=f"b{i}", url="https://e.com") for i in range(6)]
                for _ in range(15)]
        normalized = index._normalize_buttons_payload(grid)
        self.assertEqual(len(normalized), 12)
        self.assertTrue(all(len(row) == 4 for row in normalized))
        long_label = index._normalize_buttons_payload(
            [[btn(text="x" * 100, url="https://e.com")]])
        self.assertEqual(len(long_label[0][0]["text"]), 64)
        with self.assertRaises(HTTPException):
            index._normalize_buttons_payload([[btn(text="x", url="javascript:1")]])

    def test_can_modify_template_matrix(self):
        cases = [(OWNER, None, True), (OWNER, 999, True),
                 (admin(5), 5, True), (admin(5), 6, False),
                 (admin(5), None, False),   # legacy template: owner only
                 (admin(5), "5", True)]
        for actor, created_by, expected in cases:
            with self.subTest(role=actor["role"], created_by=created_by):
                self.assertEqual(index._can_modify_template(actor, created_by),
                                 expected)


def template_req(name="Tpl", body="<b>hi</b>", buttons=None, category="عام"):
    return index.TemplateUpsertReq(name=name, category=category,
                                   body_html=body, buttons=buttons or [])


class TemplateCrudTests(unittest.TestCase):
    def _call(self, fn, actor, cursor=None, *args):
        conn = FakeConn(cursor or FakeCursor())
        with patch("api.index.verify_actor", return_value=actor), \
                pooled(conn), patch("api.index.write_audit_log") as audit:
            return fn(*args, "valid"), conn, audit

    def test_list_templates_scoping_and_shape(self):
        rows = [(2, "Mine", None, "<b>x</b>", '[{"text":"a","url":"https://e.com"}]',
                 1, 200, None, datetime(2026, 1, 2, tzinfo=timezone.utc)),
                (1, "Legacy", "Cat", "", None, 0, None, "Someone", None)]
        cases = [("owner sees all", OWNER, False),
                 ("admin-manager sees all", admin(200, can_manage_admins=True), False),
                 ("plain admin scoped", admin(200), True)]
        for name, actor, scoped in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchall_rows=rows)
                result, _, _ = self._call(index.list_templates, actor, cursor)
                query, params = cursor.statements[0]
                if scoped:
                    self.assertIn("created_by = %s OR created_by IS NULL", query)
                    self.assertEqual(params, (200,))
                else:
                    self.assertNotIn("WHERE", query)
                self.assertEqual(result[0]["category"], "عام")       # default
                self.assertEqual(result[0]["owner_name"], "المالك")  # default
                self.assertEqual(result[0]["buttons"],
                                 [{"text": "a", "url": "https://e.com"}])
                self.assertTrue(result[0]["disable_preview"])
                self.assertEqual(result[1]["buttons"], [])
                self.assertIsNone(result[1]["created_by"])

    def test_create_template_matrix(self):
        cases = [
            ("owner", OWNER, template_req(), None),
            ("publisher admin", admin(200, can_publish=True), template_req(), None),
            ("no publish perm", admin(200), template_req(), 403),
            ("blank name", OWNER, template_req(name="  "), 400),
            ("empty body no buttons", OWNER, template_req(body=" "), 400),
            ("buttons only", OWNER, template_req(
                body="", buttons=[[index.BroadcastButtonItem(
                    text="Go", url="https://e.com")]]), None),
            ("bad button url", OWNER, template_req(
                buttons=[[index.BroadcastButtonItem(text="Go", url="javascript:1")]]),
             400),
        ]
        for name, actor, req, status in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchone_results=[(77,)])
                if status is None:
                    result, conn, audit = self._call(
                        index.create_template, actor, cursor, req)
                    self.assertEqual(result, {"status": "ok", "id": 77, "name": "Tpl"})
                    self.assertEqual(conn.commits, 1)
                    audit.assert_called_once()
                    params = cursor.statements[-1][1]
                    self.assertEqual(params[5], actor["user_id"])  # created_by
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self._call(index.create_template, actor, cursor, req)
                    self.assertEqual(raised.exception.status_code, status)

    def test_update_delete_ownership_matrix(self):
        # (actor, created_by, expected status or None)
        matrix = [(OWNER, None, None), (OWNER, 999, None),
                  (admin(200, can_publish=True), 200, None),
                  (admin(200, can_publish=True), 201, 403),
                  (admin(200, can_publish=True), None, 403),
                  (admin(200, can_delete=True), 200, 403)]  # delete perm != publish
        for actor, created_by, status in matrix:
            for action in ["update", "delete"]:
                with self.subTest(role=actor["role"], created_by=created_by,
                                  action=action,
                                  perms={p: actor.get(p) for p in PERMS if actor.get(p)}):
                    if action == "update":
                        cursor = FakeCursor(fetchone_results=[(created_by,)])
                        call = lambda: self._call(index.update_template, actor,
                                                  cursor, 5, template_req())
                    else:
                        cursor = FakeCursor(fetchone_results=[("Tpl", created_by)])
                        call = lambda: self._call(index.delete_template, actor,
                                                  cursor, 5)
                    if status is None:
                        result, conn, _ = call()
                        self.assertEqual(result["status"], "ok")
                        self.assertEqual(conn.commits, 1)
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            call()
                        self.assertEqual(raised.exception.status_code, status)

    def test_update_delete_missing_and_race_rowcount(self):
        for action in ["update", "delete"]:
            with self.subTest(action=action, case="missing"):
                cursor = FakeCursor(fetchone_results=[None])
                fn = index.update_template if action == "update" else index.delete_template
                args = (5, template_req()) if action == "update" else (5,)
                with self.assertRaises(HTTPException) as raised:
                    self._call(fn, OWNER, cursor, *args)
                self.assertEqual(raised.exception.status_code, 404)
            with self.subTest(action=action, case="rowcount race"):
                row = (OWNER_ID,) if action == "update" else ("Tpl", OWNER_ID)
                cursor = FakeCursor(fetchone_results=[row], rowcount=0)
                fn = index.update_template if action == "update" else index.delete_template
                args = (5, template_req()) if action == "update" else (5,)
                with self.assertRaises(HTTPException) as raised:
                    self._call(fn, OWNER, cursor, *args)
                self.assertEqual(raised.exception.status_code, 404)

    @unittest.expectedFailure
    def test_bug_update_template_allows_empty_body_and_no_buttons(self):
        # BUG: create_template rejects empty body + no buttons (400) but
        # update_template does not, so a template can be blanked by editing.
        cursor = FakeCursor(fetchone_results=[(OWNER_ID,)])
        with self.assertRaises(HTTPException) as raised:
            self._call(index.update_template, OWNER, cursor, 5,
                       template_req(body="", buttons=[]))
        self.assertEqual(raised.exception.status_code, 400)


# --------------------------------------------------------------------------
# Communities (saved destinations)
# --------------------------------------------------------------------------
class CommunityTests(unittest.IsolatedAsyncioTestCase):
    def test_list_hides_chat_id_without_destination_permission(self):
        rows = [(2, "Group B", "-1002", 9), (1, "Group A", "@chan", None)]
        cases = [("owner", OWNER, True),
                 ("destination manager", admin(200, can_manage_destinations=True), True),
                 ("plain admin", admin(200), False),
                 ("publisher only", admin(200, can_publish=True), False)]
        for name, actor, visible in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchall_rows=rows)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(FakeConn(cursor)):
                    result = index.get_communities("valid")
                self.assertEqual(result[0]["title"], "Group B")
                self.assertEqual("chat_id" in result[0], visible)
                self.assertEqual("topic_id" in result[0], visible)
                if visible:
                    self.assertEqual(result[0]["chat_id"], "-1002")
                    self.assertEqual(result[0]["topic_id"], 9)

    def test_add_community_matrix(self):
        manager = admin(200, can_manage_destinations=True)
        cases = [
            ("owner", OWNER, index.CommunityCreateReq(title=" G ", chat_id=" -1001 "), None),
            ("manager", manager, index.CommunityCreateReq(
                title="G", chat_id="@chan", topic_id=12), None),
            ("no perm", admin(200), index.CommunityCreateReq(title="G", chat_id="-1"), 403),
            ("blank title", OWNER, index.CommunityCreateReq(title=" ", chat_id="-1"), 400),
            ("blank chat_id", OWNER, index.CommunityCreateReq(title="G", chat_id=" "), 400),
        ]
        for name, actor, req, status in cases:
            with self.subTest(name=name):
                cursor = FakeCursor()
                conn = FakeConn(cursor)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(conn), patch("api.index.write_audit_log"):
                    if status is None:
                        self.assertEqual(index.add_community(req, "valid"),
                                         {"status": "ok"})
                        params = cursor.statements[-1][1]
                        self.assertEqual(params[0], params[0].strip())
                        self.assertEqual(params[1], params[1].strip())
                        self.assertEqual(conn.commits, 1)
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.add_community(req, "valid")
                        self.assertEqual(raised.exception.status_code, status)

    @unittest.expectedFailure
    def test_bug_community_chat_id_and_topic_not_validated(self):
        # BUG: any string is saved as chat_id ("hello") and negative topic_id
        # is accepted; failures only surface later at publish/test time.
        with self.assertRaises(ValidationError):
            index.CommunityCreateReq(title="G", chat_id="hello", topic_id=-5)

    def test_update_community_matrix(self):
        req = index.CommunityCreateReq(title="New", chat_id="@new", topic_id=3)
        cases = [("owner ok", OWNER, ("Old",), None),
                 ("manager ok", admin(200, can_manage_destinations=True), ("Old",), None),
                 ("no perm", admin(200), ("Old",), 403),
                 ("missing", OWNER, None, 404),
                 ("blank title", OWNER, ("Old",), 400)]
        for name, actor, existing, status in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchone_results=[existing])
                use_req = (index.CommunityCreateReq(title=" ", chat_id="@new")
                           if name == "blank title" else req)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(FakeConn(cursor)), patch("api.index.write_audit_log"):
                    if status is None:
                        self.assertEqual(index.update_community(7, use_req, "valid"),
                                         {"status": "ok"})
                        self.assertEqual(cursor.statements[-1][1],
                                         ("New", "@new", 3, 7))
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.update_community(7, use_req, "valid")
                        self.assertEqual(raised.exception.status_code, status)

    def test_delete_community_permission_matrix(self):
        # Needs BOTH can_delete and can_manage_destinations (owner bypasses).
        cases = [("owner", OWNER, None),
                 ("both perms", admin(200, can_delete=True,
                                      can_manage_destinations=True), None),
                 ("delete only", admin(200, can_delete=True), 403),
                 ("destinations only", admin(200, can_manage_destinations=True), 403),
                 ("neither", admin(200), 403)]
        for name, actor, status in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchone_results=[("Group",)])
                conn = FakeConn(cursor)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(conn), patch("api.index.write_audit_log"):
                    if status is None:
                        self.assertEqual(index.delete_community(7, "valid"),
                                         {"status": "ok"})
                        self.assertIn("DELETE FROM communities", cursor.queries[-1])
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.delete_community(7, "valid")
                        self.assertEqual(raised.exception.status_code, status)
                        self.assertEqual(cursor.statements, [])
        cursor = FakeCursor(fetchone_results=[None])
        with patch("api.index.verify_actor", return_value=OWNER), \
                pooled(FakeConn(cursor)), patch("api.index.write_audit_log"):
            with self.assertRaises(HTTPException) as raised:
                index.delete_community(7, "valid")
        self.assertEqual(raised.exception.status_code, 404)

    async def test_test_community_matrix(self):
        manager = admin(200, can_manage_destinations=True)
        cases = [
            ("with topic", manager, ("Group", " -100123 ", 9), False, None),
            ("topic zero omitted", manager, ("Group", "-100123", 0), False, None),
            ("no topic", OWNER, ("Group", "@chan", None), False, None),
            ("missing", manager, None, False, 404),
            ("no perm", admin(200), ("Group", "-1", None), False, 403),
            ("bot failure", manager, ("Group", "-1", None), True, 400),
        ]
        for name, actor, row, bot_fail, status in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchone_results=[row])
                bot_app = FakeBotApp(fail=bot_fail)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(FakeConn(cursor)), \
                        patch("api.index.build_bot_app", return_value=bot_app), \
                        patch("api.index.write_audit_log"):
                    if status is None:
                        result = await index.test_community(
                            index.CommunityTestReq(comm_id=7), "valid")
                        self.assertEqual(result, {"status": "ok"})
                        sent = bot_app.bot.sent_messages[0]
                        self.assertEqual(sent["chat_id"], row[1].strip())
                        if row[2]:
                            self.assertEqual(sent["message_thread_id"], row[2])
                        else:
                            self.assertNotIn("message_thread_id", sent)
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            await index.test_community(
                                index.CommunityTestReq(comm_id=7), "valid")
                        self.assertEqual(raised.exception.status_code, status)
                        if status == 403:
                            self.assertEqual(bot_app.bot.sent_messages, [])


# --------------------------------------------------------------------------
# Admins
# --------------------------------------------------------------------------
class AdminListTests(unittest.TestCase):
    def test_list_admins_shape_and_owner_forcing(self):
        rows = [
            (OWNER_ID, "Owner", None, 0, 0, 0, 0, 0, 0, 0, 0),
            (200, "Admin", None, 1, 0, 1, 0, 1, 0, 1, 0),
            (201, "Tagged", "VIP", 1, 1, 1, 1, 1, 1, 1, 1),
        ]
        cursor = FakeCursor(fetchall_rows=rows)
        with patch("api.index.verify_actor", return_value=OWNER), \
                patch("api.index.get_owner_id", return_value=OWNER_ID), \
                pooled(FakeConn(cursor)):
            result = index.list_admins("valid")
        self.assertTrue(result[0]["is_owner"])
        self.assertEqual(result[0]["tag"], "المالك")
        # Owner diagnostics/destinations/collective forced True in listing.
        self.assertTrue(result[0]["can_view_diagnostics"])
        self.assertTrue(result[0]["can_manage_destinations"])
        self.assertTrue(result[0]["can_manage_collective_quizzes"])
        self.assertFalse(result[1]["is_owner"])
        self.assertEqual(result[1]["tag"], "مشرف")
        self.assertTrue(result[1]["can_create_bank"])
        self.assertFalse(result[1]["can_publish"])
        self.assertEqual(result[2]["tag"], "VIP")

    def test_list_admins_requires_manage_permission(self):
        for actor, allowed in [(OWNER, True),
                               (admin(200, can_manage_admins=True), True),
                               (admin(200, can_publish=True), False),
                               (admin(200), False)]:
            with self.subTest(role=actor["role"], allowed=allowed):
                cursor = FakeCursor(fetchall_rows=[])
                with patch("api.index.verify_actor", return_value=actor), \
                        patch("api.index.get_owner_id", return_value=OWNER_ID), \
                        pooled(FakeConn(cursor)):
                    if allowed:
                        self.assertEqual(index.list_admins("valid"), [])
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.list_admins("valid")
                        self.assertEqual(raised.exception.status_code, 403)


class AdminUpsertTests(unittest.TestCase):
    def _upsert(self, actor, req, existing=None):
        cursor = FakeCursor(fetchone_results=[existing])
        conn = FakeConn(cursor)
        with patch("api.index.verify_actor", return_value=actor), \
                patch("api.index.get_owner_id", return_value=OWNER_ID), \
                pooled(conn), patch("api.index.write_audit_log"), \
                patch("api.index._invalidate_actor_cache") as invalidate:
            result = index.upsert_admin(req, "valid")
        insert_params = cursor.statements[-1][1]
        return result, insert_params, conn, invalidate

    def test_owner_sets_permissions_verbatim(self):
        req = index.AdminUpsertReq(
            user_id=300, name="  New  ", tag=" VIP ",
            can_create_bank=True, can_edit_others_banks=True, can_delete=False,
            can_publish=True, can_manage_admins=False, can_view_diagnostics=True,
            can_manage_destinations=False, can_manage_collective_quizzes=True)
        result, params, conn, invalidate = self._upsert(OWNER, req, existing=None)
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(params[:3], (300, "New", "VIP"))
        self.assertEqual(params[3:], (True, True, False, True, False, True,
                                       False, True))
        self.assertEqual(conn.commits, 1)
        invalidate.assert_called_once_with(300)

    def test_manager_cannot_change_any_permissions(self):
        manager = admin(200, can_manage_admins=True)
        all_true = index.AdminUpsertReq(
            user_id=300, **{p: True for p in PERMS})
        # New admin created by a manager: all permissions forced False.
        _, params, _, _ = self._upsert(manager, all_true, existing=None)
        self.assertEqual(params[3:], (False,) * 8)
        # Existing admin: permissions preserved verbatim (no grant, no purge).
        existing = (True, False, True, False, True, False, True, False)
        all_false = index.AdminUpsertReq(user_id=300, **{p: False for p in PERMS})
        _, params, _, _ = self._upsert(manager, all_false, existing=existing)
        self.assertEqual(params[3:], existing)
        # Manager editing themselves cannot self-grant either.
        _, params, _, _ = self._upsert(
            manager, index.AdminUpsertReq(user_id=200, can_delete=True),
            existing=(False,) * 8)
        self.assertEqual(params[3:], (False,) * 8)

    def test_owner_target_protection(self):
        manager = admin(200, can_manage_admins=True)
        with patch("api.index.verify_actor", return_value=manager), \
                patch("api.index.get_owner_id", return_value=OWNER_ID), \
                patch("api.index.PooledConn") as pooled_mock:
            with self.assertRaises(HTTPException) as raised:
                index.upsert_admin(index.AdminUpsertReq(user_id=OWNER_ID), "valid")
        self.assertEqual(raised.exception.status_code, 403)
        pooled_mock.assert_not_called()
        # Owner editing own row: all permissions forced True, tag forced.
        _, params, _, _ = self._upsert(
            OWNER, index.AdminUpsertReq(user_id=OWNER_ID, tag="hacked",
                                        can_delete=False), existing=(False,) * 8)
        self.assertEqual(params[2], "المالك")
        self.assertEqual(params[3:], (True,) * 8)

    def test_upsert_requires_manage_permission_and_name_cleaning(self):
        with patch("api.index.verify_actor", return_value=admin(200)), \
                patch("api.index.get_owner_id", return_value=OWNER_ID), \
                patch("api.index.PooledConn") as pooled_mock:
            with self.assertRaises(HTTPException) as raised:
                index.upsert_admin(index.AdminUpsertReq(user_id=300), "valid")
        self.assertEqual(raised.exception.status_code, 403)
        pooled_mock.assert_not_called()
        # Blank name/tag fall back to defaults via request model + cleaning.
        _, params, _, _ = self._upsert(
            OWNER, index.AdminUpsertReq(user_id=300, name=None, tag="  "),
            existing=None)
        self.assertEqual(params[1], "مشرف")
        self.assertEqual(params[2], "مشرف")

    @unittest.expectedFailure
    def test_bug_admin_user_id_not_validated_positive(self):
        # BUG: user_id 0 / negative / bool(True->1) are accepted by the
        # request model and would be inserted as admin rows.
        for bad in [0, -1, True]:
            with self.subTest(user_id=bad):
                with self.assertRaises(ValidationError):
                    index.AdminUpsertReq(user_id=bad)


class AdminRemoveTests(unittest.TestCase):
    def _remove(self, actor, admin_id, row=("Admin", "مشرف", False), rowcount=1):
        cursor = FakeCursor(fetchone_results=[row], rowcount=rowcount)
        conn = FakeConn(cursor)
        with patch("api.index.verify_actor", return_value=actor), \
                patch("api.index.get_owner_id", return_value=OWNER_ID), \
                pooled(conn), patch("api.index.write_audit_log"), \
                patch("api.index._invalidate_actor_cache") as invalidate:
            result = index.remove_admin(admin_id, "valid")
        return result, cursor, conn, invalidate

    def test_remove_admin_matrix(self):
        manager = admin(200, can_manage_admins=True)
        cases = [
            # (name, actor, target, target_can_manage, status)
            ("owner removes admin", OWNER, 300, False, None),
            ("owner removes manager", OWNER, 300, True, None),
            ("manager removes plain admin", manager, 300, False, None),
            ("manager removes other manager (purge)", manager, 300, True, 403),
            ("manager removes self", manager, 200, True, None),
            ("owner removes self/owner row", OWNER, OWNER_ID, True, 403),
            ("manager removes owner", manager, OWNER_ID, True, 403),
            ("no manage perm", admin(200), 300, False, 403),
        ]
        for name, actor, target, target_manages, status in cases:
            with self.subTest(name=name):
                if status is None:
                    result, cursor, conn, invalidate = self._remove(
                        actor, target, row=("Admin", "مشرف", target_manages))
                    self.assertEqual(result, {"status": "ok"})
                    self.assertIn("DELETE FROM admins", cursor.queries[-1])
                    self.assertEqual(conn.commits, 1)
                    invalidate.assert_called_once_with(target)
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self._remove(actor, target,
                                     row=("Admin", "مشرف", target_manages))
                    self.assertEqual(raised.exception.status_code, status)

    def test_remove_missing_and_race(self):
        with self.assertRaises(HTTPException) as raised:
            self._remove(OWNER, 300, row=None)
        self.assertEqual(raised.exception.status_code, 404)
        with self.assertRaises(HTTPException) as raised:
            self._remove(OWNER, 300, rowcount=0)
        self.assertEqual(raised.exception.status_code, 404)


# --------------------------------------------------------------------------
# Logs + undo
# --------------------------------------------------------------------------
class LogsTests(unittest.TestCase):
    def test_get_logs_scoping_and_can_undo_shape(self):
        when = datetime(2026, 1, 2, tzinfo=timezone.utc)
        rows = [
            (5, "Owner", "owner", None, "delete_bank", "deleted", "restore_bank", False, when),
            (4, "Admin", "admin", None, "delete_bank", "deleted", "restore_bank", True, None),
            (3, "Admin", "admin", "VIP", "export_csv", "exported", None, False, None),
        ]
        cases = [("owner sees all", OWNER, "LIMIT 120", None),
                 ("manager sees all", admin(200, can_manage_admins=True),
                  "LIMIT 120", None),
                 ("plain admin own only", admin(200), "LIMIT 80", (200,))]
        for name, actor, limit, params in cases:
            with self.subTest(name=name):
                cursor = FakeCursor(fetchall_rows=rows)
                with patch("api.index.verify_actor", return_value=actor), \
                        patch("api.index.cleanup_old_logs") as cleanup, \
                        pooled(FakeConn(cursor)):
                    result = index.get_logs("valid")
                cleanup.assert_called_once()
                self.assertIn(limit, cursor.queries[0])
                self.assertEqual(cursor.statements[0][1], params)
                self.assertEqual([r["can_undo"] for r in result],
                                 [True, False, False])
                self.assertEqual(result[0]["actor_tag"], "المالك")
                self.assertEqual(result[1]["actor_tag"], "مشرف")
                self.assertEqual(result[2]["actor_tag"], "VIP")
                self.assertTrue(result[1]["undone"])
                self.assertEqual(result[0]["created_at"], when.isoformat())

    def test_clear_logs_owner_only(self):
        for actor, status in [(OWNER, None),
                              (admin(200, can_manage_admins=True), 403),
                              (admin(200, can_delete=True), 403)]:
            with self.subTest(role=actor["role"], status=status):
                cursor = FakeCursor()
                conn = FakeConn(cursor)
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(conn):
                    if status is None:
                        self.assertEqual(index.clear_logs("valid"), {"status": "ok"})
                        self.assertEqual(cursor.queries, ["DELETE FROM audit_logs"])
                        self.assertEqual(conn.commits, 1)
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.clear_logs("valid")
                        self.assertEqual(raised.exception.status_code, status)
                        self.assertEqual(cursor.statements, [])


def undo_payload(owner_id=200, questions=None, bank_name="Bank"):
    return {"undo_kind": "restore_bank", "bank_name": bank_name,
            "owner_id": owner_id, "owner_name": "Admin",
            "questions": questions if questions is not None else [
                {"question": "Q1", "q_type": "mcq", "options": ["A", "B"],
                 "correct_idx": 1, "explanation": "", "category": "C",
                 "written_answer": ""},
                {"question": "Essay", "q_type": "written", "written_answer": "ans"},
            ]}


class UndoLogTests(unittest.TestCase):
    def _undo(self, actor, log_row, name_collision=None, rowcount=1,
              execute_error=None):
        fetchones = [log_row]
        if log_row is not None:
            fetchones += [name_collision, (555,)]
        cursor = FakeCursor(fetchone_results=fetchones, rowcount=rowcount,
                            execute_error=execute_error)
        conn = FakeConn(cursor)
        with patch("api.index.verify_actor", return_value=actor), \
                pooled(conn), patch("api.index.write_audit_log") as audit:
            result = index.undo_audit_log(9, "valid")
        return result, cursor, conn, audit

    def test_undo_success_restores_bank_and_questions(self):
        actor = admin(200, can_delete=True)
        row = (9, 200, "delete_bank", undo_payload(), False)
        result, cursor, conn, audit = self._undo(actor, row)
        self.assertEqual(result, {"status": "ok", "bank_id": 555,
                                  "restored_questions": 2})
        self.assertEqual(conn.commits, 1)
        audit.assert_called_once()
        inserts = [q for q in cursor.queries if "INSERT INTO questions" in q]
        self.assertEqual(len(inserts), 2)
        self.assertIn("FOR UPDATE", cursor.queries[0])
        self.assertIn("undone = TRUE", cursor.queries[-1])

    def test_undo_name_collision_gets_restored_suffix(self):
        row = (9, 200, "delete_bank", undo_payload(), False)
        _, cursor, _, _ = self._undo(OWNER, row, name_collision=(123,))
        bank_insert = [p for q, p in cursor.statements
                       if "INSERT INTO banks" in q][0]
        self.assertEqual(bank_insert[0], "Bank (مستعاد)")

    def test_undo_permission_and_state_matrix(self):
        payload = undo_payload()
        cases = [
            ("no can_delete", admin(200), (9, 200, "delete_bank", payload, False), 403),
            ("missing log", OWNER, None, 404),
            ("already undone", OWNER, (9, 200, "delete_bank", payload, True), 400),
            ("unsupported payload", OWNER, (9, 200, "export", {"undo_kind": "x"}, False), 400),
            ("null payload", OWNER, (9, 200, "export", None, False), 400),
            ("json string payload", OWNER,
             (9, 200, "delete_bank", json.dumps(payload), False), None),
            ("other admin's bank, no edit-others",
             admin(201, can_delete=True), (9, 200, "delete_bank", payload, False), 403),
            ("other admin's bank, can edit others",
             admin(201, can_delete=True, can_edit_others_banks=True),
             (9, 200, "delete_bank", payload, False), None),
            ("legacy unowned bank, admin",
             admin(201, can_delete=True, can_edit_others_banks=True),
             (9, 200, "delete_bank", undo_payload(owner_id=None), False), 403),
            ("legacy unowned bank, owner", OWNER,
             (9, 200, "delete_bank", undo_payload(owner_id=None), False), None),
        ]
        for name, actor, row, status in cases:
            with self.subTest(name=name):
                if status is None:
                    result, _, _, _ = self._undo(actor, row)
                    self.assertEqual(result["status"], "ok")
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self._undo(actor, row)
                    self.assertEqual(raised.exception.status_code, status)

    def test_undo_race_and_integrity_conflicts(self):
        row = (9, 200, "delete_bank", undo_payload(), False)
        # Concurrent undo won the UPDATE ... undone=FALSE race.
        with self.assertRaises(HTTPException) as raised:
            self._undo(OWNER, row, rowcount=0)
        self.assertEqual(raised.exception.status_code, 409)
        # Unique-name integrity error maps to 409, not 500.
        def integrity(query, params):
            if "INSERT INTO banks" in query:
                return psycopg2.IntegrityError("duplicate name")
            return None
        with self.assertRaises(HTTPException) as raised:
            self._undo(OWNER, row, execute_error=integrity)
        self.assertEqual(raised.exception.status_code, 409)

    @unittest.expectedFailure
    def test_bug_undo_malformed_payload_crashes_with_keyerror(self):
        # BUG: payload without bank_name (or a question without "question")
        # raises KeyError -> 500 instead of a clean 400.
        row = (9, 200, "delete_bank",
               {"undo_kind": "restore_bank", "owner_id": OWNER_ID}, False)
        with self.assertRaises(HTTPException) as raised:
            self._undo(OWNER, row)
        self.assertEqual(raised.exception.status_code, 400)


# --------------------------------------------------------------------------
# Collective-quiz settings (show_start_catalog)
# --------------------------------------------------------------------------
class SettingsTests(unittest.TestCase):
    def test_get_settings_row_variants(self):
        cases = [((True,), True), ((False,), False), ((1,), True),
                 ((0,), False), (None, True)]  # missing row defaults ON
        for row, expected in cases:
            with self.subTest(row=row):
                cursor = FakeCursor(fetchone_results=[row])
                with patch("api.index.verify_actor", return_value=OWNER), \
                        pooled(FakeConn(cursor)):
                    result = index.get_collective_quiz_settings("valid")
                self.assertEqual(result, {"show_start_catalog": expected})

    def test_settings_permission_matrix(self):
        for actor, allowed in [(OWNER, True),
                               (admin(200, can_manage_collective_quizzes=True), True),
                               (admin(200, can_manage_admins=True), False),
                               (admin(200), False)]:
            with self.subTest(role=actor["role"], allowed=allowed):
                cursor = FakeCursor(fetchone_results=[(True,)])
                with patch("api.index.verify_actor", return_value=actor), \
                        pooled(FakeConn(cursor)), \
                        patch("api.index.write_audit_log"):
                    if allowed:
                        index.get_collective_quiz_settings("valid")
                        result = index.update_collective_quiz_settings(
                            index.CollectiveQuizSettingsReq(show_start_catalog=False),
                            "valid")
                        self.assertEqual(result, {"show_start_catalog": False})
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.get_collective_quiz_settings("valid")
                        self.assertEqual(raised.exception.status_code, 403)
                        with self.assertRaises(HTTPException) as raised:
                            index.update_collective_quiz_settings(
                                index.CollectiveQuizSettingsReq(), "valid")
                        self.assertEqual(raised.exception.status_code, 403)

    def test_update_settings_upserts_and_audits(self):
        for value in [True, False]:
            with self.subTest(value=value):
                cursor = FakeCursor()
                conn = FakeConn(cursor)
                with patch("api.index.verify_actor", return_value=OWNER), \
                        pooled(conn), patch("api.index.write_audit_log") as audit:
                    result = index.update_collective_quiz_settings(
                        index.CollectiveQuizSettingsReq(show_start_catalog=value),
                        "valid")
                self.assertEqual(result, {"show_start_catalog": value})
                self.assertIn("ON CONFLICT (id) DO UPDATE", cursor.queries[0])
                self.assertEqual(cursor.statements[0][1], (value,))
                self.assertEqual(conn.commits, 1)
                audit.assert_called_once()

    def test_settings_model_coercion(self):
        good = [(True, True), (False, False), (0, False), (1, True),
                ("true", True), ("false", False), ("yes", True), ("no", False),
                ("on", True), ("off", False), ("TRUE", True)]
        for raw, expected in good:
            with self.subTest(raw=raw):
                req = index.CollectiveQuizSettingsReq(show_start_catalog=raw)
                self.assertEqual(req.show_start_catalog, expected)
        self.assertTrue(index.CollectiveQuizSettingsReq().show_start_catalog)
        for bad in ["", None, [], 2, "banana"]:
            with self.subTest(raw=bad):
                with self.assertRaises(ValidationError):
                    index.CollectiveQuizSettingsReq(show_start_catalog=bad)


# --------------------------------------------------------------------------
# Diagnostics + health
# --------------------------------------------------------------------------
class DiagnosticsAuthShapeTests(unittest.IsolatedAsyncioTestCase):
    INFO = {"app_url": "https://example.com", "environment": "Render",
            "python_version": "3.12.3", "uptime_seconds": 42}

    def test_get_diagnostics_auth_matrix_and_shape(self):
        cases = [(OWNER, True),
                 (admin(200, can_view_diagnostics=True), True),
                 (admin(200, can_manage_admins=True), False),
                 (admin(200), False)]
        for actor, allowed in cases:
            with self.subTest(role=actor["role"], allowed=allowed):
                with patch("api.index.verify_actor", return_value=actor), \
                        patch("api.index._system_diagnostic_info",
                              return_value=dict(self.INFO)), \
                        patch("api.index._read_recent_diagnostic_runs",
                              return_value=[{"id": 1}]) as history:
                    if allowed:
                        result = index.get_system_diagnostics(None, "valid")
                        self.assertEqual(result, {"system_info": self.INFO,
                                                  "history": [{"id": 1}]})
                        history.assert_called_once()
                    else:
                        with self.assertRaises(HTTPException) as raised:
                            index.get_system_diagnostics(None, "valid")
                        self.assertEqual(raised.exception.status_code, 403)
                        history.assert_not_called()

    async def test_run_diagnostics_shape_and_persistence(self):
        cursor = FakeCursor(fetchone_results=[
            (7, datetime(2026, 1, 2, tzinfo=timezone.utc))])
        conn = FakeConn(cursor)
        checks_db = {"name": "db", "status": "passed", "message": "ok"}
        checks_tg = [{"name": "tg", "status": "passed", "message": "ok"},
                     {"name": "webhook", "status": "warning", "message": "hmm"}]
        with patch("api.index.verify_actor",
                   return_value=admin(200, can_view_diagnostics=True)), \
                patch("api.index.get_base_url", return_value="https://example.com"), \
                patch.object(index, "BOT_TOKEN", "token"), \
                patch.object(index, "DATABASE_URL", "postgres://db"), \
                patch("api.index._run_database_diagnostic", return_value=checks_db), \
                patch("api.index._run_telegram_diagnostics",
                      new=AsyncMock(return_value=checks_tg)) as tg, \
                patch("api.index._system_diagnostic_info",
                      return_value=dict(self.INFO)), \
                patch("api.index._read_recent_diagnostic_runs", return_value=[]), \
                pooled(conn):
            result = await index.run_system_diagnostics(None, "valid")
        tg.assert_awaited_once_with("https://example.com/api/webhook")
        self.assertEqual(result["system_info"], self.INFO)
        run = result["run"]
        self.assertEqual(run["id"], 7)
        self.assertEqual(run["status"], "warning")  # warning beats passed
        self.assertEqual(len(run["checks"]), 5)     # config+db+tg+webhook+url
        self.assertTrue(all(set(c) == {"name", "status", "message"}
                            for c in run["checks"]))
        self.assertEqual(conn.commits, 1)
        insert = [p for q, p in cursor.statements
                   if "INSERT INTO system_diagnostic_runs" in q][0]
        self.assertEqual(insert[0], 200)            # actor_id persisted
        self.assertEqual(insert[1], "warning")
        self.assertEqual(json.loads(insert[2]), run["checks"])
        self.assertTrue(any("90 days" in q for q in cursor.queries))

    async def test_run_diagnostics_missing_config_and_http_url(self):
        cursor = FakeCursor(fetchone_results=[(8, None)])
        with patch("api.index.verify_actor", return_value=OWNER), \
                patch("api.index.get_base_url", return_value="http://localhost"), \
                patch.object(index, "BOT_TOKEN", ""), \
                patch.object(index, "DATABASE_URL", ""), \
                patch("api.index._run_database_diagnostic",
                      return_value={"name": "db", "status": "failed", "message": "x"}), \
                patch("api.index._run_telegram_diagnostics",
                      new=AsyncMock(return_value=[])), \
                patch("api.index._system_diagnostic_info",
                      return_value=dict(self.INFO)), \
                patch("api.index._read_recent_diagnostic_runs", return_value=[]), \
                pooled(FakeConn(cursor)):
            result = await index.run_system_diagnostics(None, "valid")
        self.assertEqual(result["run"]["status"], "failed")
        statuses = [c["status"] for c in result["run"]["checks"]]
        self.assertEqual(statuses[0], "failed")     # missing BOT_TOKEN/DB
        self.assertEqual(statuses[-1], "warning")   # non-https app url
        self.assertIsNone(result["run"]["created_at"])

    async def test_run_diagnostics_auth(self):
        with patch("api.index.verify_actor",
                   return_value=admin(200, can_manage_admins=True)), \
                patch("api.index._run_database_diagnostic") as db_check:
            with self.assertRaises(HTTPException) as raised:
                await index.run_system_diagnostics(None, "valid")
        self.assertEqual(raised.exception.status_code, 403)
        db_check.assert_not_called()

    def test_diagnostic_status_matrix(self):
        cases = [([], "passed"), ([{"status": "passed"}], "passed"),
                 ([{"status": "warning"}, {"status": "passed"}], "warning"),
                 ([{"status": "failed"}, {"status": "warning"}], "failed"),
                 ([{"status": "passed"}, {"status": "failed"}], "failed")]
        for checks, expected in cases:
            with self.subTest(checks=checks):
                self.assertEqual(index._diagnostic_status(checks), expected)

    def test_database_diagnostic_success_and_failure_no_leak(self):
        cursor = FakeCursor(fetchone_results=[("quizdb", "16.1")])
        with pooled(FakeConn(cursor)):
            check = index._run_database_diagnostic()
        self.assertEqual(check["status"], "passed")
        self.assertIn("quizdb", check["message"])
        self.assertIn("16.1", check["message"])
        with patch("api.index.PooledConn",
                   side_effect=RuntimeError("password=hunter2 host=secret")):
            with self.assertLogs("api.index", level="ERROR"):
                check = index._run_database_diagnostic()
        self.assertEqual(check["status"], "failed")
        self.assertNotIn("hunter2", check["message"])
        self.assertNotIn("secret", check["message"])

    def test_system_info_environment_matrix(self):
        cases = [({}, "غير محدد"),
                 ({"WEBSITE_SITE_NAME": "site"}, "Azure App Service"),
                 ({"RENDER_EXTERNAL_URL": "https://r"}, "Render"),
                 ({"WEBSITE_SITE_NAME": "s", "RENDER_EXTERNAL_URL": "https://r"},
                  "Azure App Service")]
        for env, expected in cases:
            with self.subTest(env=env):
                with patch.dict(os.environ, env, clear=True), \
                        patch("api.index.get_base_url",
                              return_value="https://example.com"):
                    info = index._system_diagnostic_info(None)
                self.assertEqual(info["environment"], expected)
                self.assertEqual(info["app_url"], "https://example.com")
                self.assertRegex(info["python_version"], r"^\d+\.\d+\.\d+$")
                self.assertGreaterEqual(info["uptime_seconds"], 0)

    def test_recent_runs_parsing_matrix(self):
        when = datetime(2026, 1, 2, tzinfo=timezone.utc)
        rows = [(4, "passed", [{"name": "x"}], when),
                (3, "failed", '[{"name": "y"}]', None),
                (2, "warning", None, None),
                (1, "passed", "", None)]
        cursor = FakeCursor(fetchall_rows=rows)
        with pooled(FakeConn(cursor)):
            runs = index._read_recent_diagnostic_runs(limit=4)
        self.assertEqual(cursor.statements[0][1], (4,))
        self.assertEqual(runs[0]["checks"], [{"name": "x"}])
        self.assertEqual(runs[0]["created_at"], when.isoformat())
        self.assertEqual(runs[1]["checks"], [{"name": "y"}])
        self.assertEqual(runs[2]["checks"], [])
        self.assertEqual(runs[3]["checks"], [])


class TelegramDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def _bot_app(self, username="quizbot", webhook_url="https://example.com/api/webhook",
                 last_error=None, pending=0, fail_me=False, fail_webhook=False):
        class Bot:
            async def get_me(self):
                if fail_me:
                    raise RuntimeError("unauthorized")
                return SimpleNamespace(username=username)

            async def get_webhook_info(self):
                if fail_webhook:
                    raise RuntimeError("network")
                return SimpleNamespace(url=webhook_url,
                                       last_error_message=last_error,
                                       pending_update_count=pending)

        class App:
            bot = Bot()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        return App()

    async def test_telegram_diagnostics_matrix(self):
        url = "https://example.com/api/webhook"
        cases = [
            ("all good", {}, ["passed", "passed"]),
            ("webhook mismatch", {"webhook_url": "https://other.example.com/api/webhook"},
             ["passed", "warning"]),
            ("webhook empty", {"webhook_url": ""}, ["passed", "warning"]),
            ("delivery error", {"last_error": "timeout"}, ["passed", "warning"]),
            ("pending updates", {"pending": 5}, ["passed", "passed"]),
            ("no username", {"username": ""}, ["passed", "passed"]),
            ("webhook check crashes", {"fail_webhook": True}, ["passed", "failed"]),
            ("get_me crashes", {"fail_me": True}, ["failed", "warning"]),
        ]
        for name, kwargs, statuses in cases:
            with self.subTest(name=name):
                with patch.object(index, "BOT_TOKEN", "token"), \
                        patch("api.index.build_bot_app",
                              return_value=self._bot_app(**kwargs)):
                    checks = await index._run_telegram_diagnostics(url)
                self.assertEqual([c["status"] for c in checks], statuses)
        with patch.object(index, "BOT_TOKEN", "token"), \
                patch("api.index.build_bot_app",
                      return_value=self._bot_app(pending=5)):
            checks = await index._run_telegram_diagnostics(url)
        self.assertIn("@quizbot", checks[0]["message"])
        self.assertIn("5", checks[1]["message"])
        # Trailing slash difference still counts as matching.
        with patch.object(index, "BOT_TOKEN", "token"), \
                patch("api.index.build_bot_app", return_value=self._bot_app()):
            checks = await index._run_telegram_diagnostics(url + "/")
        self.assertEqual(checks[1]["status"], "passed")

    async def test_telegram_diagnostics_missing_token(self):
        with patch.object(index, "BOT_TOKEN", ""), \
                patch("api.index.build_bot_app") as build:
            checks = await index._run_telegram_diagnostics("https://e.com/api/webhook")
        self.assertEqual([c["status"] for c in checks], ["failed", "warning"])
        build.assert_not_called()


class HealthTests(unittest.TestCase):
    def test_resolve_target_url_matrix(self):
        cases = [
            ({}, ""),
            ({"APP_BASE_URL": "https://example.com"}, "https://example.com/health"),
            ({"APP_BASE_URL": "example.com/"}, "https://example.com/health"),
            ({"APP_BASE_URL": "https://example.com/app/"}, "https://example.com/app/health"),
            ({"APP_BASE_URL": "http://example.com"}, ""),          # https only
            ({"APP_BASE_URL": "https://user:pw@example.com"}, ""),  # credentials
            ({"APP_BASE_URL": "https://example.com?x=1"}, ""),
            ({"APP_BASE_URL": "https://example.com#frag"}, ""),
            ({"APP_BASE_URL": "https://example.com:bad"}, ""),
            ({"WEBSITE_HOSTNAME": "site.azurewebsites.net"},
             "https://site.azurewebsites.net/health"),
            ({"APP_BASE_URL": "  ", "RENDER_EXTERNAL_URL": "https://r.onrender.com"},
             "https://r.onrender.com/health"),
            ({"VERCEL_URL": "proj.vercel.app"}, "https://proj.vercel.app/health"),
            ({"APP_BASE_URL": "https://a.example.com",
              "RENDER_EXTERNAL_URL": "https://r.example.com"},
             "https://a.example.com/health"),  # APP_BASE_URL wins
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(
                        health_module._resolve_target_url(None), expected)

    def test_health_and_cron_config_shape(self):
        with patch.dict(os.environ, {"APP_BASE_URL": "https://example.com"},
                        clear=True):
            health = health_module.health_check(None)
            cron = health_module.cron_config(None)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["service"], "quizbot")
        self.assertGreaterEqual(health["uptime_sec"], 0)
        self.assertEqual(health["keepalive_url"], "https://example.com/health")
        self.assertEqual(cron["method"], "GET")
        self.assertEqual(cron["host"], "example.com")
        self.assertEqual(cron["recommended_interval_minutes"], 10)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(health_module.health_check(None)["keepalive_url"])
            cron = health_module.cron_config(None)
        self.assertIsNone(cron["url"])
        self.assertIsNone(cron["host"])
        self.assertIn("APP_BASE_URL", cron["note"])

    def test_health_endpoints_via_http(self):
        client = TestClient(index.app, raise_server_exceptions=False)
        for path in ["/health", "/api/health"]:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "ok")
                # Small payload: gzip middleware leaves it alone.
                self.assertIsNone(response.headers.get("content-encoding"))
        for path in ["/health/cron-config", "/api/health/cron-config"]:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["method"], "GET")
        self.assertEqual(client.get("/definitely-not-a-route").status_code, 404)


# --------------------------------------------------------------------------
# DB layer: pool construction, PooledConn, timeouts (pooler regression)
# --------------------------------------------------------------------------
class GetPoolTests(unittest.TestCase):
    def setUp(self):
        self._saved_pool = index.db_pool
        index.db_pool = None

    def tearDown(self):
        index.db_pool = self._saved_pool

    def test_pool_kwargs_have_no_startup_options(self):
        # Regression (2026-12-14 lockout): libpq options="-c ..." is rejected
        # by the Neon/PgBouncer pooler; timeouts must go through SET instead.
        with patch.object(index, "DATABASE_URL",
                          "postgresql://u:p@host/db?sslmode=require"
                          "&channel_binding=require"), \
                patch.object(index.pool, "ThreadedConnectionPool",
                             return_value=MagicMock()) as factory:
            index.get_pool()
        kwargs = factory.call_args.kwargs
        self.assertNotIn("options", kwargs)
        self.assertEqual(kwargs["minconn"], 1)
        self.assertEqual(kwargs["maxconn"], 8)  # small: free-tier limits
        self.assertEqual(kwargs["sslmode"], "require")
        self.assertEqual(kwargs["connect_timeout"], 10)
        self.assertEqual(kwargs["keepalives"], 1)
        self.assertNotIn("channel_binding", kwargs["dsn"])
        # The word options= may appear in the warning comment; what matters
        # is the factory call above, plus no libpq -c startup string anywhere.
        self.assertNotIn('"-c statement_timeout',
                         pathlib.Path("api/index.py").read_text())

    def test_pool_is_cached_singleton(self):
        with patch.object(index, "DATABASE_URL", "postgresql://u:p@host/db"), \
                patch.object(index.pool, "ThreadedConnectionPool",
                             return_value=MagicMock()) as factory:
            first = index.get_pool()
            second = index.get_pool()
        self.assertIs(first, second)
        factory.assert_called_once()

    def test_missing_database_url_is_500(self):
        with patch.object(index, "DATABASE_URL", ""):
            with self.assertRaises(HTTPException) as raised:
                index.get_pool()
        self.assertEqual(raised.exception.status_code, 500)
        self.assertIn("DATABASE_URL", raised.exception.detail)

    def test_clean_db_url_matrix(self):
        cases = [("postgres://h/db?channel_binding=require", "postgres://h/db"),
                 ("postgres://h/db?sslmode=require&channel_binding=require",
                  "postgres://h/db?sslmode=require"),
                 ("postgres://h/db", "postgres://h/db"),
                 ("postgres://h/db?sslmode=require", "postgres://h/db?sslmode=require")]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(index._clean_db_url(raw), expected)

    def test_clean_db_url_channel_binding_first_param(self):
        # Removing a leading channel_binding param keeps the "?" and the
        # remaining params intact.
        self.assertEqual(
            index._clean_db_url(
                "postgres://h/db?channel_binding=require&sslmode=require"),
            "postgres://h/db?sslmode=require")


class _PoolCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.conn.queries.append(query)
        if self.conn.fail_set and query.startswith("SET"):
            raise psycopg2.OperationalError("SET refused by pooler")
        if self.conn.fail_ping and query == "SELECT 1":
            raise psycopg2.OperationalError("stale connection")


class _PoolConn:
    def __init__(self, fail_ping=False, fail_set=False, closed=0,
                 status=TRANSACTION_STATUS_IDLE):
        self.fail_ping = fail_ping
        self.fail_set = fail_set
        self.closed = closed
        self.status = status
        self.autocommit = False
        self.queries = []
        self.rollbacks = 0

    def cursor(self):
        return _PoolCursor(self)

    def rollback(self):
        self.rollbacks += 1

    def get_transaction_status(self):
        return self.status


class _FakePool:
    def __init__(self, conns=()):
        self.conns = list(conns)
        self.put = []

    def getconn(self):
        if not self.conns:
            raise psycopg2.pool.PoolError("connection pool exhausted")
        return self.conns.pop(0)

    def putconn(self, conn, close=False):
        self.put.append((conn, close))


class PooledConnTests(unittest.TestCase):
    def setUp(self):
        index._conn_last_used.clear()
        index._conn_timeouts_applied.clear()

    def tearDown(self):
        index._conn_last_used.clear()
        index._conn_timeouts_applied.clear()

    def test_set_timeouts_once_and_idle_revalidation(self):
        conn = _PoolConn()
        pool = _FakePool([conn, conn, conn])
        with patch("api.index.get_pool", return_value=pool):
            with index.PooledConn() as got:
                self.assertIs(got, conn)
                self.assertFalse(conn.autocommit)
            self.assertEqual(conn.queries, [
                "SELECT 1",
                "SET statement_timeout = 60000; "
                "SET lock_timeout = 10000; "
                "SET idle_in_transaction_session_timeout = 60000",
            ])
            conn.queries.clear()
            with index.PooledConn(readonly=True):
                self.assertTrue(conn.autocommit)
            self.assertEqual(conn.queries, [])        # fresh: no ping, no SET
            self.assertFalse(conn.autocommit)         # restored on exit
            # Idle past the validation window: ping again, still no SET.
            index._conn_last_used[id(conn)] = (time.monotonic() - 3600, conn)
            with index.PooledConn():
                pass
            self.assertEqual(conn.queries, ["SELECT 1"])
        self.assertEqual([close for _, close in pool.put], [False, False, False])

    def test_rollback_on_exception_and_open_transaction(self):
        conn = _PoolConn()
        pool = _FakePool([conn])
        with patch("api.index.get_pool", return_value=pool):
            with self.assertRaises(ValueError):
                with index.PooledConn():
                    raise ValueError("boom")
        self.assertEqual(conn.rollbacks, 1)
        busy = _PoolConn(status=TRANSACTION_STATUS_INTRANS)
        with patch("api.index.get_pool", return_value=_FakePool([busy])):
            with index.PooledConn():
                pass
        self.assertEqual(busy.rollbacks, 1)  # non-idle returned conn rolled back

    def test_closed_connection_discarded_and_retried(self):
        closed, healthy = _PoolConn(closed=1), _PoolConn()
        pool = _FakePool([closed, healthy])
        with patch("api.index.get_pool", return_value=pool):
            with index.PooledConn() as got:
                self.assertIs(got, healthy)
        self.assertIn((closed, True), pool.put)
        pool = _FakePool([_PoolConn(closed=1), _PoolConn(closed=1)])
        with patch("api.index.get_pool", return_value=pool):
            with self.assertRaises(HTTPException) as raised:
                index.PooledConn().__enter__()
        self.assertEqual(raised.exception.status_code, 503)

    def test_pool_wait_then_success_and_bounded_exhaustion(self):
        class FlakyPool(_FakePool):
            def __init__(self, conn):
                super().__init__([conn])
                self.attempts = 0

            def getconn(self):
                self.attempts += 1
                if self.attempts < 3:
                    raise psycopg2.pool.PoolError("busy")
                return super().getconn()

        flaky = FlakyPool(_PoolConn())
        with patch("api.index.get_pool", return_value=flaky), \
                patch.object(index, "_POOL_WAIT_SECONDS", 2.0):
            with index.PooledConn():
                pass
        self.assertEqual(flaky.attempts, 3)
        started = time.monotonic()
        with patch("api.index.get_pool", return_value=_FakePool()), \
                patch.object(index, "_POOL_WAIT_SECONDS", 0.2):
            with self.assertRaises(HTTPException) as raised:
                index.PooledConn().__enter__()
        elapsed = time.monotonic() - started
        self.assertEqual(raised.exception.status_code, 503)
        self.assertGreaterEqual(elapsed, 0.15)   # actually waited
        self.assertLess(elapsed, 2.0)            # but bounded

    def test_pool_init_failure_maps_to_503_http_passthrough(self):
        with patch("api.index.get_pool",
                   side_effect=psycopg2.OperationalError("down")):
            with self.assertLogs("api.index", level="ERROR"):
                with self.assertRaises(HTTPException) as raised:
                    index.PooledConn().__enter__()
        self.assertEqual(raised.exception.status_code, 503)
        with patch("api.index.get_pool",
                   side_effect=HTTPException(500, "no DATABASE_URL")):
            with self.assertRaises(HTTPException) as raised:
                index.PooledConn().__enter__()
        self.assertEqual(raised.exception.status_code, 500)

    def test_set_failure_is_nonfatal(self):
        conn = _PoolConn(fail_set=True)
        with patch("api.index.get_pool", return_value=_FakePool([conn])):
            with self.assertLogs("api.index", level="WARNING"):
                with index.PooledConn() as got:
                    self.assertIs(got, conn)  # checkout still succeeds

    @unittest.expectedFailure
    def test_bug_set_failure_leaves_autocommit_on_and_never_retries(self):
        # BUG: when SET fails, autocommit is left True (restore is skipped)
        # and the conn is marked "timeouts applied" before SET runs, so the
        # timeouts are never retried on later checkouts of this connection.
        conn = _PoolConn(fail_set=True)
        pool = _FakePool([conn, conn])
        with patch("api.index.get_pool", return_value=pool):
            with self.assertLogs("api.index", level="WARNING"):
                with index.PooledConn():
                    pass
            self.assertFalse(conn.autocommit)
            conn.fail_set = False
            conn.queries.clear()
            with index.PooledConn():
                pass
            self.assertTrue(any(q.startswith("SET") for q in conn.queries))


# --------------------------------------------------------------------------
# Startup: schema fast path, background init, cleanup
# --------------------------------------------------------------------------
class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._was_initialized = index._db_initialized
        index._db_initialized = False

    def tearDown(self):
        index._db_initialized = self._was_initialized

    def test_schema_is_current_matrix(self):
        cases = [((index._SCHEMA_VERSION,), True), (("old-version",), False),
                 (None, False), (("",), False)]
        for row, expected in cases:
            with self.subTest(row=row):
                cursor = FakeCursor(fetchone_results=[row])
                with pooled(FakeConn(cursor)):
                    self.assertEqual(index._schema_is_current(), expected)
                self.assertIn("schema_version", cursor.queries[0])
        with patch("api.index.PooledConn", side_effect=RuntimeError("down")):
            self.assertFalse(index._schema_is_current())  # fall back to DDL

    def test_init_db_fast_path_and_already_initialized(self):
        with patch.object(index, "_schema_is_current", return_value=True), \
                patch("api.index.PooledConn") as pooled_mock:
            index.init_db()
        pooled_mock.assert_not_called()
        self.assertTrue(index._db_initialized)
        # Second call is a no-op even if schema check would fail.
        with patch.object(index, "_schema_is_current",
                          side_effect=AssertionError("must not run")):
            index.init_db()

    def test_init_db_full_ddl_writes_schema_version_once(self):
        cursor = FakeCursor()
        conn = FakeConn(cursor)
        with patch.object(index, "_schema_is_current", return_value=False), \
                pooled(conn):
            index.init_db()
        self.assertTrue(index._db_initialized)
        self.assertEqual(conn.commits, 1)
        self.assertGreater(len(cursor.statements), 100)  # full DDL pass
        last_query, last_params = cursor.statements[-1]
        self.assertIn("INSERT INTO config", last_query)
        self.assertEqual(last_params, (index._SCHEMA_VERSION,))
        creates = [q for q in cursor.queries if "CREATE TABLE IF NOT EXISTS" in q]
        self.assertGreaterEqual(len(creates), 10)

    def test_init_db_failure_leaves_uninitialized_and_lock_released(self):
        with patch.object(index, "_schema_is_current", return_value=False), \
                patch("api.index.PooledConn",
                      side_effect=RuntimeError("db waking")):
            with self.assertRaises(RuntimeError):
                index.init_db()
        self.assertFalse(index._db_initialized)
        # Lock was released: a retry can proceed (and succeed via fast path).
        with patch.object(index, "_schema_is_current", return_value=True):
            index.init_db()
        self.assertTrue(index._db_initialized)

    def test_init_db_nonblocking_and_wait_bounded(self):
        index._db_init_lock.acquire()
        try:
            started = time.monotonic()
            index.init_db(blocking=False)  # another thread initializing
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertFalse(index._db_initialized)
            started = time.monotonic()
            index._wait_for_db_init(timeout=0.2)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 1.5)
        finally:
            index._db_init_lock.release()
        # No init running: wait returns immediately, no DDL on hot path.
        started = time.monotonic()
        index._wait_for_db_init(timeout=5)
        self.assertLess(time.monotonic() - started, 0.5)
        index._db_initialized = True
        index._wait_for_db_init(timeout=5)  # initialized: immediate

    async def test_startup_background_retries_with_capped_backoff(self):
        attempts = {"n": 0}
        delays = []

        def flaky_init():
            attempts["n"] += 1
            if attempts["n"] <= 6:
                raise RuntimeError("db waking")

        async def fake_sleep(delay):
            delays.append(delay)

        with patch.object(index, "init_db", flaky_init), \
                patch.object(index, "cleanup_old_logs", lambda: None), \
                patch.object(index, "_recover_orphaned_jobs", AsyncMock()), \
                patch.object(index.asyncio, "sleep", fake_sleep):
            with self.assertLogs("api.index", level="ERROR"):
                await index._startup_background()
        self.assertEqual(attempts["n"], 7)
        self.assertEqual(delays, [2, 4, 8, 16, 30, 30])  # capped at 30s

    async def test_startup_background_cleanup_and_recovery_failures_swallowed(self):
        def boom():
            raise RuntimeError("cleanup failed")

        with patch.object(index, "init_db", lambda: None), \
                patch.object(index, "cleanup_old_logs", boom), \
                patch.object(index, "_recover_orphaned_jobs",
                             AsyncMock(side_effect=RuntimeError("recover failed"))):
            with self.assertLogs("api.index", level="ERROR"):
                await index._startup_background()  # must not raise

    async def test_lifespan_worker_lifecycle(self):
        started = asyncio.Event()

        async def fake_worker():
            started.set()
            await asyncio.sleep(3600)

        async def fake_startup():
            return None

        with patch.object(index, "_startup_background", fake_startup), \
                patch.object(index, "_collective_quiz_timeout_worker", fake_worker), \
                patch.object(index, "BOT_TOKEN", "token"):
            async with index._lifespan(index.app):
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertIsNotNone(index._collective_quiz_timeout_worker_task)
            self.assertIsNone(index._collective_quiz_timeout_worker_task)
        # No token: no worker task is created.
        with patch.object(index, "_startup_background", fake_startup), \
                patch.object(index, "BOT_TOKEN", ""):
            async with index._lifespan(index.app):
                self.assertIsNone(index._collective_quiz_timeout_worker_task)

    def test_cleanup_old_logs_throttle_force_and_cutoff(self):
        saved = index._cleanup_last_run
        try:
            index._cleanup_last_run = time.monotonic()
            with patch("api.index.PooledConn") as pooled_mock:
                index.cleanup_old_logs()  # throttled: ran recently
            pooled_mock.assert_not_called()
            cursor = FakeCursor()
            conn = FakeConn(cursor)
            before = datetime.now(timezone.utc)
            with pooled(conn):
                index.cleanup_old_logs(force=True)
            self.assertEqual(conn.commits, 1)
            self.assertEqual(len(cursor.statements), 2)
            cutoff = cursor.statements[0][1][0]
            self.assertLess(abs((before - timedelta(days=14)) - cutoff),
                            timedelta(minutes=1))
            statuses = cursor.statements[1][1][1]
            self.assertEqual(set(statuses), set(index._TERMINAL_PUBLISH_STATUSES))
            self.assertNotIn("running", statuses)
        finally:
            index._cleanup_last_run = saved


# --------------------------------------------------------------------------
# Home page gzip / ETag
# --------------------------------------------------------------------------
class GzipEtagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = index._load_home_page()
        cls.html = pathlib.Path("public/index.html").read_bytes()

    def _serve(self, headers):
        return index.serve_home(SimpleNamespace(headers=headers))

    def test_home_entry_precompressed_with_strong_etag(self):
        self.assertEqual(self.entry["raw"], self.html)
        self.assertEqual(gzip.decompress(self.entry["gzip"]), self.html)
        self.assertLess(len(self.entry["gzip"]), len(self.html) // 3)
        expected = '"' + hashlib.sha256(self.html).hexdigest()[:24] + '"'
        self.assertEqual(self.entry["etag"], expected)
        # Cached: repeated loads hit the cache (same object, no re-read).
        self.assertIs(index._load_home_page(), index._load_home_page())
        self.assertEqual(index._load_home_page()["etag"], self.entry["etag"])

    def test_serve_home_encoding_matrix(self):
        cases = [({}, None, self.html),
                 ({"accept-encoding": "gzip"}, "gzip", self.entry["gzip"]),
                 ({"accept-encoding": "br, gzip"}, "gzip", self.entry["gzip"]),
                 ({"accept-encoding": "identity"}, None, self.html),
                 ({"accept-encoding": "br"}, None, self.html)]
        for headers, encoding, body in cases:
            with self.subTest(headers=headers):
                response = self._serve(headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get("content-encoding"), encoding)
                self.assertTrue(response.body == body, 'body mismatch')
                self.assertEqual(response.headers["etag"], self.entry["etag"])
                self.assertEqual(response.headers["cache-control"], "no-cache")
                self.assertEqual(response.headers["vary"], "Accept-Encoding")
        response = index.serve_home(None)
        self.assertTrue(response.body == self.html, 'body mismatch')

    def test_if_none_match_304(self):
        for headers in [{"if-none-match": self.entry["etag"]},
                        {"if-none-match": self.entry["etag"],
                         "accept-encoding": "gzip"}]:
            with self.subTest(headers=headers):
                response = self._serve(headers)
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.body, b"")
                self.assertEqual(response.headers["etag"], self.entry["etag"])
                self.assertEqual(response.headers["cache-control"], "no-cache")
        response = self._serve({"if-none-match": '"stale-etag"'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.body == self.html, 'body mismatch')

    @unittest.expectedFailure
    def test_bug_gzip_q0_and_substring_matching(self):
        # BUG: "gzip" substring check ignores q-values and token boundaries:
        # "gzip;q=0" (explicit refusal) and "xgzip" both get gzip, while
        # "GZIP" (case-insensitive per RFC) does not.
        refused = self._serve({"accept-encoding": "gzip;q=0"})
        self.assertIsNone(refused.headers.get("content-encoding"))
        substring = self._serve({"accept-encoding": "xgzip"})
        self.assertIsNone(substring.headers.get("content-encoding"))
        upper = self._serve({"accept-encoding": "GZIP"})
        self.assertEqual(upper.headers.get("content-encoding"), "gzip")

    @unittest.expectedFailure
    def test_bug_if_none_match_weak_list_and_star(self):
        # BUG: only exact strong ETag matches; RFC weak comparison, tag
        # lists and "*" all return 200 with the full ~360KB body.
        for value in ["W/" + self.entry["etag"],
                      '"other", ' + self.entry["etag"], "*"]:
            with self.subTest(value=value):
                self.assertEqual(
                    self._serve({"if-none-match": value}).status_code, 304)

    def test_home_via_http_and_gzip_middleware(self):
        names = [m.cls.__name__ for m in index.app.user_middleware]
        self.assertIn("GZipMiddleware", names)
        client = TestClient(index.app, raise_server_exceptions=False)
        response = client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertTrue(response.content == self.html)  # httpx decompresses
        etag = response.headers["etag"]
        again = client.get("/", headers={"If-None-Match": etag})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b"")
        self.assertIn("Server-Timing", response.headers)


if __name__ == "__main__":
    unittest.main()
