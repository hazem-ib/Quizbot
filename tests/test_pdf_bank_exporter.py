import unittest

import pymupdf

from api.pdf_bank_exporter import build_bank_pdf_bytes


class PdfBankExporterTests(unittest.TestCase):
    def test_heading_and_following_question_stay_on_same_page_after_page_break(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [
                {
                    "question": "FIRSTMARK " * 250,
                    "options": ["A", "B"],
                    "correct_idx": 0,
                },
                {
                    "question": "SECONDMARK",
                    "options": ["A", "B"],
                    "correct_idx": 0,
                },
            ],
            settings={
                "custom_headings": [
                    {"text": "HEADINGMARK", "placement": "before_q_2"},
                ],
                "show_index": False,
                "cover_enabled": False,
            },
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            pages = [page.get_text() for page in document]

        matching_pages = [
            page_text
            for page_text in pages
            if "HEADINGMARK" in page_text and "SECONDMARK" in page_text
        ]
        self.assertEqual(len(matching_pages), 1)


if __name__ == "__main__":
    unittest.main()
