import unittest
from unittest.mock import patch

from api.index import ExportPdfReq, _execute_pdf_export_job


class _FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        # The job-claim UPDATE ... RETURNING solved_sent, unsolved_sent
        # (per-file delivery state) must report one claimed row, neither
        # file sent yet.
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query, params=None):
        pass

    def fetchone(self):
        return (False, False)

    def fetchall(self):
        return self.rows


class _FakeConnection:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return _FakeCursor(self.rows)

    def commit(self):
        pass

    def rollback(self):
        pass


class _FakePooledConn:
    def __init__(self, rows, readonly=False):
        self.rows = rows

    def __enter__(self):
        return _FakeConnection(self.rows)

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class _FakeBot:
    def __init__(self):
        self.sent_documents = []

    async def send_document(self, **kwargs):
        self.sent_documents.append(kwargs["filename"])


class _FakeBotApplication:
    def __init__(self):
        self.bot = _FakeBot()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


class PdfExportJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_job_default_sends_one_solved_pdf_only(self):
        question_rows = [(11, "Question", "A", "B", "", "", None, 1, "", "mcq", "", "")]
        bot_app = _FakeBotApplication()
        progress_updates = []
        request = ExportPdfReq(
            bank_id=7,
            question_ids=[11],
            ordered_question_ids=[11],
        )

        with (
            patch("api.index.PooledConn", side_effect=lambda **kwargs: _FakePooledConn(question_rows, **kwargs)),
            patch("api.index._update_pdf_export_job", side_effect=lambda *args: progress_updates.append(args)),
            patch("api.index.build_bank_pdf_bytes", return_value=b"pdf"),
            patch("api.index.build_bot_app", return_value=bot_app),
            patch("api.index.write_audit_log"),
        ):
            await _execute_pdf_export_job(
                91,
                request,
                {"user_id": 123},
                {"name": "Sample Bank"},
            )

        self.assertEqual(bot_app.bot.sent_documents, ["Sample_Bank_Solved.pdf"])
        self.assertEqual(progress_updates[-1][1:4], ("completed", "completed", 100))
        self.assertNotIn("building_unsolved", [u[2] for u in progress_updates])

    async def test_job_explicit_opt_in_sends_unsolved_copy_too(self):
        question_rows = [(11, "Question", "A", "B", "", "", None, 1, "", "mcq", "", "")]
        bot_app = _FakeBotApplication()
        request = ExportPdfReq(bank_id=7, question_ids=[11],
                               ordered_question_ids=[11],
                               include_unsolved_copy=True)
        with (
            patch("api.index.PooledConn", side_effect=lambda **kw: _FakePooledConn(question_rows, **kw)),
            patch("api.index._update_pdf_export_job"),
            patch("api.index.build_bank_pdf_bytes", return_value=b"pdf"),
            patch("api.index.build_bot_app", return_value=bot_app),
            patch("api.index.write_audit_log"),
        ):
            await _execute_pdf_export_job(93, request, {"user_id": 123},
                                          {"name": "Sample Bank"})
        self.assertEqual(bot_app.bot.sent_documents,
                         ["Sample_Bank_Solved.pdf", "Sample_Bank_Unsolved.pdf"])

    async def test_job_records_failure_when_bank_is_empty(self):
        progress_updates = []
        request = ExportPdfReq(bank_id=7, question_ids=[11])

        with (
            patch("api.index.PooledConn", side_effect=lambda **kwargs: _FakePooledConn([], **kwargs)),
            patch("api.index._update_pdf_export_job", side_effect=lambda *args: progress_updates.append(args)),
            patch("api.index.build_bank_pdf_bytes") as build_pdf,
        ):
            await _execute_pdf_export_job(
                92,
                request,
                {"user_id": 123},
                {"name": "Sample Bank"},
            )

        self.assertEqual(progress_updates[-1][1], "failed")
        self.assertIn("البنك لا يحتوي على عناصر", progress_updates[-1][-1])
        build_pdf.assert_not_called()


if __name__ == "__main__":
    unittest.main()
