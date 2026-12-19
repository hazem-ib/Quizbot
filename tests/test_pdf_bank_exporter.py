import unittest

import pymupdf

from api.pdf_bank_exporter import _category_colors, build_bank_pdf_bytes


class PdfBankExporterTests(unittest.TestCase):
    def test_neutral_paper_theme_and_page_progress_are_rendered(self):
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
                    drawing["fill"], (243 / 255, 244 / 255, 242 / 255)
                ))
                for drawing in drawings
            ))
            self.assertTrue(any(
                abs(drawing["rect"].height - 3.0) < 0.001
                and abs(drawing["rect"].width - 363.28) < 0.1
                for drawing in drawings
            ))

    def test_case_questions_keep_regular_weight_without_case_only_stripes(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [
                {"question": "Case: A clinical question?", "options": ["A", "B"], "correct_idx": 0},
                {"question": "A regular question?", "options": ["A", "B"], "correct_idx": 0},
            ],
            settings={"show_index": False, "cover_enabled": False},
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            page = document[0]
            question_spans = [
                span
                for block in page.get_text("dict")["blocks"]
                for line in block.get("lines", [])
                for span in line.get("spans", [])
                if "question?" in span["text"].lower()
            ]
            self.assertEqual(len(question_spans), 2)
            self.assertTrue(all(not span["flags"] & 16 for span in question_spans))
            self.assertFalse(any(
                drawing["fill"] is not None
                and drawing["rect"].width < 6
                and drawing["rect"].height > 20
                for drawing in page.get_drawings()
            ))

    def test_answers_have_a_separate_color_from_darker_question_text(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [{
                "q_type": "written",
                "question": "Question prompt",
                "written_answer": "Reference answer",
            }],
            solved=True,
            settings={"show_index": False, "cover_enabled": False},
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            spans = [
                span
                for block in document[0].get_text("dict")["blocks"]
                for line in block.get("lines", [])
                for span in line.get("spans", [])
            ]
            question = next(span for span in spans if "Question prompt" in span["text"])
            answer = next(span for span in spans if "Reference answer" in span["text"])
            self.assertEqual(question["color"], 0x282C31)
            self.assertEqual(answer["color"], 0x2E626D)

    def test_category_colors_are_stable_distinct_and_readable(self):
        questions = [
            {"category": "Final 2020"},
            {"category": "Med 66"},
            {"category": "final 2020"},
        ]
        colors = _category_colors(questions)
        repeated = _category_colors(questions)

        self.assertEqual(colors["final 2020"], repeated["final 2020"])
        self.assertNotEqual(colors["final 2020"], colors["med 66"])
        self.assertEqual(len({colors[key][0] for key in colors}), 2)

        def luminance(rgb):
            channels = [
                value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                for value in rgb
            ]
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

        for background, foreground in colors.values():
            lighter, darker = sorted((luminance(background), luminance(foreground)), reverse=True)
            self.assertGreaterEqual((lighter + 0.05) / (darker + 0.05), 4.5)

    def test_category_badges_render_consistent_colors_for_each_category(self):
        pdf_bytes = build_bank_pdf_bytes(
            "Demo",
            [
                {"question": "First prompt", "options": ["A", "B"], "correct_idx": 0, "category": "Final"},
                {"question": "Second prompt", "options": ["A", "B"], "correct_idx": 0, "category": "Med"},
                {"question": "Third prompt", "options": ["A", "B"], "correct_idx": 0, "category": "Final"},
            ],
            settings={"show_index": False, "cover_enabled": False},
        )

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
            # Text is emitted grouped by colour for speed, so extraction
            # order is not reading order; compare per category instead.
            category_colors = {}
            for block in document[0].get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        if span["text"] in ("Final", "Med"):
                            category_colors.setdefault(span["text"], set()).add(span["color"])
            self.assertEqual(len(category_colors["Final"]), 1)
            self.assertEqual(len(category_colors["Med"]), 1)
            self.assertNotEqual(category_colors["Final"], category_colors["Med"])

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
