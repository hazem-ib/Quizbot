import unittest

import pymupdf

from api.pdf_bank_exporter import build_bank_pdf_bytes


class PdfBankExporterTests(unittest.TestCase):
    def test_warm_paper_theme_and_page_progress_are_rendered(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [{"question": "Question prompt", "options": ["A", "B"], "correct_idx": 0}],
            settings={"show_index": False, "cover_enabled": False},
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            page = document[0]
            drawings = page.get_drawings()
            self.assertIn("Question prompt", page.get_text())
            self.assertTrue(any(
                drawing["fill"] is not None
                and all(abs(actual - expected) < 0.001 for actual, expected in zip(
                    drawing["fill"], (250 / 255, 248 / 255, 243 / 255)
                ))
                for drawing in drawings
            ))
            self.assertTrue(any(
                abs(drawing["rect"].height - 3.0) < 0.001
                and abs(drawing["rect"].width - 363.28) < 0.1
                for drawing in drawings
            ))

    def test_enumeration_answer_text_is_preserved_as_one_unbroken_answer(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [{
                "q_type": "written",
                "question": "Enumerate branched-chain amino acids",
                "written_answer": "Valine, Leucine, Isoleucine",
            }],
            solved=True,
            settings={"show_index": False, "cover_enabled": False},
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            page = document[0]
            text = page.get_text()
            self.assertIn("Valine, Leucine, Isoleucine", text)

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
