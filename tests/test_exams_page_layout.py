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

    def test_pane_lens_matches_active_tab_on_open_and_slider_is_bottom(self):
        # Lens CSS default sits left (over "saved" in RTL); it stays
        # invisible until JS matches it to the active pane, instantly
        # (no slide/jump) whenever the page opens or returns.
        self.assertIn("#examPaneLens { opacity: 0; }", HTML)
        self.assertIn("#examPaneLens.is-positioned { opacity: 1; }", HTML)
        self.assertIn("function positionExamPaneLens(animate = true)", HTML)
        self.assertIn("positionExamPaneLens(false)", HTML)
        self.assertIn('switchExamPane("exams", null, false)', HTML)
        # Visitor/student slider is a fixed bottom bar with safe-area
        # clearance and content padding so nothing is hidden under it;
        # admin keeps it in flow (single page, own dock below).
        self.assertIn("body.exam-pane-bottom #examPaneSlider", HTML)
        self.assertIn("position: fixed", HTML.split(
            "body.exam-pane-bottom #examPaneSlider", 1)[1].split("}", 1)[0])
        self.assertIn("env(safe-area-inset-bottom)", HTML)
        self.assertIn("body.exam-pane-bottom #examListView", HTML)
        self.assertIn(
            'document.body.classList.toggle("exam-pane-bottom", isStudentActor())',
            HTML)

    def test_refresh_button_aligned_clear_of_intro_message(self):
        self.assertIn('class="exam-card-head"', HTML)
        self.assertIn("exam-refresh-btn", HTML)
        self.assertIn("#examStudentHint { margin-top:12px; }", HTML)
        self.assertIn(".exam-card-head h3 { flex:1; min-width:0;", HTML)

    def test_each_exam_is_inner_card_inside_chooser(self):
        self.assertIn("Each exam is an inner card inside the chooser card", HTML)
        item = HTML.split(".exam-list-item {", 1)[1].split("}", 1)[0]
        self.assertIn("border-radius:20px", item)
        self.assertIn("background:linear-gradient", item)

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
    def test_history_one_delete_button_all_or_selected_with_confirmation(self):
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("WHERE user_id = %s AND id = ANY(%s)", api)
        self.assertIn('"/api/exams/history/delete"', api)
        self.assertIn("openHistoryDeleteOptions", HTML)
        self.assertIn("حذف الكل", HTML)
        self.assertIn("تحديد محاولات", HTML)
        self.assertIn("حذف المحدد", HTML)
        self.assertIn("cancelHistoryDelete", HTML)
        self.assertNotIn("deleteHistoryAttempt", HTML)
        # Clean attempt card: score/percent/date/duration in a grid,
        # not one stacked run of text.
        self.assertIn("history-meta-grid", HTML)
        for label in ("الدرجة", "النسبة", "التاريخ", "الوقت المستغرق"):
            self.assertIn(f"<small>{label}</small>", HTML)


class SavedQuizTests(unittest.TestCase):
    def test_saved_questions_quiz_button_and_endpoint(self):
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("بدء اختبار على الأسئلة المحفوظة", HTML)
        self.assertIn("startSavedQuestionsQuiz", HTML)
        self.assertIn('"/api/saved-questions/attempt"', api)
        self.assertIn("savedQuizQuestionSeconds", HTML)

    def test_saved_order_search_questions_then_actions_and_time_setup(self):
        saved = HTML.split("async function loadSavedQuestions", 1)[1].split(
            "function showSavedQuizSetup", 1)[0]
        self.assertLess(saved.index('class="saved-search"'),
                        saved.index("visible.map"))
        self.assertLess(saved.index("visible.map"),
                        saved.index('class="saved-actions"'))
        self.assertIn("اختبر عليهم", saved)
        self.assertIn("تصدير PDF", saved)
        self.assertIn("function showSavedQuizSetup()", HTML)
        self.assertIn('id="savedQuizDurationMinutes"', HTML)
        self.assertIn('id="savedQuizQuestionSeconds"', HTML)
        api = (pathlib.Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
        self.assertIn("duration_minutes: int = 0", api)
        self.assertIn("expires_at = now + timedelta(minutes=duration_minutes)", api)


class VisitorModeTests(unittest.TestCase):
    def test_admin_visitor_toggle_defaults_to_admin(self):
        self.assertIn('id="visitorModeBtn"', HTML)
        self.assertIn("الدخول كزائر", HTML)
        self.assertIn("العودة إلى صفحة الإدارة", HTML)
        self.assertIn("let visitorMode = false;", HTML)
        self.assertIn("function toggleVisitorMode()", HTML)


class AdminPageOnlyTests(unittest.TestCase):
    def test_no_embedded_student_experience_on_admin_page(self):
        self.assertNotIn("تجربة الاختبار كمستخدم", HTML)
        self.assertNotIn("بدء / معاينة كمستخدم", HTML)
        self.assertIn('<div id="examStudentSection" style="display:none;">', HTML)
        self.assertIn(
            'studentSection.style.display = isStudentActor() ? "block" : "none";',
            HTML)
