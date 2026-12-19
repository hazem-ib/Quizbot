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

    def test_history_and_saved_collapsed_by_default_with_chevrons(self):
        self.assertIn("let examHistoryOpen = false;", HTML)
        self.assertIn("let savedQuestionsOpen = false;", HTML)
        self.assertIn("toggleCollapsibleSection('history', this)", HTML)
        self.assertIn("toggleCollapsibleSection('saved', this)", HTML)
        self.assertIn('id="i-chevron-down"', HTML)
        self.assertIn('id="i-bookmark"', HTML)
        self.assertIn("#i-log", HTML)
        # Saved questions themselves carry a chevron too.
        self.assertIn("saved-question-chevron", HTML)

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
