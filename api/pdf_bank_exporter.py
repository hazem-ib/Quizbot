import base64
import colorsys
import functools
import math
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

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


@functools.lru_cache(maxsize=4096)
def _shape_single_line(line: str) -> str:
    s = _sanitize_glyphs(line)
    if not s:
        return ""
    if not _has_arabic(s):
        return s
    try:
        reshaped = arabic_reshaper.reshape(s)
        return get_display(reshaped)
    except Exception:
        # Never let shaping of one odd line fail the whole export job.
        return s


def _safe_float(
    value: Any,
    default: float,
    lo: Optional[float] = None,
    hi: Optional[float] = None,
) -> float:
    """Parse a numeric setting; invalid / non-finite values use ``default``.

    Settings arrive from stored JSON / user input, so a value like ``"abc"``,
    ``None``, ``NaN`` or a list must not crash the export. Valid values are
    clamped to ``[lo, hi]`` when bounds are given.
    """
    result = default
    if isinstance(value, bool):
        result = default
    elif isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if text:
            try:
                result = float(text)
            except ValueError:
                result = default
    if not math.isfinite(result):
        result = default
    if lo is not None:
        result = max(lo, result)
    if hi is not None:
        result = min(hi, result)
    return result


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return int(text)
            except ValueError:
                try:
                    parsed = float(text)
                except ValueError:
                    return default
                return int(parsed) if math.isfinite(parsed) else default
    return default


def _safe_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0", ""):
            return False
    return default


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
    for question in questions or []:
        if not isinstance(question, dict):
            continue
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
        r"^\s*(?:(?:Q\.?\s*|#)\d+\s*(?:[\.\)\:\-–—]+|\s+)|\d{1,3}\s*(?:[\.\)\:\-–—](?!\d)|\s+(?=[\u0600-\u06FFA-Za-z])))\s*",
        "",
        txt,
        flags=re.IGNORECASE,
    )
    txt = re.sub(r"[\.…]{2,}\s*$", "", txt).strip()
    return txt


_word_width_cache: Dict[Tuple[int, float, str], float] = {}


def _word_width(font: fitz.Font, word: str, fontsize: float) -> float:
    key = (id(font), fontsize, word)
    width = _word_width_cache.get(key)
    if width is None:
        if len(_word_width_cache) > 20000:
            _word_width_cache.clear()
        width = font.text_length(word, fontsize=fontsize)
        _word_width_cache[key] = width
    return width


def _wrap_text(text: str, font: fitz.Font, fontsize: float, max_width: float) -> List[str]:
    fontsize = _safe_float(fontsize, 12.0, lo=1.0, hi=200.0)
    max_width = _safe_float(max_width, 100.0, lo=10.0)
    cleaned = _sanitize_glyphs(text)
    if not cleaned:
        return []
    paragraphs = cleaned.splitlines() or [cleaned]
    space_w = _word_width(font, " ", fontsize)
    lines: List[str] = []
    for para in paragraphs:
        para_clean = para.strip()
        if not para_clean:
            continue
        words = para_clean.split(" ")
        current = ""
        current_w = 0.0
        for w in words:
            if not w:
                continue
            word_w = _word_width(font, w, fontsize)
            candidate_w = word_w if not current else current_w + space_w + word_w
            if candidate_w <= max_width:
                current = f"{current} {w}" if current else w
                current_w = candidate_w
            else:
                if current:
                    lines.append(current)
                if word_w <= max_width:
                    current = w
                    current_w = word_w
                else:
                    chunk = ""
                    chunk_w = 0.0
                    for ch in w:
                        ch_w = _word_width(font, ch, fontsize)
                        if chunk_w + ch_w <= max_width:
                            chunk += ch
                            chunk_w += ch_w
                        else:
                            if chunk:
                                lines.append(chunk)
                            chunk = ch
                            chunk_w = ch_w
                    current = chunk
                    current_w = chunk_w
        if current:
            lines.append(current)
    return lines


@functools.lru_cache(maxsize=8)
def _bundled_font_bytes(b64_path: str) -> bytes:
    """Decode a bundled font stored as base64 text (``*.ttf.b64``).

    The Amiri subsets in ``api/fonts/`` are stored base64-encoded so the
    repository stays text-only and deploys identically everywhere (Azure,
    CI, local dev) with no download step. See README for how to regenerate
    them from the upstream OFL release.
    """
    with open(b64_path, "rb") as fh:
        return base64.b64decode(fh.read())


def _pick_font(style: str, bold: bool = False) -> fitz.Font:
    here = os.path.dirname(os.path.abspath(__file__))
    style_key = (style or "soft_rounded").strip().lower()

    # Bundled fonts (api/fonts/, OFL-licensed Amiri) are preferred over any
    # system font so exports render identically on hosts without Arabic
    # fonts installed (where the old fallback was Helvetica, which has no
    # Arabic glyphs at all). Amiri is listed first because it covers BOTH
    # Latin and Arabic *presentation forms* (the codepoints produced by
    # arabic_reshaper): Noto Sans/Naskh Arabic have no Latin glyphs, and
    # Cairo has no Arabic presentation forms, so either of those alone
    # forces per-glyph fallback substitution and wrong text widths.
    fonts_dir = os.path.join(here, "fonts")
    if style_key == "bold_friendly":
        local_candidates = [
            os.path.join(fonts_dir, "Amiri-Bold.ttf"),
            os.path.join(fonts_dir, "Amiri-Regular.ttf"),
            os.path.join(fonts_dir, "Cairo-Bold.ttf"),
            os.path.join(fonts_dir, "NotoSansArabic-Bold.ttf"),
        ]
    elif style_key == "clean_sans":
        local_candidates = [
            os.path.join(fonts_dir, "Amiri-Bold.ttf" if bold else "Amiri-Regular.ttf"),
            os.path.join(fonts_dir, "NotoSansArabic-Bold.ttf" if bold else "NotoSansArabic-Regular.ttf"),
            os.path.join(fonts_dir, "Cairo-Bold.ttf" if bold else "Cairo-Regular.ttf"),
        ]
    else:
        local_candidates = [
            os.path.join(fonts_dir, "Amiri-Bold.ttf" if bold else "Amiri-Regular.ttf"),
            os.path.join(fonts_dir, "Cairo-Bold.ttf" if bold else "Cairo-Regular.ttf"),
            os.path.join(fonts_dir, "NotoSansArabic-Bold.ttf" if bold else "NotoSansArabic-Regular.ttf"),
            os.path.join(fonts_dir, "NotoNaskhArabic-Regular.ttf"),
        ]
    # Cross-weight bundled fallbacks: a missing Bold file should degrade to
    # the bundled Regular (still Arabic-capable), not to Helvetica.
    local_candidates += [
        os.path.join(fonts_dir, "Amiri-Regular.ttf" if bold else "Amiri-Bold.ttf"),
        os.path.join(fonts_dir, "NotoNaskhArabic-Bold.ttf" if bold else "NotoNaskhArabic-Regular.ttf"),
    ]

    sys_candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )

    seen_paths = set()
    ordered_candidates = []
    for path in local_candidates + sys_candidates:
        if path not in seen_paths:
            seen_paths.add(path)
            ordered_candidates.append(path)

    for path in ordered_candidates:
        if os.path.exists(path):
            try:
                return fitz.Font(fontfile=path)
            except Exception:
                continue
        # Bundled fonts ship as base64 text next to where the .ttf would be.
        b64_path = path + ".b64"
        if os.path.exists(b64_path):
            try:
                return fitz.Font(fontbuffer=_bundled_font_bytes(b64_path))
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
    cfg = settings if isinstance(settings, dict) else {}
    solved = _safe_bool(solved, False)
    if isinstance(questions, dict):
        questions = [questions]
    elif not isinstance(questions, (list, tuple)):
        questions = []
    # Drop non-dict rows instead of crashing on .get() halfway through a job.
    questions = [q for q in questions if isinstance(q, dict)]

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
    correct_underline = _safe_bool(cfg.get("correct_underline"), False)
    show_expl = _safe_bool(cfg.get("show_expl"), True)
    show_category = _safe_bool(cfg.get("show_category"), True)
    opt_style = str(cfg.get("opt_style") or "A")
    font_style = str(cfg.get("font_style") or "clean_sans")

    # Section title (lecture title) styling
    col_sec_bg = _hex_to_rgb(cfg.get("col_sec_bg"), (0.929, 0.941, 0.941))
    col_sec_border = _hex_to_rgb(cfg.get("col_sec_border"), (0.804, 0.835, 0.843))
    col_sec_text = _hex_to_rgb(cfg.get("col_sec_text"), (0.298, 0.353, 0.396))
    sec_font_size = _safe_float(cfg.get("sec_font_size"), 13.5, lo=11.0, hi=22.0)
    sec_bordered = _safe_bool(cfg.get("sec_bordered"), True)

    # Top Cover / Main Heading before Index
    cover_enabled = _safe_bool(cfg.get("cover_enabled"), True)
    cover_title = _sanitize_glyphs(str(cfg.get("cover_title") or bank_name or "Question Bank")).strip()
    cover_subtitle = _sanitize_glyphs(str(cfg.get("cover_subtitle") or "")).strip()
    cover_align = str(cfg.get("cover_align") or "center").strip().lower()  # center | right | left
    cover_size = _safe_float(cfg.get("cover_size"), 19.0, lo=13.0, hi=30.0)
    cover_color = _hex_to_rgb(cfg.get("cover_color"), (0.298, 0.353, 0.396))
    cover_bordered = _safe_bool(cfg.get("cover_bordered"), True)

    # Table of Contents / Index settings
    has_any_titles = any(
        str(q.get("q_type") or "mcq").strip().lower() == "title" for q in questions
    )
    show_index = _safe_bool(cfg.get("show_index"), True) and has_any_titles
    pdf_lang = "ar" if str(cfg.get("lang") or "en").strip().lower() == "ar" else "en"
    index_title = _sanitize_glyphs(str(cfg.get("index_title") or (
        "فهرس المحاضرات" if pdf_lang == "ar" else "Table of Contents"))).strip()

    # Custom headings placed before specific question numbers
    custom_headings = cfg.get("custom_headings")
    if not isinstance(custom_headings, (list, tuple)):
        custom_headings = []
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
            cover_size = _safe_float(ch.get("font_size"), cover_size, lo=13.0, hi=30.0)
            cover_color = _hex_to_rgb(ch.get("color"), cover_color)
            cover_bordered = _safe_bool(ch.get("bordered"), cover_bordered)

    raw_body_font = _safe_float(cfg.get("body_font"), 13.0, lo=5.0, hi=40.0)
    body_size = max(10.0, min(17.5, raw_body_font * 0.92))
    opt_size = max(9.5, body_size - 0.3)
    expl_size = max(9.0, body_size - 1.2)
    cat_size = max(8.0, body_size - 2.6)
    line_height = body_size * 1.48
    opt_line_height = opt_size * 1.44
    expl_line_height = expl_size * 1.40

    gap_q_opts = max(6.0, min(22.0, _safe_float(cfg.get("gap_q_opts"), 10.0, lo=0.0, hi=60.0) * 0.85))
    gap_opts = max(4.0, min(16.0, _safe_float(cfg.get("gap_opts"), 6.0, lo=0.0, hi=60.0) * 0.85))
    gap_questions = max(8.0, min(26.0, _safe_float(cfg.get("gap_questions"), 13.0, lo=0.0, hi=60.0) * 0.85))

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

    # Shape batching: Page.draw_* creates a fresh Shape and commits it
    # per call; commit re-wraps the whole page content stream, so cost
    # grows quadratically with drawings per page (profiled: 1856 shapes
    # for 200 questions, ~half the export time). Queue consecutive
    # drawings into ONE Shape per page and flush before any text write
    # (preserving exact z-order) and before page/doc assembly. The
    # emitted path/fill/stroke operators are identical.
    _pending_shapes: Dict[int, Tuple[fitz.Page, Any]] = {}

    def _shape_for(pg: fitz.Page):
        entry = _pending_shapes.get(id(pg))
        if entry is None or entry[0] is not pg:
            entry = (pg, pg.new_shape())
            _pending_shapes[id(pg)] = entry
        return entry[1]

    def _flush_shape(pg: fitz.Page) -> None:
        entry = _pending_shapes.pop(id(pg), None)
        if entry is not None and entry[0] is pg:
            entry[1].commit(True)

    def _flush_all_shapes() -> None:
        pages = []
        for pg, _shape in list(_pending_shapes.values()):
            if pg not in pages:
                pages.append(pg)
        for pg, _items in list(_pending_text.values()):
            if pg not in pages:
                pages.append(pg)
        for pg, _tw, _color in list(_grouped_text.values()):
            if pg not in pages:
                pages.append(pg)
        for pg in pages:
            _flush_page(pg)

    _pdf_h = 841.8900146484375  # Shape ipctm height (float32 mediabox)
    _fmt = getattr(fitz, "_format_g", lambda v: f"{v:.10g}")

    def _color_op(color, stroke: bool) -> str:
        if color is None:
            return ""
        vals = " ".join(_fmt(float(c)) for c in color)
        if len(color) == 1:
            return f"{vals} {'G' if stroke else 'g'} "
        return f"{vals} {'RG' if stroke else 'rg'} "

    def _raw_op(pg, path: str, color, fill, width, close: bool = True) -> None:
        # Same operators Shape.finish emits, built directly: the
        # Point/Matrix transform machinery per vertex was the export
        # hot spot after shape batching (profiled ~0.9s/200 questions).
        if width == 0:
            color = None
        elif color is None:
            width = 0
        parts = ["\nq\n", path]
        if width not in (1, 0):
            parts.append(f"{_fmt(float(width))} w\n")
        if close:
            parts.append("h\n")
        if color is not None:
            parts.append(_color_op(color, True))
        if fill is not None:
            parts.append(_color_op(fill, False))
            parts.append("B\n" if color is not None else "f\n")
        else:
            parts.append("S\n")
        parts.append("Q\n")
        _shape_for(pg).totalcont += "".join(parts)

    _KAPPA = 0.55228474983

    def _draw_rect(pg, rect, color=(0,), fill=None, width=1, radius=None):
        x0, y0, x1, y1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
        if radius is None:
            path = (f"{_fmt(x0)} {_fmt(_pdf_h - y1)} "
                    f"{_fmt(x1 - x0)} {_fmt(y1 - y0)} re\n")
            _raw_op(pg, path, color, fill, width)
            return
        d = min(x1 - x0, y1 - y0) * float(radius)
        k = d * _KAPPA
        # Rounded rect, same vertex/control sequence as Shape.draw_rect
        # (y flipped into PDF coordinates).
        path = (
            f"{_fmt(x0)} {_fmt(_pdf_h - y0 - d)} m\n"
            f"{_fmt(x0)} {_fmt(_pdf_h - y1 + d)} l\n"
            f"{_fmt(x0)} {_fmt(_pdf_h - y1 + d - k)} {_fmt(x0 + d - k)} {_fmt(_pdf_h - y1)} {_fmt(x0 + d)} {_fmt(_pdf_h - y1)} c\n"
            f"{_fmt(x1 - d)} {_fmt(_pdf_h - y1)} l\n"
            f"{_fmt(x1 - d + k)} {_fmt(_pdf_h - y1)} {_fmt(x1)} {_fmt(_pdf_h - y1 + d - k)} {_fmt(x1)} {_fmt(_pdf_h - y1 + d)} c\n"
            f"{_fmt(x1)} {_fmt(_pdf_h - y0 - d)} l\n"
            f"{_fmt(x1)} {_fmt(_pdf_h - y0 - d + k)} {_fmt(x1 - d + k)} {_fmt(_pdf_h - y0)} {_fmt(x1 - d)} {_fmt(_pdf_h - y0)} c\n"
            f"{_fmt(x0 + d)} {_fmt(_pdf_h - y0)} l\n"
            f"{_fmt(x0 + d - k)} {_fmt(_pdf_h - y0)} {_fmt(x0)} {_fmt(_pdf_h - y0 - d + k)} {_fmt(x0)} {_fmt(_pdf_h - y0 - d)} c\n"
        )
        _raw_op(pg, path, color, fill, width)

    def _draw_circle(pg, center, radius, color=(0,), fill=None, width=1):
        cx, cy, r = float(center.x), float(center.y), float(radius)
        k = r * _KAPPA
        top, bottom = _pdf_h - cy + r, _pdf_h - cy - r
        mid = _pdf_h - cy
        path = (
            f"{_fmt(cx - r)} {_fmt(mid)} m\n"
            f"{_fmt(cx - r)} {_fmt(mid - k)} {_fmt(cx - k)} {_fmt(bottom)} {_fmt(cx)} {_fmt(bottom)} c\n"
            f"{_fmt(cx + k)} {_fmt(bottom)} {_fmt(cx + r)} {_fmt(mid - k)} {_fmt(cx + r)} {_fmt(mid)} c\n"
            f"{_fmt(cx + r)} {_fmt(mid + k)} {_fmt(cx + k)} {_fmt(top)} {_fmt(cx)} {_fmt(top)} c\n"
            f"{_fmt(cx - k)} {_fmt(top)} {_fmt(cx - r)} {_fmt(mid + k)} {_fmt(cx - r)} {_fmt(mid)} c\n"
        )
        _raw_op(pg, path, color, fill, width)

    def _draw_line(pg, p1, p2, color=(0,), width=1):
        path = (f"{_fmt(float(p1.x))} {_fmt(_pdf_h - float(p1.y))} m\n"
                f"{_fmt(float(p2.x))} {_fmt(_pdf_h - float(p2.y))} l\n")
        _raw_op(pg, path, color, None, width, close=False)

    _pending_text: Dict[int, Tuple[fitz.Page, list]] = {}
    _grouped_text: Dict[Tuple[int, Tuple[float, ...]], Tuple[fitz.Page, Any, Tuple[float, ...]]] = {}

    def _flush_page(pg: fitz.Page) -> None:
        _flush_shape(pg)
        for key in [k for k, v in _grouped_text.items() if v[0] is pg]:
            _, tw, color = _grouped_text.pop(key)
            tw.write_text(pg, color=color)
        entry = _pending_text.pop(id(pg), None)
        if entry is not None and entry[0] is pg:
            for tw, color in entry[1]:
                tw.write_text(pg, color=color)

    def _flush_old_pages(current: fitz.Page) -> None:
        pages = []
        for pg, _shape in _pending_shapes.values():
            if pg is not current and pg not in pages:
                pages.append(pg)
        for pg, _items in _pending_text.values():
            if pg is not current and pg not in pages:
                pages.append(pg)
        for pg, _tw, _color in _grouped_text.values():
            if pg is not current and pg not in pages:
                pages.append(pg)
        while len(pages) > 2:
            _flush_page(pages.pop(0))

    def _write_text(tw, pg, color) -> None:
        # Deferred: all shapes on the page commit first (they are card /
        # badge / circle backgrounds), then text paints above them.
        _flush_old_pages(pg)
        entry = _pending_text.get(id(pg))
        if entry is None or entry[0] is not pg:
            entry = (pg, [])
            _pending_text[id(pg)] = entry
        entry[1].append((tw, color))

    def _queue_text(pg, color, pos, text, font, fontsize) -> None:
        """One TextWriter per (page, colour) instead of per line:
        write_text merges page resources on every call."""
        _flush_old_pages(pg)
        key = (id(pg), tuple(color))
        entry = _grouped_text.get(key)
        if entry is None or entry[0] is not pg:
            entry = (pg, fitz.TextWriter(pg.rect), tuple(color))
            _grouped_text[key] = entry
        entry[1].append(pos, text, font=font, fontsize=fontsize)

    _tl_cache: Dict[Tuple[int, float, str], float] = {}

    def _tl(font, text: str, fontsize: float) -> float:
        key = (id(font), fontsize, text)
        width = _tl_cache.get(key)
        if width is None:
            width = font.text_length(text, fontsize=fontsize)
            if len(_tl_cache) > 20000:
                _tl_cache.clear()
            _tl_cache[key] = width
        return width

    def _draw_question_marker(pg: fitz.Page, number: int, y: float, is_ar: bool) -> None:
        text = str(number)
        marker_w = max(24.0, _tl(font_bold, text, 8.5) + 8.0)
        marker_h = 17.0
        x = (
            page_w - margin_x - card_pad_x - marker_w
            if is_ar
            else margin_x + card_pad_x
        )
        _draw_rect(pg, 
            fitz.Rect(x, y, x + marker_w, y + marker_h),
            color=col_q_num,
            fill=col_badge,
            width=0.6,
            radius=0.42,
        )
        text_w = _tl(font_bold, text, 8.5)
        _queue_text(pg, col_badge_text, (x + (marker_w - text_w) / 2.0, y + 11.5), text, font_bold, 8.5)

    clean_bank_name = _sanitize_glyphs(str(bank_name or "Question Bank")).strip()
    bank_is_ar = _is_arabic_dominant(clean_bank_name)
    category_colors = _category_colors(questions)

    def _create_blank_page(target_doc: fitz.Document, show_running: bool = True) -> Tuple[fitz.Page, float]:
        # Page objects expire when the document grows: paint the
        # previous page's queued shapes/text before creating the next.
        _flush_all_shapes()
        pg = target_doc.new_page(width=page_w, height=page_h)
        if col_page_bg != (1.0, 1.0, 1.0):
            _draw_rect(pg, fitz.Rect(0, 0, page_w, page_h), color=None, fill=col_page_bg)
        y_cur = margin_top
        if show_running and running_header_text:
            rh_text = running_header_text
            rh_shaped = _shape_single_line(rh_text)
            while rh_text and _tl(font_reg, rh_shaped, 8.5) > content_w:
                rh_text = rh_text[:-1].rstrip()
                rh_shaped = _shape_single_line(rh_text + "…") if rh_text else ""
            rh_w = _tl(font_reg, rh_shaped, 8.5)
            _queue_text(pg, (0.45, 0.50, 0.58), ((page_w - rh_w) / 2.0, y_cur - 12.0), rh_shaped, font_reg, 8.5)
        return pg, y_cur

    # A "row" is (height, draw_fn) where draw_fn(page, row_top_y) paints that
    # row, or None for a spacer. Boxes (question cards, section titles,
    # headings, cover) are built as rows so a box taller than one page can
    # be split across pages row-by-row instead of being clipped.
    _Row = Tuple[float, Optional[Callable[[fitz.Page, float], None]]]

    def _render_box_rows(
        pg: fitz.Page,
        y_start: float,
        rows: List[_Row],
        draw_bg: Callable[[fitz.Page, fitz.Rect, bool, bool], None],
        pad_top: float,
        pad_bottom: float,
        gap_after: float,
        reserve_after: float = 0.0,
        on_first_segment: Optional[Callable[[fitz.Page, float], None]] = None,
    ) -> Tuple[fitz.Page, float]:
        bottom = page_h - margin_bottom
        usable_h = bottom - margin_top
        rows = list(rows) or [(0.0, None)]
        total_h = pad_top + sum(h for h, _ in rows) + pad_bottom

        def _draw_segment(
            seg_page: fitz.Page,
            seg_y: float,
            seg_rows: List[_Row],
            is_first: bool,
            is_last: bool,
        ) -> float:
            seg_h = pad_top + sum(h for h, _ in seg_rows) + pad_bottom
            if is_first and on_first_segment is not None:
                on_first_segment(seg_page, seg_y)
            draw_bg(
                seg_page,
                fitz.Rect(margin_x, seg_y, page_w - margin_x, seg_y + seg_h),
                is_first,
                is_last,
            )
            row_y = seg_y + pad_top
            for row_h, draw_fn in seg_rows:
                if draw_fn is not None:
                    draw_fn(seg_page, row_y)
                row_y += row_h
            return seg_y + seg_h

        # Fits here (honouring keep-with-next reserve when possible).
        if total_h + reserve_after <= bottom - y_start:
            return pg, _draw_segment(pg, y_start, rows, True, True) + gap_after
        # Fits on a fresh page: move the whole box there rather than split.
        if total_h <= usable_h and y_start > margin_top + 1.0:
            if total_h + reserve_after <= usable_h or total_h > bottom - y_start:
                pg, y_start = _create_blank_page(pg.parent)
                return pg, _draw_segment(pg, y_start, rows, True, True) + gap_after
        if total_h <= bottom - y_start:
            return pg, _draw_segment(pg, y_start, rows, True, True) + gap_after

        # Taller than one page: split across pages. Start on the current
        # page only if a meaningful chunk fits there; otherwise start fresh
        # so we don't leave a one-line orphan segment behind.
        remaining = rows
        is_first = True
        while remaining:
            capacity = bottom - y_start - pad_top - pad_bottom
            if not is_first:
                # Drop spacers that would lead a continuation segment.
                while remaining and remaining[0][1] is None:
                    remaining = remaining[1:]
                if not remaining:
                    break
                capacity = bottom - y_start - pad_top - pad_bottom
            if capacity < 60.0 and y_start > margin_top + 1.0:
                pg, y_start = _create_blank_page(pg.parent)
                continue
            seg_rows: List[_Row] = []
            seg_h = 0.0
            for row in remaining:
                if seg_rows and seg_h + row[0] > capacity:
                    break
                seg_rows.append(row)
                seg_h += row[0]
            remaining = remaining[len(seg_rows):]
            is_last = not remaining
            seg_bottom = _draw_segment(pg, y_start, seg_rows, is_first, is_last)
            is_first = False
            if is_last:
                return pg, seg_bottom + gap_after
            pg, y_start = _create_blank_page(pg.parent)
        return pg, y_start

    def _aligned_x(align: str, text_w: float, is_ar: bool, inset: float) -> float:
        if align == "center":
            return (page_w - text_w) / 2.0
        if align == "left" or (align not in ("right", "center") and not is_ar):
            return margin_x + inset
        return page_w - margin_x - inset - text_w

    def _text_row(
        shaped: str,
        font: fitz.Font,
        size: float,
        line_h: float,
        color: Tuple[float, float, float],
        x_for_width: Callable[[float], float],
        baseline_offset: Optional[float] = None,
    ) -> _Row:
        offset = size * 0.9 if baseline_offset is None else baseline_offset

        def _draw(pg: fitz.Page, row_y: float, _s=shaped, _f=font, _sz=size,
                  _c=color, _x=x_for_width, _o=offset) -> None:
            _queue_text(pg, _c, (_x(_tl(_f, _s, _sz)), row_y + _o), _s, _f, _sz)

        return (line_h, _draw)

    def _draw_cover_block(pg: fitz.Page, y_start: float) -> Tuple[fitz.Page, float]:
        if not cover_enabled or not cover_title:
            return pg, y_start
        c_is_ar = _is_arabic_dominant(cover_title)
        title_lines = _wrap_text(cover_title, font_bold, cover_size, content_w - 28.0)
        sub_sz = max(10.0, cover_size * 0.65)
        sub_lines = _wrap_text(cover_subtitle, font_reg, sub_sz, content_w - 28.0) if cover_subtitle else []

        t_lh = cover_size * 1.38
        s_lh = sub_sz * 1.38
        rows: List[_Row] = [
            _text_row(
                _shape_single_line(ln), font_bold, cover_size, t_lh, cover_color,
                lambda w: _aligned_x(cover_align, w, c_is_ar, 14.0),
            )
            for ln in title_lines
        ]
        if sub_lines:
            rows.append((6.0, None))
            rows += [
                _text_row(
                    _shape_single_line(ln), font_reg, sub_sz, s_lh,
                    (0.32, 0.38, 0.46),
                    lambda w: _aligned_x(cover_align, w, c_is_ar, 14.0),
                )
                for ln in sub_lines
            ]

        def _cover_bg(seg_pg: fitz.Page, rect: fitz.Rect, is_first: bool, is_last: bool) -> None:
            if cover_bordered:
                _draw_rect(seg_pg, rect, color=cover_color, fill=col_sec_bg, width=1.2, radius=0.08)
            elif is_last:
                _draw_line(seg_pg, 
                    fitz.Point(margin_x, rect.y1),
                    fitz.Point(page_w - margin_x, rect.y1),
                    color=cover_color,
                    width=1.4,
                )

        return _render_box_rows(
            pg, y_start, rows, _cover_bg,
            pad_top=13.0, pad_bottom=9.0, gap_after=14.0,
        )

    def _draw_custom_heading_box(
        pg: fitz.Page,
        y_start: float,
        ch: Dict[str, Any],
    ) -> Tuple[fitz.Page, float]:
        h_txt = _sanitize_glyphs(str(ch.get("text") or "")).strip()
        if not h_txt:
            return pg, y_start
        h_sub = _sanitize_glyphs(str(ch.get("subtitle") or "")).strip()
        h_sz = _safe_float(ch.get("font_size"), 14.5, lo=11.0, hi=26.0)
        h_col = _hex_to_rgb(ch.get("color"), col_sec_text)
        h_align = str(ch.get("align") or "center").strip().lower()
        h_border = _safe_bool(ch.get("bordered"), False)
        h_is_ar = _is_arabic_dominant(h_txt)

        lines = _wrap_text(h_txt, font_bold, h_sz, content_w - 24.0)
        sub_sz = max(9.5, h_sz * 0.72)
        sub_lines = _wrap_text(h_sub, font_reg, sub_sz, content_w - 24.0) if h_sub else []
        lh = h_sz * 1.38
        slh = sub_sz * 1.35
        rows: List[_Row] = [
            _text_row(
                _shape_single_line(ln), font_bold, h_sz, lh, h_col,
                lambda w: _aligned_x(h_align, w, h_is_ar, 12.0),
                baseline_offset=h_sz * 0.88,
            )
            for ln in lines
        ]
        if sub_lines:
            rows.append((3.0, None))
            rows += [
                _text_row(
                    _shape_single_line(ln), font_reg, sub_sz, slh,
                    (0.35, 0.42, 0.50),
                    lambda w: _aligned_x(h_align, w, h_is_ar, 12.0),
                    baseline_offset=sub_sz * 0.88,
                )
                for ln in sub_lines
            ]

        def _heading_bg(seg_pg: fitz.Page, rect: fitz.Rect, is_first: bool, is_last: bool) -> None:
            if h_border:
                _draw_rect(seg_pg, 
                    rect, color=h_col, fill=col_sec_bg, width=0.9, radius=0.08,
                )

        # reserve_after keeps the heading on the same page as (at least the
        # start of) the question it introduces, when that is possible.
        return _render_box_rows(
            pg, y_start, rows, _heading_bg,
            pad_top=8.0, pad_bottom=10.0, gap_after=10.0, reserve_after=110.0,
        )

    # --- Shared question-card row builders (used by MCQ + written) ---
    def _category_badge(cat_raw: str):
        """Return (badge_width, shaped_text, bg, fg); width 0 = no badge."""
        if not (show_category and cat_raw):
            return 0.0, "", col_badge, col_badge_text
        bg, fg = category_colors.get(cat_raw.casefold(), (col_badge, col_badge_text))
        # Cap the pill width so a very long category cannot push the
        # question text (or the pill itself) off the page.
        max_badge_w = inner_w * 0.45
        text = cat_raw
        shaped = _shape_single_line(text)
        while text and _tl(font_bold, shaped, cat_size) + 16.0 > max_badge_w:
            text = text[:-1].rstrip()
            shaped = _shape_single_line(text + "…") if text else ""
        if not text:
            return 0.0, "", bg, fg
        return _tl(font_bold, shaped, cat_size) + 16.0, shaped, bg, fg

    def _question_rows(q_shaped_lines: List[str], q_is_ar: bool) -> List[_Row]:
        if not q_shaped_lines:
            return [(line_height, None)]
        rows: List[_Row] = []
        for line_str in q_shaped_lines:
            def _draw(pg: fitz.Page, row_y: float, _s=line_str) -> None:
                if q_is_ar:
                    lw = _tl(font_reg, _s, body_size)
                    lx = page_w - margin_x - card_pad_x - question_marker_w - lw
                else:
                    lx = margin_x + card_pad_x + question_marker_w
                _queue_text(pg, col_text, (lx, row_y + body_size), _s, font_reg, body_size)

            rows.append((line_height, _draw))
        return rows

    def _explanation_rows(expl_lines: List[str], expl_is_ar: bool,
                          first_extra_top: float = 7.0) -> List[_Row]:
        if not expl_lines:
            return []
        rows: List[_Row] = []
        for e_i, e_str in enumerate(expl_lines):
            # Divider is glued to the first explanation line so a page
            # split never strands the rule at the bottom of a page.
            extra_top = first_extra_top if e_i == 0 else 0.0

            def _draw(pg: fitz.Page, row_y: float, _s=e_str, _first=(e_i == 0),
                      _extra=extra_top) -> None:
                text_top = row_y
                if _first:
                    _draw_line(pg, 
                        fitz.Point(margin_x + card_pad_x, row_y + _extra - 5.0),
                        fitz.Point(page_w - margin_x - card_pad_x, row_y + _extra - 5.0),
                        color=col_card_border,
                        width=0.6,
                    )
                    text_top = row_y + _extra
                if expl_is_ar:
                    ew = _tl(font_reg, _s, expl_size)
                    ex_x = page_w - margin_x - card_pad_x - ew
                else:
                    ex_x = margin_x + card_pad_x
                _queue_text(pg, (0.30, 0.35, 0.42), (ex_x, text_top + expl_size), _s, font_reg, expl_size)

            rows.append((expl_line_height + extra_top, _draw))
        rows.append((1.0, None))
        return rows

    def _render_card(
        pg: fitz.Page,
        y_start: float,
        rows: List[_Row],
        number: int,
        q_is_ar: bool,
        badge,
    ) -> Tuple[fitz.Page, float]:
        badge_w, badge_shaped, badge_bg, badge_fg = badge

        def _card_bg(seg_pg: fitz.Page, rect: fitz.Rect, is_first: bool, is_last: bool) -> None:
            _draw_rect(seg_pg, 
                rect, color=col_card_border, fill=col_card_bg, width=0.9, radius=0.06,
            )
            if not is_first:
                return
            _draw_question_marker(seg_pg, number, rect.y0 + card_pad_y, q_is_ar)
            if badge_w > 0:
                pill_h = cat_size + 6.0
                if q_is_ar:
                    px = margin_x + card_pad_x
                else:
                    px = page_w - margin_x - card_pad_x - badge_w
                py = rect.y0 + card_pad_y + 1.0
                _draw_rect(seg_pg, 
                    fitz.Rect(px, py, px + badge_w, py + pill_h),
                    color=badge_fg, fill=badge_bg, width=0.6, radius=0.4,
                )
                _queue_text(seg_pg, badge_fg, (px + 8.0, py + cat_size + 1.5), badge_shaped, font_bold, cat_size)

        return _render_box_rows(
            pg, y_start, rows, _card_bg,
            pad_top=card_pad_y, pad_bottom=card_pad_y, gap_after=gap_questions,
        )

    # --- STEP 1: Render questions & section titles into content_doc to capture exact page numbers & Y positions ---
    content_doc = fitz.open()
    page, cur_y = _create_blank_page(content_doc, show_running=False)
    if not show_index:
        page, cur_y = _draw_cover_block(page, cur_y)

    toc_entries: List[Dict[str, Any]] = []
    q_num = 0

    item_idx = 0
    while item_idx < len(questions):
        item = questions[item_idx]
        q_type = str(item.get("q_type") or "mcq").strip().lower()

        # Lecture / Section Titles. Consecutive titles form a run: every
        # title in the run is rendered (and gets its own TOC entry), and
        # when the whole run fits on one page it is kept together instead
        # of stranding its first title at the bottom of the previous page.
        if q_type == "title":
            run = []
            while item_idx < len(questions):
                candidate = questions[item_idx]
                if str(candidate.get("q_type") or "mcq").strip().lower() != "title":
                    break
                sec_raw = _sanitize_glyphs(str(candidate.get("question") or "")).strip()
                item_idx += 1
                if sec_raw:
                    sec_lines = _wrap_text(sec_raw, font_bold, sec_font_size, content_w - 32.0)
                    run.append((sec_raw, sec_lines))
            if not run:
                continue

            sec_lh = sec_font_size * 1.42
            title_heights = [22.0 + max(1, len(lines)) * sec_lh for _, lines in run]
            run_h = sum(title_heights) + gap_questions * (len(run) - 1)
            has_question_after = item_idx < len(questions)
            keep_with_next = 110.0 if has_question_after else 0.0
            usable_h = (page_h - margin_bottom) - margin_top
            if (
                run_h + keep_with_next <= usable_h
                and cur_y + run_h + keep_with_next > (page_h - margin_bottom)
                and cur_y > margin_top + 1.0
            ):
                page, cur_y = _create_blank_page(content_doc)

            for run_pos, (sec_raw, sec_lines) in enumerate(run):
                rows = [
                    _text_row(
                        _shape_single_line(ln), font_bold, sec_font_size, sec_lh,
                        col_sec_text,
                        lambda w: (page_w - w) / 2.0,
                        baseline_offset=sec_font_size * 0.88,
                    )
                    for ln in sec_lines
                ] or [(sec_lh, None)]

                def _sec_bg(seg_pg: fitz.Page, rect: fitz.Rect,
                            is_first: bool, is_last: bool) -> None:
                    if sec_bordered:
                        _draw_rect(seg_pg, 
                            rect, color=col_sec_border, fill=col_sec_bg,
                            width=1.1, radius=0.14,
                        )
                    else:
                        _draw_rect(seg_pg, rect, color=None, fill=col_sec_bg, radius=0.14)
                    # Accent side bars for visual polish
                    _draw_rect(seg_pg, 
                        fitz.Rect(margin_x, rect.y0 + 4.0, margin_x + 3.5, rect.y1 - 4.0),
                        color=None, fill=col_q_num, radius=0.5,
                    )
                    _draw_rect(seg_pg, 
                        fitz.Rect(page_w - margin_x - 3.5, rect.y0 + 4.0,
                                  page_w - margin_x, rect.y1 - 4.0),
                        color=None, fill=col_q_num, radius=0.5,
                    )

                def _record_toc(seg_pg: fitz.Page, seg_y: float,
                                _title=sec_raw) -> None:
                    toc_entries.append({
                        "title": _title,
                        "content_page_idx": len(content_doc) - 1,
                        "y": max(margin_top, seg_y - 6.0),
                        "q_count": 0,
                    })

                if run_pos < len(run) - 1:
                    # Keep adjacent titles together when the run fits a page.
                    reserve = (
                        title_heights[run_pos + 1] + gap_questions
                        if run_h <= usable_h else 0.0
                    )
                else:
                    reserve = keep_with_next
                page, cur_y = _render_box_rows(
                    page, cur_y, rows, _sec_bg,
                    pad_top=11.0, pad_bottom=11.0, gap_after=gap_questions,
                    reserve_after=reserve, on_first_segment=_record_toc,
                )
            continue

        item_idx += 1
        q_num += 1
        if toc_entries:
            toc_entries[-1]["q_count"] += 1

        if q_num in headings_before_q:
            for ch in headings_before_q[q_num]:
                page, cur_y = _draw_custom_heading_box(page, cur_y, ch)

        q_raw = _clean_question_text(item.get("question", ""))
        cat_raw = _sanitize_glyphs(str(item.get("category") or "")).strip()
        expl_raw = _sanitize_glyphs(str(item.get("explanation") or "")).strip()
        badge = _category_badge(cat_raw)
        cat_badge_w = badge[0]
        q_avail_w = inner_w - question_marker_w - (cat_badge_w + 8.0 if cat_badge_w > 0 else 0.0)

        if q_type == "written":
            q_is_ar = _is_arabic_dominant(q_raw)
            q_shaped_lines = [
                _shape_single_line(ln)
                for ln in _wrap_text(q_raw, font_reg, body_size, max(120.0, q_avail_w))
            ]
            rows = _question_rows(q_shaped_lines, q_is_ar)

            w_ans_raw = _sanitize_glyphs(str(item.get("written_answer") or "")).strip()
            if solved and w_ans_raw:
                ans_is_ar = _is_arabic_dominant(w_ans_raw) or q_is_ar
                prefix_lbl = "الإجابة: " if pdf_lang == "ar" else "Answer: "
                ans_lines = [
                    _shape_single_line(ln)
                    for ln in _wrap_text(
                        prefix_lbl + w_ans_raw, font_reg, opt_size, inner_w - 16.0,
                    )
                ]
                for a_i, a_str in enumerate(ans_lines):
                    is_first_ans = a_i == 0
                    is_last_ans = a_i == len(ans_lines) - 1
                    # 6pt gap before the answer box is glued to its first
                    # row so a split cannot strand the box alone.
                    pad_in_row = (11.0 if is_first_ans else 0.0) + (5.0 if is_last_ans else 0.0)

                    def _draw_ans(pg: fitz.Page, row_y: float, _s=a_str,
                                  _first=is_first_ans, _last=is_last_ans,
                                  _pad=pad_in_row, _ar=ans_is_ar) -> None:
                        box_x0 = margin_x + card_pad_x
                        box_x1 = page_w - margin_x - card_pad_x
                        box_top = row_y + (6.0 if _first else 0.0)
                        _draw_rect(pg, 
                            fitz.Rect(box_x0, box_top, box_x1,
                                      row_y + opt_line_height + _pad),
                            color=None, fill=(0.969, 0.973, 0.973),
                        )
                        _draw_line(pg, fitz.Point(box_x0, box_top),
                                     fitz.Point(box_x0, row_y + opt_line_height + _pad),
                                     color=col_card_border, width=0.8)
                        _draw_line(pg, fitz.Point(box_x1, box_top),
                                     fitz.Point(box_x1, row_y + opt_line_height + _pad),
                                     color=col_card_border, width=0.8)
                        if _first:
                            _draw_line(pg, fitz.Point(box_x0, box_top),
                                         fitz.Point(box_x1, box_top),
                                         color=col_card_border, width=0.8)
                        if _last:
                            _draw_line(pg, 
                                fitz.Point(box_x0, row_y + opt_line_height + _pad),
                                fitz.Point(box_x1, row_y + opt_line_height + _pad),
                                color=col_card_border, width=0.8,
                            )
                        text_top = row_y + (11.0 if _first else 0.0)
                        if _ar:
                            aw = _tl(font_reg, _s, opt_size)
                            ax = page_w - margin_x - card_pad_x - 8.0 - aw
                        else:
                            ax = margin_x + card_pad_x + 8.0
                        _queue_text(pg, col_answer, (ax, text_top + opt_size), _s, font_reg, opt_size)

                    rows.append((opt_line_height + pad_in_row, _draw_ans))

            if solved and show_expl and expl_raw:
                expl_is_ar = _is_arabic_dominant(expl_raw) or q_is_ar
                expl_lines = [
                    _shape_single_line(ln)
                    for ln in _wrap_text(expl_raw, font_reg, expl_size, inner_w)
                ]
                rows += _explanation_rows(
                    expl_lines, expl_is_ar,
                    first_extra_top=9.0 if (solved and w_ans_raw) else 7.0,
                )

            page, cur_y = _render_card(page, cur_y, rows, q_num, q_is_ar, badge)
            continue

        # Standard MCQ rendering (no "MCQ" label printed)
        raw_opts = item.get("options")
        if isinstance(raw_opts, str) and raw_opts.strip():
            raw_opts = [raw_opts]
        if not isinstance(raw_opts, (list, tuple)) or not raw_opts:
            raw_opts = [item.get("opt1", ""), item.get("opt2", ""),
                        item.get("opt3", ""), item.get("opt4", "")]
        opts = []
        for opt_value in raw_opts:
            if opt_value is None:
                continue
            opt_text = _sanitize_glyphs(str(opt_value)).strip()
            if opt_text and opt_text != "-":
                opts.append(opt_text)
        q_is_ar = _is_arabic_dominant(q_raw) or (
            not _LATIN_CHAR_RE.search(q_raw)
            and any(_is_arabic_dominant(o) for o in opts)
        )
        c_idx = _safe_int(item.get("correct_idx"), 0)
        if not 0 <= c_idx < len(opts):
            c_idx = -1  # unknown/out-of-range: highlight nothing

        q_shaped_lines = [
            _shape_single_line(ln)
            for ln in _wrap_text(q_raw, font_reg, body_size, max(120.0, q_avail_w))
        ]
        rows = _question_rows(q_shaped_lines, q_is_ar)
        if not opts:
            rows.append((gap_q_opts, None))
        # Gaps are glued to the following option's first row so a page
        # split never leaves a bare gap (or the question) at a page bottom.
        pending_gap = gap_q_opts

        badge_col_w = 26.0
        for o_i, o_val in enumerate(opts):
            letter = _shape_single_line(_option_label(o_i, opt_style, is_ar=q_is_ar))
            is_corr = solved and (o_i == c_idx)
            f_use = font_bold if is_corr else font_reg
            o_is_ar = _is_arabic_dominant(o_val) or (
                q_is_ar and not _LATIN_CHAR_RE.search(o_val)
            )
            o_shaped_lines = [
                _shape_single_line(ln)
                for ln in _wrap_text(o_val, f_use, opt_size, inner_w - badge_col_w)
            ] or [""]
            for l_idx, l_str in enumerate(o_shaped_lines):
                is_first_line = l_idx == 0
                row_gap = pending_gap if is_first_line else 0.0

                def _draw_opt(pg: fitz.Page, row_y: float, _s=l_str,
                              _first=is_first_line, _corr=is_corr,
                              _font=f_use, _letter=letter, _gap=row_gap,
                              _ar=(q_is_ar or o_is_ar)) -> None:
                    row_y = row_y + _gap
                    if _first:
                        circle_cx = (
                            page_w - margin_x - card_pad_x - 8.5
                            if _ar else margin_x + card_pad_x + 8.5
                        )
                        circle_cy = row_y + opt_size * 0.65
                        circle_fill = col_answer if _corr else col_badge
                        circle_txt_col = (1.0, 1.0, 1.0) if _corr else col_badge_text
                        _draw_circle(pg, 
                            fitz.Point(circle_cx, circle_cy), 8.0,
                            color=None, fill=circle_fill,
                        )
                        lw_let = _tl(font_bold, _letter, 8.0)
                        _queue_text(pg, circle_txt_col, (circle_cx - lw_let / 2.0, circle_cy + 2.7), _letter, font_bold, 8.0)
                    if _s:
                        if _ar:
                            lw = _tl(_font, _s, opt_size)
                            ox = page_w - margin_x - card_pad_x - badge_col_w - lw
                        else:
                            ox = margin_x + card_pad_x + badge_col_w
                        oy = row_y + opt_size
                        _queue_text(pg, col_answer if _corr else col_text, (ox, oy), _s, _font, opt_size)
                        if _corr and correct_underline:
                            uw = _tl(_font, _s, opt_size)
                            _draw_line(pg, 
                                fitz.Point(ox, oy + 2.2),
                                fitz.Point(ox + uw, oy + 2.2),
                                color=col_answer, width=1.0,
                            )

                rows.append((opt_line_height + row_gap, _draw_opt))
            pending_gap = gap_opts

        if solved and show_expl and expl_raw:
            expl_is_ar = _is_arabic_dominant(expl_raw) or (
                q_is_ar and not _LATIN_CHAR_RE.search(expl_raw)
            )
            expl_lines = [
                _shape_single_line(ln)
                for ln in _wrap_text(expl_raw, font_reg, expl_size, inner_w)
            ]
            rows += _explanation_rows(expl_lines, expl_is_ar)

        page, cur_y = _render_card(page, cur_y, rows, q_num, q_is_ar, badge)

    # --- STEP 2: Build Cover + Structured Table of Contents (Index Table) if enabled ---
    final_doc = fitz.open()
    link_specs: List[Dict[str, Any]] = []

    if show_index and toc_entries:
        idx_page, iy = _create_blank_page(final_doc, show_running=False)
        idx_page, iy = _draw_cover_block(idx_page, iy)

        idx_is_ar = pdf_lang == "ar"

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
                _draw_rect(pg, 
                    fitz.Rect(tbl_x0, y_pos, tbl_x1, y_pos + banner_h),
                    color=col_q_num,
                    fill=col_q_num,
                    width=0.8,
                    radius=0.12,
                )
                ih_text = index_title
                ih_shaped = _shape_single_line(ih_text)
                ih_sz = 11.5
                # Shrink, then truncate, so a long index title cannot
                # overflow the banner / page.
                while (
                    _tl(font_bold, ih_shaped, ih_sz) > tbl_w - 16.0
                    and ih_sz > 7.0
                ):
                    ih_sz -= 0.5
                while (
                    ih_text
                    and _tl(font_bold, ih_shaped, ih_sz) > tbl_w - 16.0
                ):
                    ih_text = ih_text[:-1].rstrip()
                    ih_shaped = _shape_single_line(ih_text + "…") if ih_text else ""
                ih_w = _tl(font_bold, ih_shaped, ih_sz)
                _queue_text(pg, (1.0, 1.0, 1.0), ((page_w - ih_w) / 2.0, y_pos + 18.0), ih_shaped, font_bold, ih_sz)
                y_pos += banner_h + 6.0

            # Table Column Header Row
            th_h = 25.0
            th_rect = fitz.Rect(tbl_x0, y_pos, tbl_x1, y_pos + th_h)
            _draw_rect(pg, th_rect, color=col_sec_border, fill=col_sec_bg, width=0.85)

            for dx in dividers:
                _draw_line(pg, 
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
                lw = _tl(font_bold, sh, 9.2)
                if align == "center":
                    tx = cx0 + ((cx1 - cx0) - lw) / 2.0
                elif align == "right":
                    tx = cx1 - 10.0 - lw
                else:
                    tx = cx0 + 10.0
                htw.append((tx, y_pos + 16.2), sh, font=font_bold, fontsize=9.2)
            _write_text(htw, pg, col_sec_text)

            return y_pos + th_h

        iy = _draw_index_banner_and_header(idx_page, iy, include_banner=True)

        row_font_sz = 9.5
        row_lh = 14.0
        cell_pad_x = 10.0

        # A TOC row must fit on one page (with the repeated header); the
        # full title is still rendered in the body, so cap + ellipsize here.
        max_toc_lines = max(
            1,
            int(((page_h - margin_bottom) - margin_top - 25.0 - 10.0) // row_lh),
        )
        for t_idx, entry in enumerate(toc_entries, start=1):
            t_lines = _wrap_text(entry["title"], font_bold, row_font_sz, col_title_w - 2 * cell_pad_x)
            if len(t_lines) > max_toc_lines:
                t_lines = t_lines[:max_toc_lines]
                t_lines[-1] = t_lines[-1].rstrip() + " …"
            row_h = max(25.0, len(t_lines) * row_lh + 10.0)

            if iy + row_h > (page_h - margin_bottom):
                idx_page, iy = _create_blank_page(final_doc, show_running=False)
                iy = _draw_index_banner_and_header(idx_page, iy, include_banner=False)

            row_rect = fitz.Rect(tbl_x0, iy, tbl_x1, iy + row_h)
            row_fill = col_card_bg if (t_idx % 2 == 1) else col_page_bg
            _draw_rect(idx_page, row_rect, color=col_card_border, fill=row_fill, width=0.65)

            # Vertical column borders
            for dx in dividers:
                _draw_line(idx_page, 
                    fitz.Point(dx, iy),
                    fitz.Point(dx, iy + row_h),
                    color=col_card_border,
                    width=0.65,
                )

            # Column 1: Serial Number (#)
            n_str = str(t_idx)
            nw = _tl(font_bold, n_str, 9.0)
            ntw = fitz.TextWriter(idx_page.rect)
            ntw.append(
                (c_num_x0 + (col_num_w - nw) / 2.0, iy + (row_h / 2.0) + 3.2),
                n_str,
                font=font_bold,
                fontsize=9.0,
            )
            _write_text(ntw, idx_page, col_badge_text)

            # Column 2: Lecture Title
            title_is_ar = _is_arabic_dominant(entry["title"])
            total_text_h = len(t_lines) * row_lh
            ty = iy + max(13.0, (row_h - total_text_h) / 2.0 + row_font_sz * 0.88)
            ttw = fitz.TextWriter(idx_page.rect)
            for ln in t_lines:
                sh = _shape_single_line(ln)
                lw = _tl(font_bold, sh, row_font_sz)
                if title_is_ar or idx_is_ar:
                    tx = c_title_x1 - cell_pad_x - lw
                else:
                    tx = c_title_x0 + cell_pad_x
                ttw.append((tx, ty), sh, font=font_bold, fontsize=row_font_sz)
                ty += row_lh
            _write_text(ttw, idx_page, col_text)

            # Column 3: Question Count inside this lecture
            q_cnt_str = str(entry.get("q_count", 0))
            qw = _tl(font_reg, q_cnt_str, 9.0)
            qtw = fitz.TextWriter(idx_page.rect)
            qtw.append(
                (c_qs_x0 + (col_qs_w - qw) / 2.0, iy + (row_h / 2.0) + 3.2),
                q_cnt_str,
                font=font_reg,
                fontsize=9.0,
            )
            _write_text(qtw, idx_page, (0.35, 0.42, 0.50))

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
        _flush_all_shapes()
        final_doc.insert_pdf(content_doc)

        # Paint exact destination page numbers into the Page cell and attach clickable internal links
        for spec in link_specs:
            dest_page_0 = index_page_count + spec["content_page_idx"]
            dest_page_1 = dest_page_0 + 1
            pg_txt = str(dest_page_1)
            r = spec["rect"]
            p_pg = final_doc[spec["idx_page_num"]]

            pw = _tl(font_bold, pg_txt, 9.2)
            cell_w = spec["pg_x1"] - spec["pg_x0"]
            ptw = fitz.TextWriter(p_pg.rect)
            ptw.append(
                (spec["pg_x0"] + (cell_w - pw) / 2.0, r.y0 + (r.height / 2.0) + 3.2),
                pg_txt,
                font=font_bold,
                fontsize=9.2,
            )
            _write_text(ptw, p_pg, col_q_num)

            p_pg.insert_link({
                "kind": fitz.LINK_GOTO,
                "from": r,
                "page": dest_page_0,
                "to": fitz.Point(0, spec["target_y"]),
            })
            _flush_all_shapes()
    else:
        _flush_all_shapes()
        final_doc.insert_pdf(content_doc)

    content_doc.close()

    # --- STEP 3: Draw Unified Footers across all pages ---
    def _draw_footer(pg: fitz.Page, p_num: int, total_p: int) -> None:
        progress_x = margin_x + 82.0
        progress_w = page_w - 2 * margin_x - 164.0
        progress_y = page_h - 35.0
        _draw_rect(pg, 
            fitz.Rect(progress_x, progress_y, progress_x + progress_w, progress_y + 3.0),
            color=None,
            fill=col_card_border,
        )
        progress_ratio = p_num / max(1, total_p)
        _draw_rect(pg, 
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
        _draw_line(pg, 
            fitz.Point(margin_x + 8.0, y_line),
            fitz.Point(page_w - margin_x - 8.0, y_line),
            color=col_card_border,
            width=0.6,
        )

        page_badge_str = _shape_single_line(f"{p_num} / {total_p}")
        badge_w = max(46.0, _tl(font_bold, page_badge_str, 8.5) + 18.0)
        badge_h = 16.0
        badge_x = (page_w - badge_w) / 2.0
        badge_y = page_h - 22.0

        badge_rect = fitz.Rect(badge_x, badge_y, badge_x + badge_w, badge_y + badge_h)
        _draw_rect(pg, 
            badge_rect,
            color=col_card_border,
            fill=col_card_bg,
            width=0.7,
            radius=0.45,
        )

        txt_w = _tl(font_bold, page_badge_str, 8.5)
        page_tw = fitz.TextWriter(pg.rect)
        page_tw.append(
            (badge_x + (badge_w - txt_w) / 2.0, badge_y + 11.2),
            page_badge_str,
            font=font_bold,
            fontsize=8.5,
        )
        _write_text(page_tw, pg, col_badge_text)

    total_pages = len(final_doc)
    for p_idx in range(total_pages):
        _draw_footer(final_doc[p_idx], p_idx + 1, total_pages)
        _flush_all_shapes()

    _flush_all_shapes()
    pdf_bytes = final_doc.tobytes(garbage=4, deflate=True, clean=True)
    final_doc.close()
    return pdf_bytes
