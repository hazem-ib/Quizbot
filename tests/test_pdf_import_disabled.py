import unittest
from unittest.mock import patch

from fastapi import HTTPException

from api.index import upload_pdf


class PdfImportDisabledTests(unittest.TestCase):
    def test_pdf_import_endpoint_reports_temporary_unavailability(self):
        with patch("api.index.verify_actor", return_value={"user_id": 123}):
            with self.assertRaises(HTTPException) as raised:
                upload_pdf(file=None, x_telegram_init_data="valid")

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("غير متاح حاليًا", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
