import pathlib
import unittest

HTML = (pathlib.Path(__file__).resolve().parents[1] / "public" / "index.html").read_text(encoding="utf-8")


class ExamsPageLayoutTests(unittest.TestCase):
    def test_intro_merged_with_exam_list_and_professional_copy(self):
        # The intro card and the exam list live in one card.
        card = HTML.split('id="examListView"', 1)[1].split('id="examResumeSection"', 1)[0]
        self.assertIn('id="examStudentHeading"', card)
        self.assertIn('id="examStudentList"', card)
        self.assertIn("اختر اختبارًا لبدء التدريب. تُحفظ إجاباتك تلقائيًا", HTML)
        self.assertNotIn("اختر الاختبار المناسب وابدأ الحل مباشرة هنا", HTML)

    def test_glass_slider_panes_with_chevrons_on_saved_questions(self):
        self.assertIn('id="examPaneSlider"', HTML)
        self.assertIn("nav-bar exam-pane-slider", HTML)
        for pane in ("exams", "history", "saved"):
            self.assertIn(f'data-exam-pane="{pane}"', HTML)
        self.assertIn("switchExamPane", HTML)
        self.assertIn('id="i-chevron-down"', HTML)
        self.assertIn('id="i-bookmark"', HTML)
        self.assertIn("saved-question-chevron", HTML)
        self.assertNotIn("toggleCollapsibleSection", HTML)

    def test_setup_replaces_page_with_back_button(self):
        self.assertIn('id="examListView"', HTML)
        self.assertIn('listView.style.display = "none"', HTML)
        self.assertIn("function backFromExamSetup()", HTML)
        self.assertIn('onclick="backFromExamSetup()"', HTML)
        self.assertIn("رجوع", HTML)


if __name__ == "__main__":
    unittest.main()


class ExamCardAndStatesTests(unittest.TestCase):
    def test_student_card_name_and_count_only(self):
        student = HTML.split('const studentList = document.getElementById("examStudentList");', 1)[1].split("async function loadExams", 1)[0]
        self.assertIn("سؤال</span>", student)
        self.assertNotIn("examMetaChipsHtml(exam)", student)
        self.assertNotIn("بدون شرح", student)
        self.assertNotIn("محاولات غير محدودة", student)

    def test_paused_visible_hidden_not(self):
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn('_EXAM_STATUSES = ("draft", "published", "closed", "hidden")', api)
        self.assertIn("e.status IN ('published', 'closed')", api)
        self.assertIn("هذا الاختبار موقوف حاليًا.", api)
        self.assertIn("موقوف (ظاهر للمستخدم ولا يمكنه البدء)", HTML)
        self.assertIn("مخفي (لا يظهر للمستخدم)", HTML)
        self.assertIn("الاختبار موقوف", HTML)


class HistoryDeleteTests(unittest.TestCase):
    def test_delete_single_own_attempt_with_confirmation(self):
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("WHERE id = %s AND user_id = %s", api)
        self.assertIn("حذف من السجل", HTML)
        self.assertIn("deleteHistoryAttempt", HTML)
        self.assertIn("ستُحذف هذه المحاولة وحدها نهائيًا", HTML)


class SavedQuizTests(unittest.TestCase):
    def test_saved_questions_quiz_button_and_endpoint(self):
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("بدء اختبار على الأسئلة المحفوظة", HTML)
        self.assertIn("startSavedQuestionsQuiz", HTML)
        self.assertIn('"/api/saved-questions/attempt"', api)
        self.assertIn("savedQuizQuestionSeconds", HTML)


class VisitorModeTests(unittest.TestCase):
    def test_admin_visitor_toggle_defaults_to_admin(self):
        self.assertIn('id="visitorModeBtn"', HTML)
        self.assertIn("الدخول كزائر", HTML)
        self.assertIn("العودة إلى صفحة الإدارة", HTML)
        self.assertIn("let visitorMode = false;", HTML)
        self.assertIn("function toggleVisitorMode()", HTML)
