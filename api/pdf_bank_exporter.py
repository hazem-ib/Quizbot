import colorsys
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import pymupdf as fitz
import arabic_reshaper
from bidi.algorithm import get_display

_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
def _has_arabic(text: str) -> bool:
    return bool(_ARABIC_CHAR_RE.search(text or ""))


def _is_arabic_dominant(text: str) -> bool:
    if not text:
        return False
    ar_count = len(_ARABIC_CHAR_RE.findall(text))
    en_count = len(_LATIN_CHAR_RE.findall(text))
    return ar_count > en_count


def _sanitize_glyphs(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff\ufffd]", "", s)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return s


def _shape_single_line(line: str) -> str:
    s = _sanitize_glyphs(line)
    if not s:
        return ""
    if not _has_arabic(s):
        return s
    reshaped = arabic_reshaper.reshape(s)
    return get_display(reshaped)


def _hex_to_rgb(hex_color: Optional[str], default: Tuple[float, float, float]) -> Tuple[float, float, float]:
    if not hex_color or not isinstance(hex_color, str):
        return default
    h = hex_color.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) != 6:
        return default
    try:
        r = int(h[0:2], 16) / 255.0
        g = int(h[2:4], 16) / 255.0
        b = int(h[4:6], 16) / 255.0
        return (r, g, b)
    except ValueError:
        return default


def _category_colors(
    questions: List[Dict[str, Any]],
) -> Dict[str, Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
    categories = set()
    for question in questions:
        category = _sanitize_glyphs(str(question.get("category") or "")).strip().casefold()
        if category:
            categories.add(category)
    colors = {}
    for index, category in enumerate(sorted(categories)):
        hue = (0.52 + index * 0.618033988749895) % 1.0
        background = colorsys.hls_to_rgb(hue, 0.94, 0.20)
        foreground = colorsys.hls_to_rgb(hue, 0.31, 0.38)
        colors[category] = (background, foreground)
    return colors


def _clean_question_text(raw: str) -> str:
    txt = _sanitize_glyphs(str(raw or "")).strip()
    txt = re.sub(
        r"^\s*(?:Q\.?\s*|#)?\d+\s*(?:[\.\)\:\-–—]+|\s+(?=[\u0600-\u06FFA-Za-z]))\s*",
        "",
        txt,
        flags=re.IGNORECASE,
    )
    txt = re.sub(r"[\.…]{2,}\s*$", "", txt).strip()
    return txt


def _wrap_text(text: str, font: fitz.Font, fontsize: float, max_width: float) -> List[str]:
    cleaned = _sanitize_glyphs(text)
    if not cleaned:
        return []
    paragraphs = cleaned.splitlines() or [cleaned]
    lines: List[str] = []
    for para in paragraphs:
        para_clean = para.strip()
        if not para_clean:
            continue
        words = para_clean.split(" ")
        current = ""
        for w in words:
            if not w:
                continue
            candidate = f"{current} {w}".strip() if current else w
            if font.text_length(candidate, fontsize=fontsize) <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                if font.text_length(w, fontsize=fontsize) <= max_width:
                    current = w
                else:
                    chunk = ""
                    for ch in w:
                        if font.text_length(chunk + ch, fontsize=fontsize) <= max_width:
                            chunk += ch
                        else:
                            if chunk:
                                lines.append(chunk)
                            chunk = ch
                    current = chunk
        if current:
            lines.append(current)
    return lines


def _pick_font(style: str, bold: bool = False) -> fitz.Font:
    here = os.path.dirname(os.path.abspath(__file__))
    style_key = (style or "soft_rounded").strip().lower()

    local_candidates: List[str] = []
    if style_key == "bold_friendly":
        local_candidates = [
            os.path.join(here, "fonts", "Cairo-Bold.ttf"),
            os.path.join(here, "fonts", "NotoSansArabic-Bold.ttf"),
            os.path.join(here, "fonts", "Amiri-Bold.ttf"),
            os.path.join(here, "fonts", "Amiri-Regular.ttf"),
        ]
    elif style_key == "clean_sans":
        local_candidates = [
            os.path.join(here, "fonts", "NotoSansArabic-Bold.ttf" if bold else "NotoSansArabic-Regular.ttf"),
            os.path.join(here, "fonts", "Cairo-Bold.ttf" if bold else "Cairo-Regular.ttf"),
            os.path.join(here, "fonts", "Amiri-Bold.ttf" if bold else "Amiri-Regular.ttf"),
        ]
    else:
        local_candidates = [
            os.path.join(here, "fonts", "Cairo-Bold.ttf" if bold else "Cairo-Regular.ttf"),
            os.path.join(here, "fonts", "NotoSansArabic-Bold.ttf" if bold else "NotoSansArabic-Regular.ttf"),
            os.path.join(here, "fonts", "Amiri-Bold.ttf" if bold else "Amiri-Regular.ttf"),
            os.path.join(here, "fonts", "NotoNaskhArabic-Regular.ttf"),
        ]

    sys_candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )

    for path in local_candidates + sys_candidates:
        if os.path.exists(path):
            try:
                return fitz.Font(fontfile=path)
            except Exception:
                continue

    return fitz.Font("hebo" if bold else "helv")


def _option_label(idx: int, style: str, is_ar: bool = False) -> str:
    up = "ABCDEFGHIJ"
    lo = "abcdefghij"
    ar = ["أ", "ب", "ج", "د", "هـ", "و", "ز", "ح", "ط", "ي"]
    st = (style or "A").strip()
    if st == "1":
        return str(idx + 1)
    if st == "a":
        return lo[idx] if idx < len(lo) else str(idx + 1)
    if st == "ar":
        return ar[idx] if idx < len(ar) else str(idx + 1)
    if is_ar and st == "A":
        return ar[idx] if idx < len(ar) else str(idx + 1)
    return up[idx] if idx < len(up) else str(idx + 1)


def build_bank_pdf_bytes(
    bank_name: str,
    questions: List[Dict[str, Any]],
    solved: bool = False,
    settings: Optional[Dict[str, Any]] = None,
) -> bytes:
    cfg = settings or {}

    col_page_bg = _hex_to_rgb(cfg.get("col_page_bg"), (0.953, 0.957, 0.949))
    col_card_bg = _hex_to_rgb(cfg.get("col_card_bg"), (0.988, 0.988, 0.980))
    col_card_border = _hex_to_rgb(cfg.get("col_card_border"), (0.855, 0.871, 0.878))
    col_text = _hex_to_rgb(cfg.get("col_text"), (40 / 255, 44 / 255, 49 / 255))
    col_q_num = _hex_to_rgb(cfg.get("col_q_num"), (0.376, 0.443, 0.502))
    col_badge = _hex_to_rgb(cfg.get("col_badge"), (0.922, 0.933, 0.937))
    col_badge_text = _hex_to_rgb(cfg.get("col_badge_text"), (0.298, 0.353, 0.396))
    col_answer = _hex_to_rgb(
        cfg.get("col_answer") or cfg.get("col_correct"),
        (46 / 255, 98 / 255, 109 / 255),
    )
    correct_underline = bool(cfg.get("correct_underline", False))
    show_expl = bool(cfg.get("show_expl", True))
    show_category = bool(cfg.get("show_category", True))
    opt_style = str(cfg.get("opt_style") or "A")
    font_style = str(cfg.get("font_style") or "clean_sans")

    # Section title (lecture title) styling
    col_sec_bg = _hex_to_rgb(cfg.get("col_sec_bg"), (0.929, 0.941, 0.941))
    col_sec_border = _hex_to_rgb(cfg.get("col_sec_border"), (0.804, 0.835, 0.843))
    col_sec_text = _hex_to_rgb(cfg.get("col_sec_text"), (0.298, 0.353, 0.396))
    sec_font_size = max(11.0, min(22.0, float(cfg.get("sec_font_size") or 13.5)))
    sec_bordered = bool(cfg.get("sec_bordered", True))

    # Top Cover / Main Heading before Index
    cover_enabled = bool(cfg.get("cover_enabled", True))
    cover_title = _sanitize_glyphs(str(cfg.get("cover_title") or bank_name or "Question Bank")).strip()
    cover_subtitle = _sanitize_glyphs(str(cfg.get("cover_subtitle") or "")).strip()
    cover_align = str(cfg.get("cover_align") or "center").strip().lower()  # center | right | left
    cover_size = max(13.0, min(30.0, float(cfg.get("cover_size") or 19.0)))
    cover_color = _hex_to_rgb(cfg.get("cover_color"), (0.298, 0.353, 0.396))
    cover_bordered = bool(cfg.get("cover_bordered", True))

    # Table of Contents / Index settings
    has_any_titles = any((q.get("q_type") or "mcq").lower() == "title" for q in questions)
    show_index = bool(cfg.get("show_index", True)) and has_any_titles
    index_title = _sanitize_glyphs(str(cfg.get("index_title") or "Table of Contents / فهرس المحاضرات")).strip()

    # Custom headings placed before specific question numbers
    custom_headings = cfg.get("custom_headings") or []
    headings_before_q: Dict[int, List[Dict[str, Any]]] = {}
    running_header_text = ""
    for ch in custom_headings:
        if not isinstance(ch, dict):
            continue
        pl = str(ch.get("placement") or "").strip()
        if pl == "running_header":
            running_header_text = _sanitize_glyphs(str(ch.get("text") or "")).strip()
        elif pl.startswith("before_q_"):
            try:
                q_target_num = int(pl.replace("before_q_", ""))
                headings_before_q.setdefault(q_target_num, []).append(ch)
            except ValueError:
                pass
        elif pl == "top_first" and not cfg.get("cover_title"):
            cover_enabled = True
            cover_title = _sanitize_glyphs(str(ch.get("text") or cover_title)).strip()
            cover_subtitle = _sanitize_glyphs(str(ch.get("subtitle") or cover_subtitle)).strip()
            cover_align = str(ch.get("align") or cover_align).strip().lower()
            cover_size = max(13.0, min(30.0, float(ch.get("font_size") or cover_size)))
            cover_color = _hex_to_rgb(ch.get("color"), cover_color)
            cover_bordered = bool(ch.get("bordered", cover_bordered))

    raw_body_font = float(cfg.get("body_font") or 13.0)
    body_size = max(10.0, min(17.5, raw_body_font * 0.92))
    opt_size = max(9.5, body_size - 0.3)
    expl_size = max(9.0, body_size - 1.2)
    cat_size = max(8.0, body_size - 2.6)
    line_height = body_size * 1.48
    opt_line_height = opt_size * 1.44
    expl_line_height = expl_size * 1.40

    gap_q_opts = max(6.0, min(22.0, float(cfg.get("gap_q_opts") or 10.0) * 0.85))
    gap_opts = max(4.0, min(16.0, float(cfg.get("gap_opts") or 6.0) * 0.85))
    gap_questions = max(8.0, min(26.0, float(cfg.get("gap_questions") or 13.0) * 0.85))

    font_reg = _pick_font(font_style, bold=False)
    font_bold = _pick_font(font_style, bold=True)

    page_w, page_h = 595.28, 841.89
    margin_x = 34.0
    margin_top = 36.0
    margin_bottom = 40.0
    content_w = page_w - 2 * margin_x
    card_pad_x = 18.0
    card_pad_y = 15.0
    inner_w = content_w - 2 * card_pad_x
    question_marker_w = 30.0

    def _draw_question_marker(pg: fitz.Page, number: int, y: float, is_ar: bool) -> None:
        marker_w = 24.0
        marker_h = 17.0
        x = (
            page_w - margin_x - card_pad_x - marker_w
            if is_ar
            else margin_x + card_pad_x
        )
        pg.draw_rect(
            fitz.Rect(x, y, x + marker_w, y + marker_h),
            color=col_q_num,
            fill=col_badge,
            width=0.6,
            radius=0.42,
        )
        text = str(number)
        text_w = font_bold.text_length(text, fontsize=8.5)
        tw = fitz.TextWriter(pg.rect)
        tw.append((x + (marker_w - text_w) / 2.0, y + 11.5), text, font=font_bold, fontsize=8.5)
        tw.write_text(pg, color=col_badge_text)

    clean_bank_name = _sanitize_glyphs(str(bank_name or "Question Bank")).strip()
    bank_is_ar = _is_arabic_dominant(clean_bank_name)
    category_colors = _category_colors(questions)

    def _create_blank_page(target_doc: fitz.Document, show_running: bool = True) -> Tuple[fitz.Page, float]:
        pg = target_doc.new_page(width=page_w, height=page_h)
        if col_page_bg != (1.0, 1.0, 1.0):
            pg.draw_rect(fitz.Rect(0, 0, page_w, page_h), color=None, fill=col_page_bg)
        y_cur = margin_top
        if show_running and running_header_text:
            rh_shaped = _shape_single_line(running_header_text)
            rh_tw = fitz.TextWriter(pg.rect)
            rh_w = font_reg.text_length(rh_shaped, fontsize=8.5)
            rh_tw.append(((page_w - rh_w) / 2.0, y_cur - 12.0), rh_shaped, font=font_reg, fontsize=8.5)
            rh_tw.write_text(pg, color=(0.45, 0.50, 0.58))
        return pg, y_cur

    def _draw_cover_block(pg: fitz.Page, y_start: float) -> float:
        if not cover_enabled or not cover_title:
            return y_start
        c_is_ar = _is_arabic_dominant(cover_title)
        title_lines = _wrap_text(cover_title, font_bold, cover_size, content_w - 28.0)
        sub_lines = _wrap_text(cover_subtitle, font_reg, max(10.0, cover_size * 0.65), content_w - 28.0) if cover_subtitle else []

        t_lh = cover_size * 1.38
        s_lh = max(10.0, cover_size * 0.65) * 1.38
        box_h = 14.0 + len(title_lines) * t_lh + (6.0 + len(sub_lines) * s_lh if sub_lines else 0.0) + 8.0

        box_rect = fitz.Rect(margin_x, y_start, page_w - margin_x, y_start + box_h)
        if cover_bordered:
            pg.draw_rect(box_rect, color=cover_color, fill=col_sec_bg, width=1.2, radius=0.08)
        else:
            pg.draw_line(
                fitz.Point(margin_x, y_start + box_h),
                fitz.Point(page_w - margin_x, y_start + box_h),
                color=cover_color,
                width=1.4,
            )

        cy = y_start + 13.0
        tw = fitz.TextWriter(pg.rect)
        for ln in title_lines:
            shaped = _shape_single_line(ln)
            lw = font_bold.text_length(shaped, fontsize=cover_size)
            if cover_align == "center":
                lx = (page_w - lw) / 2.0
            elif cover_align == "left" or (cover_align not in ("right", "center") and not c_is_ar):
                lx = margin_x + 14.0
            else:
                lx = page_w - margin_x - 14.0 - lw
            tw.append((lx, cy + cover_size * 0.9), shaped, font=font_bold, fontsize=cover_size)
            cy += t_lh
        tw.write_text(pg, color=cover_color)

        if sub_lines:
            cy += 4.0
            stw = fitz.TextWriter(pg.rect)
            sub_sz = max(10.0, cover_size * 0.65)
            for ln in sub_lines:
                shaped = _shape_single_line(ln)
                lw = font_reg.text_length(shaped, fontsize=sub_sz)
                if cover_align == "center":
                    lx = (page_w - lw) / 2.0
                elif cover_align == "left" or (cover_align not in ("right", "center") and not c_is_ar):
                    lx = margin_x + 14.0
                else:
                    lx = page_w - margin_x - 14.0 - lw
                stw.append((lx, cy + sub_sz * 0.9), shaped, font=font_reg, fontsize=sub_sz)
                cy += s_lh
            stw.write_text(pg, color=(0.32, 0.38, 0.46))

        return y_start + box_h + 14.0

    def _draw_custom_heading_box(
        pg: fitz.Page,
        y_start: float,
        ch: Dict[str, Any],
    ) -> Tuple[fitz.Page, float]:
        h_txt = _sanitize_glyphs(str(ch.get("text") or "")).strip()
        if not h_txt:
            return pg, y_start
        h_sub = _sanitize_glyphs(str(ch.get("subtitle") or "")).strip()
        h_sz = max(11.0, min(26.0, float(ch.get("font_size") or 14.5)))
        h_col = _hex_to_rgb(ch.get("color"), col_sec_text)
        h_align = str(ch.get("align") or "center").strip().lower()
        h_border = bool(ch.get("bordered", False))

        lines = _wrap_text(h_txt, font_bold, h_sz, content_w - 24.0)
        sub_lines = _wrap_text(h_sub, font_reg, max(9.5, h_sz * 0.72), content_w - 24.0) if h_sub else []
        lh = h_sz * 1.38
        slh = max(9.5, h_sz * 0.72) * 1.35
        bh = 10.0 + len(lines) * lh + (3.0 + len(sub_lines) * slh if sub_lines else 0.0) + 8.0

        if y_start + bh > page_h - margin_bottom:
            pg, y_start = _create_blank_page(pg.parent)

        if h_border:
            pg.draw_rect(
                fitz.Rect(margin_x, y_start, page_w - margin_x, y_start + bh),
                color=h_col,
                fill=col_sec_bg,
                width=0.9,
                radius=0.08,
            )

        cy = y_start + 8.0
        tw = fitz.TextWriter(pg.rect)
        for ln in lines:
            sh = _shape_single_line(ln)
            lw = font_bold.text_length(sh, fontsize=h_sz)
            if h_align == "center":
                lx = (page_w - lw) / 2.0
            elif h_align == "left":
                lx = margin_x + 12.0
            else:
                lx = page_w - margin_x - 12.0 - lw
            tw.append((lx, cy + h_sz * 0.88), sh, font=font_bold, fontsize=h_sz)
            cy += lh
        tw.write_text(pg, color=h_col)

        if sub_lines:
            cy += 2.0
            stw = fitz.TextWriter(pg.rect)
            ssz = max(9.5, h_sz * 0.72)
            for ln in sub_lines:
                sh = _shape_single_line(ln)
                lw = font_reg.text_length(sh, fontsize=ssz)
                if h_align == "center":
                    lx = (page_w - lw) / 2.0
                elif h_align == "left":
                    lx = margin_x + 12.0
                else:
                    lx = page_w - margin_x - 12.0 - lw
                stw.append((lx, cy + ssz * 0.88), sh, font=font_reg, fontsize=ssz)
                cy += slh
            stw.write_text(pg, color=(0.35, 0.42, 0.50))

        return pg, y_start + bh + 10.0

    # --- STEP 1: Render questions & section titles into content_doc to capture exact page numbers & Y positions ---
    content_doc = fitz.open()
    page, cur_y = _create_blank_page(content_doc, show_running=False)
    if not show_index:
        cur_y = _draw_cover_block(page, cur_y)

    toc_entries: List[Dict[str, Any]] = []
    q_num = 0

    for item in questions:
        q_type = (item.get("q_type") or "mcq").strip().lower()

        # Lecture / Section Title row (Centered, Bold, Clear & Professional)
        if q_type == "title":
            sec_raw = _sanitize_glyphs(str(item.get("question") or "")).strip()
            if not sec_raw:
                continue
            sec_lines = _wrap_text(sec_raw, font_bold, sec_font_size, content_w - 32.0)
            sec_lh = sec_font_size * 1.42
            sec_h = 12.0 + max(1, len(sec_lines)) * sec_lh + 10.0

            # Ensure title doesn't get stranded at the very bottom without at least 75pt below it
            if cur_y + sec_h + 75.0 > (page_h - margin_bottom) and cur_y > margin_top + 10.0:
                page, cur_y = _create_blank_page(content_doc)

            target_page_idx = len(content_doc) - 1
            target_y = max(margin_top, cur_y - 6.0)
            toc_entries.append({
                "title": sec_raw,
                "content_page_idx": target_page_idx,
                "y": target_y,
                "q_count": 0,
            })

            sec_rect = fitz.Rect(margin_x, cur_y, page_w - margin_x, cur_y + sec_h)
            if sec_bordered:
                page.draw_rect(sec_rect, color=col_sec_border, fill=col_sec_bg, width=1.1, radius=0.14)
            else:
                page.draw_rect(sec_rect, color=None, fill=col_sec_bg, radius=0.14)

            # Accent side bars for visual polish
            page.draw_rect(
                fitz.Rect(margin_x, cur_y + 4.0, margin_x + 3.5, cur_y + sec_h - 4.0),
                color=None,
                fill=col_q_num,
                radius=0.5,
            )
            page.draw_rect(
                fitz.Rect(page_w - margin_x - 3.5, cur_y + 4.0, page_w - margin_x, cur_y + sec_h - 4.0),
                color=None,
                fill=col_q_num,
                radius=0.5,
            )

            sy = cur_y + 11.0
            stw = fitz.TextWriter(page.rect)
            for ln in sec_lines:
                sh = _shape_single_line(ln)
                lw = font_bold.text_length(sh, fontsize=sec_font_size)
                lx = (page_w - lw) / 2.0  # Centered
                stw.append((lx, sy + sec_font_size * 0.88), sh, font=font_bold, fontsize=sec_font_size)
                sy += sec_lh
            stw.write_text(page, color=col_sec_text)

            cur_y += sec_h + gap_questions
            continue

        q_num += 1
        if toc_entries:
            toc_entries[-1]["q_count"] += 1

        if q_num in headings_before_q:
            for ch in headings_before_q[q_num]:
                page, cur_y = _draw_custom_heading_box(page, cur_y, ch)

        q_raw = _clean_question_text(item.get("question", ""))
        cat_raw = _sanitize_glyphs(str(item.get("category") or "")).strip()
        expl_raw = _sanitize_glyphs(str(item.get("explanation") or "")).strip()

        if q_type == "written":
            q_is_ar = _is_arabic_dominant(q_raw)
            q_full_str = q_raw
            category_background, category_foreground = category_colors.get(
                cat_raw.casefold(), (col_badge, col_badge_text)
            )
            # Reserve space on top-right/left if category badge is shown
            cat_badge_w = 0.0
            cat_shaped = ""
            if show_category and cat_raw:
                cat_shaped = _shape_single_line(cat_raw)
                cat_badge_w = font_bold.text_length(cat_shaped, fontsize=cat_size) + 16.0

            q_avail_w = inner_w - question_marker_w - (cat_badge_w + 8.0 if cat_badge_w > 0 else 0.0)
            q_raw_lines = _wrap_text(q_full_str, font_reg, body_size, max(120.0, q_avail_w))
            q_shaped_lines = [_shape_single_line(ln) for ln in q_raw_lines]
            q_block_h = max(1, len(q_shaped_lines)) * line_height

            w_ans_raw = _sanitize_glyphs(str(item.get("written_answer") or "")).strip()
            ans_lines: List[str] = []
            ans_block_h = 0.0
            if solved and w_ans_raw:
                ans_is_ar = _is_arabic_dominant(w_ans_raw) or q_is_ar
                prefix_lbl = "الإجابة: " if ans_is_ar else "Answer: "
                ans_raw_lines = _wrap_text(prefix_lbl + w_ans_raw, font_reg, opt_size, inner_w - 16.0)
                ans_lines = [_shape_single_line(ln) for ln in ans_raw_lines]
                ans_block_h = 10.0 + len(ans_lines) * opt_line_height + 8.0

            expl_is_ar = _is_arabic_dominant(expl_raw) or q_is_ar
            expl_lines: List[str] = []
            expl_block_h = 0.0
            if solved and show_expl and expl_raw:
                expl_raw_lines = _wrap_text(expl_raw, font_reg, expl_size, inner_w)
                expl_lines = [_shape_single_line(ln) for ln in expl_raw_lines]
                expl_block_h = 8.0 + len(expl_lines) * expl_line_height

            card_h = card_pad_y + q_block_h + ans_block_h + expl_block_h + card_pad_y
            if cur_y + card_h > (page_h - margin_bottom) and cur_y > margin_top + 10.0:
                page, cur_y = _create_blank_page(content_doc)

            card_rect = fitz.Rect(margin_x, cur_y, page_w - margin_x, cur_y + card_h)
            page.draw_rect(card_rect, color=col_card_border, fill=col_card_bg, width=0.9, radius=0.06)
            _draw_question_marker(page, q_num, cur_y + card_pad_y, q_is_ar)
            inner_y = cur_y + card_pad_y

            # Category pill badge
            if show_category and cat_raw and cat_badge_w > 0:
                pill_h = cat_size + 6.0
                if q_is_ar:
                    px = margin_x + card_pad_x
                else:
                    px = page_w - margin_x - card_pad_x - cat_badge_w
                py = inner_y + 1.0
                page.draw_rect(
                    fitz.Rect(px, py, px + cat_badge_w, py + pill_h),
                    color=category_foreground,
                    fill=category_background,
                    width=0.6,
                    radius=0.4,
                )
                ctw = fitz.TextWriter(page.rect)
                ctw.append((px + 8.0, py + cat_size + 1.5), cat_shaped, font=font_bold, fontsize=cat_size)
                ctw.write_text(page, color=category_foreground)

            q_tw = fitz.TextWriter(page.rect)
            for line_i, line_str in enumerate(q_shaped_lines):
                ly = inner_y + body_size + line_i * line_height
                if q_is_ar:
                    lw = font_reg.text_length(line_str, fontsize=body_size)
                    lx = page_w - margin_x - card_pad_x - question_marker_w - lw
                else:
                    lx = margin_x + card_pad_x + question_marker_w
                q_tw.append((lx, ly), line_str, font=font_reg, fontsize=body_size)
            q_tw.write_text(page, color=col_text)

            inner_y += q_block_h

            if ans_lines:
                inner_y += 6.0
                ans_box_h = len(ans_lines) * opt_line_height + 10.0
                ans_rect = fitz.Rect(
                    margin_x + card_pad_x,
                    inner_y,
                    page_w - margin_x - card_pad_x,
                    inner_y + ans_box_h,
                )
                page.draw_rect(ans_rect, color=col_card_border, fill=(0.969, 0.973, 0.973), width=0.8, radius=0.10)
                atw = fitz.TextWriter(page.rect)
                ans_is_ar = _is_arabic_dominant(w_ans_raw) or q_is_ar
                for a_i, a_str in enumerate(ans_lines):
                    ay = inner_y + 5.0 + opt_size + a_i * opt_line_height
                    if ans_is_ar:
                        aw = font_reg.text_length(a_str, fontsize=opt_size)
                        ax = page_w - margin_x - card_pad_x - 8.0 - aw
                    else:
                        ax = margin_x + card_pad_x + 8.0
                    atw.append((ax, ay), a_str, font=font_reg, fontsize=opt_size)
                atw.write_text(page, color=col_answer)
                inner_y += ans_box_h + 2.0

            if expl_lines:
                inner_y += 2.0
                page.draw_line(
                    fitz.Point(margin_x + card_pad_x, inner_y),
                    fitz.Point(page_w - margin_x - card_pad_x, inner_y),
                    color=col_card_border,
                    width=0.6,
                )
                inner_y += 5.0
                ex_tw = fitz.TextWriter(page.rect)
                for e_i, e_str in enumerate(expl_lines):
                    ey = inner_y + expl_size + e_i * expl_line_height
                    if expl_is_ar:
                        ew = font_reg.text_length(e_str, fontsize=expl_size)
                        ex_x = page_w - margin_x - card_pad_x - ew
                    else:
                        ex_x = margin_x + card_pad_x
                    ex_tw.append((ex_x, ey), e_str, font=font_reg, fontsize=expl_size)
                ex_tw.write_text(page, color=(0.30, 0.35, 0.42))

            cur_y += card_h + gap_questions
            continue

        # Standard MCQ rendering (no "MCQ" label printed)
        opts = item.get("options") or [item.get("opt1", ""), item.get("opt2", ""), item.get("opt3", ""), item.get("opt4", "")]
        opts = [_sanitize_glyphs(str(o)).strip() for o in opts if _sanitize_glyphs(str(o)).strip() and str(o).strip() != "-"]
        q_is_ar = _is_arabic_dominant(q_raw) or (not _LATIN_CHAR_RE.search(q_raw) and any(_is_arabic_dominant(o) for o in opts))
        c_idx = int(item.get("correct_idx", 0) or 0)
        category_background, category_foreground = category_colors.get(
            cat_raw.casefold(), (col_badge, col_badge_text)
        )

        cat_badge_w = 0.0
        cat_shaped = ""
        if show_category and cat_raw:
            cat_shaped = _shape_single_line(cat_raw)
            cat_badge_w = font_bold.text_length(cat_shaped, fontsize=cat_size) + 16.0

        q_full_str = q_raw
        q_avail_w = inner_w - question_marker_w - (cat_badge_w + 8.0 if cat_badge_w > 0 else 0.0)
        q_raw_lines = _wrap_text(q_full_str, font_reg, body_size, max(120.0, q_avail_w))
        q_shaped_lines = [_shape_single_line(ln) for ln in q_raw_lines]
        q_block_h = max(1, len(q_shaped_lines)) * line_height

        badge_col_w = 26.0
        opt_blocks: List[Tuple[int, str, List[Tuple[str, bool]], bool]] = []
        opts_total_h = 0.0
        for o_i, o_val in enumerate(opts):
            letter = _shape_single_line(_option_label(o_i, opt_style, is_ar=q_is_ar))
            is_corr = solved and (o_i == c_idx)
            f_use = font_bold if is_corr else font_reg
            o_is_ar = _is_arabic_dominant(o_val) or (q_is_ar and not _LATIN_CHAR_RE.search(o_val))
            o_raw_lines = _wrap_text(o_val, f_use, opt_size, inner_w - badge_col_w)
            o_shaped_lines = [(_shape_single_line(ln), o_is_ar) for ln in o_raw_lines]
            opt_blocks.append((o_i, letter, o_shaped_lines, is_corr))
            opts_total_h += max(1, len(o_shaped_lines)) * opt_line_height + (gap_opts if o_i < len(opts) - 1 else 0.0)

        expl_is_ar = _is_arabic_dominant(expl_raw) or (q_is_ar and not _LATIN_CHAR_RE.search(expl_raw))
        expl_lines = []
        expl_block_h = 0.0
        if solved and show_expl and expl_raw:
            expl_raw_lines = _wrap_text(expl_raw, font_reg, expl_size, inner_w)
            expl_lines = [_shape_single_line(ln) for ln in expl_raw_lines]
            expl_block_h = 8.0 + len(expl_lines) * expl_line_height

        card_h = card_pad_y + q_block_h + gap_q_opts + opts_total_h + expl_block_h + card_pad_y

        if cur_y + card_h > (page_h - margin_bottom) and cur_y > margin_top + 10.0:
            page, cur_y = _create_blank_page(content_doc)

        card_rect = fitz.Rect(margin_x, cur_y, page_w - margin_x, cur_y + card_h)
        page.draw_rect(card_rect, color=col_card_border, fill=col_card_bg, width=0.9, radius=0.06)
        _draw_question_marker(page, q_num, cur_y + card_pad_y, q_is_ar)
        inner_y = cur_y + card_pad_y

        if show_category and cat_raw and cat_badge_w > 0:
            pill_h = cat_size + 6.0
            if q_is_ar:
                px = margin_x + card_pad_x
            else:
                px = page_w - margin_x - card_pad_x - cat_badge_w
            py = inner_y + 1.0
            page.draw_rect(
                fitz.Rect(px, py, px + cat_badge_w, py + pill_h),
                color=category_foreground,
                fill=category_background,
                width=0.6,
                radius=0.4,
            )
            ctw = fitz.TextWriter(page.rect)
            ctw.append((px + 8.0, py + cat_size + 1.5), cat_shaped, font=font_bold, fontsize=cat_size)
            ctw.write_text(page, color=category_foreground)

        q_tw = fitz.TextWriter(page.rect)
        for line_i, line_str in enumerate(q_shaped_lines):
            ly = inner_y + body_size + line_i * line_height
            if q_is_ar:
                lw = font_reg.text_length(line_str, fontsize=body_size)
                lx = page_w - margin_x - card_pad_x - question_marker_w - lw
            else:
                lx = margin_x + card_pad_x + question_marker_w
            q_tw.append((lx, ly), line_str, font=font_reg, fontsize=body_size)
        q_tw.write_text(page, color=col_text)

        inner_y += q_block_h + gap_q_opts

        for o_i, letter, o_lines, is_corr in opt_blocks:
            f_use = font_bold if is_corr else font_reg
            txt_color = col_answer if is_corr else col_text

            if q_is_ar:
                circle_cx = page_w - margin_x - card_pad_x - 8.5
            else:
                circle_cx = margin_x + card_pad_x + 8.5
            circle_cy = inner_y + opt_size * 0.65
            circle_fill = col_answer if is_corr else col_badge
            circle_txt_col = (1.0, 1.0, 1.0) if is_corr else col_badge_text

            page.draw_circle(fitz.Point(circle_cx, circle_cy), 8.0, color=None, fill=circle_fill)
            lw_let = font_bold.text_length(letter, fontsize=8.0)
            let_tw = fitz.TextWriter(page.rect)
            let_tw.append((circle_cx - lw_let / 2.0, circle_cy + 2.7), letter, font=font_bold, fontsize=8.0)
            let_tw.write_text(page, color=circle_txt_col)

            opt_tw = fitz.TextWriter(page.rect)
            for l_idx, (l_str, l_is_ar) in enumerate(o_lines):
                oy = inner_y + opt_size + l_idx * opt_line_height
                if q_is_ar or l_is_ar:
                    lw = f_use.text_length(l_str, fontsize=opt_size)
                    ox = page_w - margin_x - card_pad_x - badge_col_w - lw
                else:
                    ox = margin_x + card_pad_x + badge_col_w
                opt_tw.append((ox, oy), l_str, font=f_use, fontsize=opt_size)
                if is_corr and correct_underline:
                    uw = f_use.text_length(l_str, fontsize=opt_size)
                    page.draw_line(
                        fitz.Point(ox, oy + 2.2),
                        fitz.Point(ox + uw, oy + 2.2),
                        color=col_answer,
                        width=1.0,
                    )
            opt_tw.write_text(page, color=txt_color)

            inner_y += max(1, len(o_lines)) * opt_line_height + gap_opts

        if expl_lines:
            inner_y += 2.0
            page.draw_line(
                fitz.Point(margin_x + card_pad_x, inner_y),
                fitz.Point(page_w - margin_x - card_pad_x, inner_y),
                color=col_card_border,
                width=0.6,
            )
            inner_y += 5.0
            ex_tw = fitz.TextWriter(page.rect)
            for e_i, e_str in enumerate(expl_lines):
                ey = inner_y + expl_size + e_i * expl_line_height
                if expl_is_ar:
                    ew = font_reg.text_length(e_str, fontsize=expl_size)
                    ex_x = page_w - margin_x - card_pad_x - ew
                else:
                    ex_x = margin_x + card_pad_x
                ex_tw.append((ex_x, ey), e_str, font=font_reg, fontsize=expl_size)
            ex_tw.write_text(page, color=(0.30, 0.35, 0.42))

        cur_y += card_h + gap_questions

    # --- STEP 2: Build Cover + Structured Table of Contents (Index Table) if enabled ---
    final_doc = fitz.open()
    link_specs: List[Dict[str, Any]] = []

    if show_index and toc_entries:
        idx_page, iy = _create_blank_page(final_doc, show_running=False)
        iy = _draw_cover_block(idx_page, iy)

        idx_is_ar = _is_arabic_dominant(index_title) or bank_is_ar

        # Table geometry (4 clean columns: # | Lecture Title | Questions | Page)
        tbl_x0 = margin_x
        tbl_x1 = page_w - margin_x
        tbl_w = tbl_x1 - tbl_x0

        col_num_w = 34.0
        col_qs_w = 56.0
        col_pg_w = 54.0
        col_title_w = tbl_w - col_num_w - col_qs_w - col_pg_w

        if idx_is_ar:
            # RTL column order from right to left: [#] [Lecture Title] [Qs] [Page]
            c_num_x1 = tbl_x1
            c_num_x0 = c_num_x1 - col_num_w
            c_title_x1 = c_num_x0
            c_title_x0 = c_title_x1 - col_title_w
            c_qs_x1 = c_title_x0
            c_qs_x0 = c_qs_x1 - col_qs_w
            c_pg_x1 = c_qs_x0
            c_pg_x0 = tbl_x0
            dividers = [c_num_x0, c_title_x0, c_qs_x0]
            hdr_labels = ("#", "عنوان المحاضرة", "الأسئلة", "الصفحة")
        else:
            # LTR column order from left to right: [#] [Lecture Title] [Qs] [Page]
            c_num_x0 = tbl_x0
            c_num_x1 = c_num_x0 + col_num_w
            c_title_x0 = c_num_x1
            c_title_x1 = c_title_x0 + col_title_w
            c_qs_x0 = c_title_x1
            c_qs_x1 = c_qs_x0 + col_qs_w
            c_pg_x0 = c_qs_x1
            c_pg_x1 = tbl_x1
            dividers = [c_num_x1, c_title_x1, c_qs_x1]
            hdr_labels = ("#", "Lecture Title", "Questions", "Page")

        def _draw_index_banner_and_header(pg: fitz.Page, y_top: float, include_banner: bool = True) -> float:
            y_pos = y_top
            if include_banner:
                banner_h = 28.0
                pg.draw_rect(
                    fitz.Rect(tbl_x0, y_pos, tbl_x1, y_pos + banner_h),
                    color=col_q_num,
                    fill=col_q_num,
                    width=0.8,
                    radius=0.12,
                )
                ih_shaped = _shape_single_line(index_title)
                ih_w = font_bold.text_length(ih_shaped, fontsize=11.5)
                ihtw = fitz.TextWriter(pg.rect)
                ihtw.append(((page_w - ih_w) / 2.0, y_pos + 18.0), ih_shaped, font=font_bold, fontsize=11.5)
                ihtw.write_text(pg, color=(1.0, 1.0, 1.0))
                y_pos += banner_h + 6.0

            # Table Column Header Row
            th_h = 25.0
            th_rect = fitz.Rect(tbl_x0, y_pos, tbl_x1, y_pos + th_h)
            pg.draw_rect(th_rect, color=col_sec_border, fill=col_sec_bg, width=0.85)

            for dx in dividers:
                pg.draw_line(
                    fitz.Point(dx, y_pos),
                    fitz.Point(dx, y_pos + th_h),
                    color=col_sec_border,
                    width=0.75,
                )

            cols_meta = [
                (c_num_x0, c_num_x1, hdr_labels[0], "center"),
                (c_title_x0, c_title_x1, hdr_labels[1], "right" if idx_is_ar else "left"),
                (c_qs_x0, c_qs_x1, hdr_labels[2], "center"),
                (c_pg_x0, c_pg_x1, hdr_labels[3], "center"),
            ]
            htw = fitz.TextWriter(pg.rect)
            for cx0, cx1, lbl, align in cols_meta:
                sh = _shape_single_line(lbl)
                lw = font_bold.text_length(sh, fontsize=9.2)
                if align == "center":
                    tx = cx0 + ((cx1 - cx0) - lw) / 2.0
                elif align == "right":
                    tx = cx1 - 10.0 - lw
                else:
                    tx = cx0 + 10.0
                htw.append((tx, y_pos + 16.2), sh, font=font_bold, fontsize=9.2)
            htw.write_text(pg, color=col_sec_text)

            return y_pos + th_h

        iy = _draw_index_banner_and_header(idx_page, iy, include_banner=True)

        row_font_sz = 9.5
        row_lh = 14.0
        cell_pad_x = 10.0

        for t_idx, entry in enumerate(toc_entries, start=1):
            t_lines = _wrap_text(entry["title"], font_bold, row_font_sz, col_title_w - 2 * cell_pad_x)
            row_h = max(25.0, len(t_lines) * row_lh + 10.0)

            if iy + row_h > (page_h - margin_bottom):
                idx_page, iy = _create_blank_page(final_doc, show_running=False)
                iy = _draw_index_banner_and_header(idx_page, iy, include_banner=False)

            row_rect = fitz.Rect(tbl_x0, iy, tbl_x1, iy + row_h)
            row_fill = col_card_bg if (t_idx % 2 == 1) else col_page_bg
            idx_page.draw_rect(row_rect, color=col_card_border, fill=row_fill, width=0.65)

            # Vertical column borders
            for dx in dividers:
                idx_page.draw_line(
                    fitz.Point(dx, iy),
                    fitz.Point(dx, iy + row_h),
                    color=col_card_border,
                    width=0.65,
                )

            # Column 1: Serial Number (#)
            n_str = str(t_idx)
            nw = font_bold.text_length(n_str, fontsize=9.0)
            ntw = fitz.TextWriter(idx_page.rect)
            ntw.append(
                (c_num_x0 + (col_num_w - nw) / 2.0, iy + (row_h / 2.0) + 3.2),
                n_str,
                font=font_bold,
                fontsize=9.0,
            )
            ntw.write_text(idx_page, color=col_badge_text)

            # Column 2: Lecture Title
            title_is_ar = _is_arabic_dominant(entry["title"])
            total_text_h = len(t_lines) * row_lh
            ty = iy + max(13.0, (row_h - total_text_h) / 2.0 + row_font_sz * 0.88)
            ttw = fitz.TextWriter(idx_page.rect)
            for ln in t_lines:
                sh = _shape_single_line(ln)
                lw = font_bold.text_length(sh, fontsize=row_font_sz)
                if title_is_ar or idx_is_ar:
                    tx = c_title_x1 - cell_pad_x - lw
                else:
                    tx = c_title_x0 + cell_pad_x
                ttw.append((tx, ty), sh, font=font_bold, fontsize=row_font_sz)
                ty += row_lh
            ttw.write_text(idx_page, color=col_text)

            # Column 3: Question Count inside this lecture
            q_cnt_str = str(entry.get("q_count", 0))
            qw = font_reg.text_length(q_cnt_str, fontsize=9.0)
            qtw = fitz.TextWriter(idx_page.rect)
            qtw.append(
                (c_qs_x0 + (col_qs_w - qw) / 2.0, iy + (row_h / 2.0) + 3.2),
                q_cnt_str,
                font=font_reg,
                fontsize=9.0,
            )
            qtw.write_text(idx_page, color=(0.35, 0.42, 0.50))

            # Save link spec to resolve exact page number after index page count is finalized
            link_specs.append({
                "idx_page_num": len(final_doc) - 1,
                "rect": row_rect,
                "pg_x0": c_pg_x0,
                "pg_x1": c_pg_x1,
                "content_page_idx": entry["content_page_idx"],
                "target_y": entry["y"],
            })

            iy += row_h

        index_page_count = len(final_doc)
        final_doc.insert_pdf(content_doc)

        # Paint exact destination page numbers into the Page cell and attach clickable internal links
        for spec in link_specs:
            dest_page_0 = index_page_count + spec["content_page_idx"]
            dest_page_1 = dest_page_0 + 1
            pg_txt = str(dest_page_1)
            r = spec["rect"]
            p_pg = final_doc[spec["idx_page_num"]]

            pw = font_bold.text_length(pg_txt, fontsize=9.2)
            cell_w = spec["pg_x1"] - spec["pg_x0"]
            ptw = fitz.TextWriter(p_pg.rect)
            ptw.append(
                (spec["pg_x0"] + (cell_w - pw) / 2.0, r.y0 + (r.height / 2.0) + 3.2),
                pg_txt,
                font=font_bold,
                fontsize=9.2,
            )
            ptw.write_text(p_pg, color=col_q_num)

            p_pg.insert_link({
                "kind": fitz.LINK_GOTO,
                "from": r,
                "page": dest_page_0,
                "to": fitz.Point(0, spec["target_y"]),
            })
    else:
        final_doc.insert_pdf(content_doc)

    content_doc.close()

    # --- STEP 3: Draw Unified Footers across all pages ---
    def _draw_footer(pg: fitz.Page, p_num: int, total_p: int) -> None:
        progress_x = margin_x + 82.0
        progress_w = page_w - 2 * margin_x - 164.0
        progress_y = page_h - 35.0
        pg.draw_rect(
            fitz.Rect(progress_x, progress_y, progress_x + progress_w, progress_y + 3.0),
            color=None,
            fill=col_card_border,
        )
        progress_ratio = p_num / max(1, total_p)
        pg.draw_rect(
            fitz.Rect(
                progress_x,
                progress_y,
                progress_x + progress_w * progress_ratio,
                progress_y + 3.0,
            ),
            color=None,
            fill=col_q_num,
        )
        y_line = page_h - 28.0
        pg.draw_line(
            fitz.Point(margin_x + 8.0, y_line),
            fitz.Point(page_w - margin_x - 8.0, y_line),
            color=col_card_border,
            width=0.6,
        )

        page_badge_str = _shape_single_line(f"{p_num} / {total_p}")
        badge_w = max(46.0, font_bold.text_length(page_badge_str, fontsize=8.5) + 18.0)
        badge_h = 16.0
        badge_x = (page_w - badge_w) / 2.0
        badge_y = page_h - 22.0

        badge_rect = fitz.Rect(badge_x, badge_y, badge_x + badge_w, badge_y + badge_h)
        pg.draw_rect(
            badge_rect,
            color=col_card_border,
            fill=col_card_bg,
            width=0.7,
            radius=0.45,
        )

        txt_w = font_bold.text_length(page_badge_str, fontsize=8.5)
        page_tw = fitz.TextWriter(pg.rect)
        page_tw.append(
            (badge_x + (badge_w - txt_w) / 2.0, badge_y + 11.2),
            page_badge_str,
            font=font_bold,
            fontsize=8.5,
        )
        page_tw.write_text(pg, color=col_badge_text)

    total_pages = len(final_doc)
    for p_idx in range(total_pages):
        _draw_footer(final_doc[p_idx], p_idx + 1, total_pages)

    pdf_bytes = final_doc.tobytes(garbage=4, deflate=True, clean=True)
    final_doc.close()
    return pdf_bytes
