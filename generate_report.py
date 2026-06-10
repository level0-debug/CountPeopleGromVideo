"""
Скрипт формирования ежесуточного отчёта КПО «Нева»
о фактической численности персонала и трудозатратах
на сортировочных линиях.

Зависимости:
    pip install python-docx openpyxl matplotlib

Использование:
    python generate_report.py Report_Data_20260303_0900.xlsx
    python generate_report.py Report_Data_20260303_0900.xlsx --output Отчет_2026-03-03.docx
    python generate_report.py Report_Data_20260303_0900.xlsx --start "2026-03-02 09:00" --end "2026-03-03 09:00"
"""

import argparse
import collections
import io
import sys
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker
import openpyxl
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_ALIGN_VERTICAL
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from docx.shared import Pt, RGBColor, Cm, Inches

# ──────────────────────────────────────────────────────────────
# КОНСТАНТЫ
# ──────────────────────────────────────────────────────────────

# Ленты по кабинам
DEFAULT_CABIN_BELTS = {
    1: ["1_1", "1_2", "1_3"],
    2: ["2"],
    3: ["3"],
    4: ["4"],
    5: ["5"],
    6: ["6_1", "6_2", "6_3", "6_4"],
    7: ["7"],
}
# ALL_BELTS = [b for n, belts in CABIN_BELTS.items() if n != 7 for b in belts]

# Часы регламентных перерывов (первый час каждого перерыва)
BREAK_HOURS = {1, 7, 13, 19}

# Пороги критериев К1–К6 для оценки статуса кабины
CRITERIA_THRESHOLDS = {
    "K1_records":  (200, 20),    # (работает>=, частич>=)
    "K2_pm":       (500, 50),
    "K3_session":  (30,  5),
    "K4_max":      (5,   2),
    "K5_avg_work": (2.5, 0.5),
    "K6_sessions": (15,  3),
}

# Названия месяцев (родительный падеж)
MONTHS_RU = {
    1: "января", 2: "февраля",  3: "марта",   4: "апреля",
    5: "мая",    6: "июня",     7: "июля",     8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

# Цвета статусов
STATUS_COLORS = {
    "работает":  {"fill": "E2EFDA", "text": "1A5C2A"},
    "простой":   {"fill": "FCE4D6", "text": "A50000"},
    "частичная": {"fill": "FFF2CC", "text": "7B4A00"},
}


# ──────────────────────────────────────────────────────────────
# 1. ЗАГРУЗКА И ПОДГОТОВКА ДАННЫХ
# ──────────────────────────────────────────────────────────────

def load_xlsx(path: str) -> list[tuple]:
    """Загружает записи из xlsx. Возвращает список (belt, datetime, count)."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        belt, dt_val, count = row
        if belt is None:
            continue
        if isinstance(dt_val, str):
            dt = datetime.strptime(dt_val, "%d.%m.%Y %H:%M")
        else:
            dt = dt_val
        rows.append((belt, dt, int(count or 0)))
    return rows


def filter_period(rows: list, start: datetime, end: datetime) -> list:
    return [(b, dt, c) for b, dt, c in rows if start <= dt <= end]


def build_carry_forward(rows: list, belts: list,
                        start: datetime, end: datetime) -> dict[str, dict]:
    """
    Для каждой ленты строит поминутный ряд методом carry-forward
    (система фиксирует только изменения, а не каждую минуту).
    Возвращает {belt: {minute: count}}.
    """
    belt_records = collections.defaultdict(list)
    for b, dt, c in rows:
        if b in belts:
            belt_records[b].append((dt, c))
    for b in belt_records:
        belt_records[b].sort()

    all_minutes = [
        start + timedelta(minutes=i)
        for i in range(int((end - start).total_seconds() // 60) + 1)
    ]

    result = {}
    for belt in belts:
        recs = belt_records.get(belt, [])
        cf = {}
        last, idx = 0, 0
        for m in all_minutes:
            while idx < len(recs) and recs[idx][0] <= m:
                last = recs[idx][1]
                idx += 1
            cf[m] = last
        result[belt] = cf
    return result


# ──────────────────────────────────────────────────────────────
# 2. РАСЧЁТ СТАТИСТИКИ
# ──────────────────────────────────────────────────────────────

def cabin_totals(cabin_num: int, belt_cf: dict, all_minutes: list,
                 cabin_belts: dict = None) -> dict:
    """Суммарный поминутный ряд по всем лентам кабины."""
    # 🔥 Используем переданную конфигурацию или дефолтную
    CABIN_BELTS = cabin_belts if cabin_belts else DEFAULT_CABIN_BELTS
    belts = CABIN_BELTS.get(cabin_num, [])
    return {m: sum(belt_cf.get(b, {}).get(m, 0) for b in belts) for m in all_minutes}


def compute_sessions(minute_series: dict, break_hours: set,
                     gap_tolerance_min: int = 5) -> list[float]:
    """
    Возвращает список длительностей непрерывных рабочих сессий (мин).
    Сессия — последовательность ненулевых минут в рабочее время с
    разрывами не более gap_tolerance_min.
    """
    work_nz = sorted(
        [(m, v) for m, v in minute_series.items()
         if v > 0 and m.hour not in break_hours]
    )
    if not work_nz:
        return []
    sessions = []
    cs = ce = work_nz[0][0]
    for i in range(1, len(work_nz)):
        gap = (work_nz[i][0] - work_nz[i - 1][0]).total_seconds() / 60
        if gap <= gap_tolerance_min:
            ce = work_nz[i][0]
        else:
            sessions.append((ce - cs).total_seconds() / 60)
            cs = ce = work_nz[i][0]
    sessions.append((ce - cs).total_seconds() / 60)
    return sessions


def apply_criteria(raw_records: int, sum_pm: int, longest_session: float,
                   max_count: int, avg_work: float, n_sessions: int) -> str:
    """
    Применяет критерии К1–К6, возвращает 'работает' | 'частичная' | 'простой'.
    """
    def score(val, hi, lo):
        if val >= hi:
            return "работает"
        if val >= lo:
            return "частичная"
        return "простой"

    grades = [
        score(raw_records,    *CRITERIA_THRESHOLDS["K1_records"]),
        score(sum_pm,         *CRITERIA_THRESHOLDS["K2_pm"]),
        score(longest_session,*CRITERIA_THRESHOLDS["K3_session"]),
        score(max_count,      *CRITERIA_THRESHOLDS["K4_max"]),
        score(avg_work,       *CRITERIA_THRESHOLDS["K5_avg_work"]),
        score(n_sessions,     *CRITERIA_THRESHOLDS["K6_sessions"]),
    ]
    counts = collections.Counter(grades)
    if counts["работает"] >= 4:
        return "работает"
    if counts["простой"] >= 5:
        return "простой"
    return "частичная"


def compute_stats(rows: list, start: datetime, end: datetime,
                  cabin_belts: dict = None) -> dict:
    """
    Главная функция расчёта. Возвращает словарь со всей статистикой для отчёта.
    """
    # 🔥 Используем переданную конфигурацию или дефолтную
    CABIN_BELTS = cabin_belts if cabin_belts else DEFAULT_CABIN_BELTS

    # 🔥 Динамически строим ALL_BELTS
    ALL_BELTS = [b for n, belts in CABIN_BELTS.items() if n != 7 for b in belts]

    all_minutes = [
        start + timedelta(minutes=i)
        for i in range(int((end - start).total_seconds() // 60) + 1)
    ]

    # Carry-forward для всех лент включая 7
    all_belts_flat = [b for belts in CABIN_BELTS.values() for b in belts]
    belt_cf = build_carry_forward(rows, all_belts_flat, start, end)

    # ── Общая статистика (без кабины 7) ──
    total_cf = {m: sum(belt_cf.get(b, {}).get(m, 0) for b in ALL_BELTS)
                for m in all_minutes}
    work_vals  = {m: v for m, v in total_cf.items() if m.hour not in BREAK_HOURS}
    break_vals = {m: v for m, v in total_cf.items() if m.hour in BREAK_HOURS}

    max_total   = max(total_cf.values())
    avg_sort    = sum(work_vals.values())  / max(len(work_vals), 1)
    avg_brk     = sum(break_vals.values()) / max(len(break_vals), 1)
    total_ph    = sum(total_cf.values()) / 60
    sort_ph     = sum(work_vals.values()) / 60
    brk_ph      = sum(break_vals.values()) / 60
    brk_pct     = brk_ph / total_ph * 100 if total_ph else 0

    # ── По кабинам ──
    cabins = {}
    for cn in CABIN_BELTS.keys():

        belts = CABIN_BELTS[cn]
        cab_cf = {m: sum(belt_cf.get(b, {}).get(m, 0) for b in belts)
                  for m in all_minutes}
        w = {m: v for m, v in cab_cf.items() if m.hour not in BREAK_HOURS}
        bk = {m: v for m, v in cab_cf.items() if m.hour in BREAK_HOURS}

        avg_s = sum(w.values())  / max(len(w), 1)
        avg_b = sum(bk.values()) / max(len(bk), 1)
        s_ph  = sum(w.values())  / 60
        b_ph  = sum(bk.values()) / 60
        t_ph  = s_ph + b_ph
        mx    = max(cab_cf.values())

        # Сырые записи для К1 и К2
        raw_recs = [(dt, c) for bl, dt, c in rows if bl in belts]
        raw_count = len(raw_recs)
        raw_sum   = sum(c for _, c in raw_recs if c > 0)

        sessions  = compute_sessions(cab_cf, BREAK_HOURS)
        longest   = max(sessions) if sessions else 0
        n_sess    = len(sessions)

        status = apply_criteria(raw_count, raw_sum, longest, mx, avg_s, n_sess)

        cabins[cn] = {
            "avg_sort": avg_s, "avg_brk": avg_b,
            "sort_ph": s_ph, "brk_ph": b_ph, "total_ph": t_ph,
            "max": mx, "status": status,
            "sessions": sessions, "n_sessions": n_sess,
            "raw_count": raw_count, "raw_sum": raw_sum, "longest": longest,
        }

    # ── Данные для графика (15-минутные интервалы) ──
    chart_points = []
    t = start
    while t < end:
        window = [total_cf.get(t + timedelta(minutes=i), 0) for i in range(15)]
        chart_points.append({
            "t": t.strftime("%H:%M"),
            "d": t.strftime("%d.%m"),
            "v": round(sum(window) / len(window), 1),
            "break": t.hour in BREAK_HOURS,
        })
        t += timedelta(minutes=15)

    return {
        "start": start, "end": end,
        "max_total": max_total, "avg_sort": avg_sort, "avg_brk": avg_brk,
        "total_ph": total_ph, "sort_ph": sort_ph, "brk_ph": brk_ph,
        "brk_pct": brk_pct,
        "cabins": cabins,
        "chart_points": chart_points,
    }


# ──────────────────────────────────────────────────────────────
# 3. ГЕНЕРАЦИЯ ГРАФИКА
# ──────────────────────────────────────────────────────────────

def build_chart(chart_points: list, start: datetime, end: datetime,
                regulatory_breaks: list = None) -> bytes:
    """
    Строит график загрузки, возвращает PNG как bytes.
    🔥 ИСПРАВЛЕНО: затеняет ВСЕ перерывы за период
    """
    if not chart_points:
        fig, ax = plt.subplots(figsize=(13, 3.2), dpi=130)
        ax.text(0.5, 0.5, "Нет данных для отображения", ha='center', va='center', transform=ax.transAxes)
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.axis('off')
        buf = io.BytesIO()
        plt.savefig(buf, format="png", bbox_inches="tight", dpi=130, facecolor="white")
        plt.close(fig)
        buf.seek(0)
        return buf.read()

    xs = list(range(len(chart_points)))
    values = [p["v"] for p in chart_points]
    labels = [p["t"] if p["t"].endswith(":00") else "" for p in chart_points]

    fig, ax = plt.subplots(figsize=(13, 3.2), dpi=130)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    # 🔥 1. Затеняем перерывы из БД (ВСЕ вхождения!)
    # if regulatory_breaks:
    #     for break_name, reg_start_time, reg_end_time in regulatory_breaks:
    #         bh_start = reg_start_time.strftime("%H:%M")
    #         bh_end = reg_end_time.strftime("%H:%M")
    #
    #         # 🔥 Находим ВСЕ вхождения начала перерыва
    #         start_idxs = [i for i, p in enumerate(chart_points) if p["t"] == bh_start]
    #
    #         for start_idx in start_idxs:
    #             # Находим соответствующий конец (~4 точки = 1 час)
    #             end_idx = start_idx + 4
    #             if end_idx < len(chart_points):
    #                 # 🔥 Затеняем КАЖДОЕ вхождение
    #                 ax.axvspan(start_idx - 0.5, end_idx - 0.5,
    #                            alpha=0.15, color="#FFD93D", zorder=0)
    # else:
    #     # Резерв: старая логика с BREAK_HOURS
    #     for x, p in zip(xs, chart_points):
    #         if p["break"]:
    #             ax.axvspan(x - 0.5, x + 0.5, alpha=0.15, color="#E0E0E0", zorder=0)

    # 2. Основная линия графика
    ax.fill_between(xs, values, alpha=0.12, color="#2E75B6", zorder=1)
    ax.plot(xs, values, color="#2E75B6", linewidth=1.4, zorder=2)

    ax.set_xlim(-0.5, len(xs) - 0.5)
    ax.set_ylim(0, max(values) * 1.15 if values else 10)
    ax.set_xticks([i for i, l in enumerate(labels) if l])
    ax.set_xticklabels([l for l in labels if l], fontsize=7.5)
    ax.set_ylabel("Чел.", fontsize=9)
    ax.set_xlabel(
        f"Время ({start.strftime('%d.%m.%Y %H:%M')} — {end.strftime('%d.%m.%Y %H:%M')})",
        fontsize=8.5,
    )
    ax.yaxis.set_minor_locator(matplotlib.ticker.MultipleLocator(5))
    ax.grid(axis="y", linestyle="--", alpha=0.4, zorder=0)
    ax.grid(axis="x", linestyle=":", alpha=0.2, zorder=0)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    # 🔥 3. Подписи перерывов (для ВСЕХ дней в периоде)
    # if regulatory_breaks:
    #     for name, reg_start_time, reg_end_time in regulatory_breaks:
    #         bh = reg_start_time.strftime("%H:%M")
    #
    #         # 🔥 Находим ВСЕ вхождения этого времени (не только первое!)
    #         idxs = [i for i, p in enumerate(chart_points) if p["t"] == bh]
    #
    #         # 🔥 Для КАЖДОГО вхождения рисуем подпись
    #         for idx in idxs:
    #             if values:
    #                 ax.text(idx + 2, max(values) * 0.92, name[:10],
    #                         fontsize=7, color="#888888")
    # else:
    #     # Резерв: хардкод
    #     for bh, lbl in [("13:00", "пер."), ("19:00", "пер."),
    #                     ("01:00", "пер."), ("07:00", "пер.")]:
    #         idxs = [i for i, p in enumerate(chart_points) if p["t"] == bh]
    #         if idxs and values:
    #             ax.text(idxs[0] + 2, max(values) * 0.92, lbl,
    #                     fontsize=7, color="#888888")

    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", bbox_inches="tight",
                dpi=130, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf.read()

# ──────────────────────────────────────────────────────────────
# 4. ВСПОМОГАТЕЛЬНЫЕ XML-ФУНКЦИИ (python-docx low-level)
# ──────────────────────────────────────────────────────────────

def _set_cell_fill(cell, hex_color: str):
    """Заливка ячейки таблицы."""
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tcPr.append(shd)


def _set_cell_borders(cell):
    """Тонкие серые рамки ячейки."""
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    tcBorders = OxmlElement("w:tcBorders")
    for side in ("top", "left", "bottom", "right"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:color"), "BBBBBB")
        tcBorders.append(el)
    tcPr.append(tcBorders)


def _set_cell_margins(cell, top=60, bottom=60, left=100, right=100):
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    mar = OxmlElement("w:tcMar")
    for side, val in [("top", top), ("bottom", bottom),
                       ("left", left), ("right", right)]:
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:w"), str(val))
        el.set(qn("w:type"), "dxa")
        mar.append(el)
    tcPr.append(mar)


def _set_col_width(cell, width_dxa: int):
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    tcW = OxmlElement("w:tcW")
    tcW.set(qn("w:w"), str(width_dxa))
    tcW.set(qn("w:type"), "dxa")
    tcPr.append(tcW)


def _para_rpr(paragraph, font_size_pt: float, bold=False, italic=False,
              color_hex: str = None):
    """Добавляет w:rPr к параграфу (для форматирования по умолчанию)."""
    pPr = paragraph._p.get_or_add_pPr()
    rPr = OxmlElement("w:rPr")
    fonts = OxmlElement("w:rFonts")
    for attr in ("w:ascii", "w:cs", "w:eastAsia", "w:hAnsi"):
        fonts.set(qn(attr), "Arial")
    rPr.append(fonts)
    if bold:
        rPr.append(OxmlElement("w:b"))
        rPr.append(OxmlElement("w:bCs"))
    if italic:
        rPr.append(OxmlElement("w:i"))
        rPr.append(OxmlElement("w:iCs"))
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(int(font_size_pt * 2)))
    szCs = OxmlElement("w:szCs")
    szCs.set(qn("w:val"), str(int(font_size_pt * 2)))
    rPr.append(sz)
    rPr.append(szCs)
    if color_hex:
        col = OxmlElement("w:color")
        col.set(qn("w:val"), color_hex)
        rPr.append(col)
    pPr.append(rPr)


def _set_left_border(paragraph, color_hex: str, size: int = 12):
    """Цветная левая полоска у параграфа (выноска)."""
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), str(size))
    left.set(qn("w:space"), "8")
    left.set(qn("w:color"), color_hex)
    pBdr.append(left)
    pPr.append(pBdr)


def _add_run(paragraph, text: str, font_size_pt: float = 11,
             bold=False, italic=False, color_hex: str = None):
    run = paragraph.add_run(text)
    run.font.name = "Arial"
    run.font.size = Pt(font_size_pt)
    run.font.bold  = bold
    run.font.italic = italic
    if color_hex:
        r, g, b = int(color_hex[0:2], 16), int(color_hex[2:4], 16), int(color_hex[4:6], 16)
        run.font.color.rgb = RGBColor(r, g, b)
    # Явно прописываем шрифт в XML
    rPr = run._r.get_or_add_rPr()
    fonts = OxmlElement("w:rFonts")
    for attr in ("w:ascii", "w:cs", "w:eastAsia", "w:hAnsi"):
        fonts.set(qn(attr), "Arial")
    rPr.insert(0, fonts)
    return run


def _add_header_cell(cell, text: str, width_dxa: int,
                     fill: str = "2E5A8A", font_size_pt: float = 9):
    _set_cell_fill(cell, fill)
    _set_cell_borders(cell)
    _set_col_width(cell, width_dxa)
    _set_cell_margins(cell, top=80, bottom=80, left=120, right=120)
    cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    p = cell.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = _add_run(p, text, font_size_pt=font_size_pt, bold=True, color_hex="FFFFFF")
    return cell


def _add_data_cell(cell, text: str, width_dxa: int,
                   fill: str = "FFFFFF", bold: bool = False,
                   color_hex: str = "000000",
                   align=WD_ALIGN_PARAGRAPH.CENTER,
                   font_size_pt: float = 9):
    _set_cell_fill(cell, fill)
    _set_cell_borders(cell)
    _set_col_width(cell, width_dxa)
    _set_cell_margins(cell)
    cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    p = cell.paragraphs[0]
    p.alignment = align
    _add_run(p, text, font_size_pt=font_size_pt, bold=bold, color_hex=color_hex)
    return cell


# ──────────────────────────────────────────────────────────────
# 5. ПОСТРОЕНИЕ ДОКУМЕНТА
# ──────────────────────────────────────────────────────────────

def _fmt_date(dt: datetime) -> str:
    """'09:00 2 марта по 09:00 3 марта 2026 года' — форматирование периода."""
    return (
        f"с {dt.strftime('%H:%M')} {dt.day} {MONTHS_RU[dt.month]}"
    )


def _period_line(start: datetime, end: datetime) -> str:
    return (
        f"с {start.strftime('%H:%M')} {start.day} {MONTHS_RU[start.month]}"
        f" по {end.strftime('%H:%M')} {end.day} {MONTHS_RU[end.month]}"
        f" {end.year} года"
    )


def _add_heading_section(doc: Document, number: int, title: str):
    """Заголовок раздела (стиль Heading 1)."""
    p = doc.add_paragraph(style="Heading 1")
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    _add_run(p, f"{number}. {title}", font_size_pt=13, bold=True)


def _add_body_para(doc: Document, text: str, bold: bool = False,
                   italic: bool = False, font_size_pt: float = 11,
                   color_hex: str = None, space_before: int = 60,
                   space_after: int = 60) -> object:
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:before"), str(space_before))
    sp.set(qn("w:after"), str(space_after))
    pPr.append(sp)
    _add_run(p, text, font_size_pt=font_size_pt, bold=bold,
             italic=italic, color_hex=color_hex)
    return p


def _add_callout(doc: Document, text: str, border_color: str,
                 text_color: str, font_size_pt: float = 10):
    """Цветная плашка с боковой полосой."""
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:before"), "80")
    sp.set(qn("w:after"), "80")
    pPr.append(sp)
    _set_left_border(p, border_color, size=12)
    _add_run(p, text, font_size_pt=font_size_pt, bold=True, color_hex=text_color)


def _add_bullet(doc: Document, text: str, font_size_pt: float = 10):
    p = doc.add_paragraph(style="List Bullet")
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:before"), "40")
    sp.set(qn("w:after"), "40")
    pPr.append(sp)
    _add_run(p, text, font_size_pt=font_size_pt)


def _add_spacer(doc: Document, pts: int = 100):
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:before"), str(pts))
    sp.set(qn("w:after"), "0")
    pPr.append(sp)


def _fmt_float(val: float, decimals: int = 1) -> str:
    """Форматирует число с запятой-разделителем ('12,5')."""
    return f"{val:.{decimals}f}".replace(".", ",")


# ──────────────────────────────────────────────────────────────
# 5.1 ШАПКА (как в оригинале)
# ──────────────────────────────────────────────────────────────

def _add_title_block(doc: Document, start: datetime, end: datetime):
    """
    Заголовок документа — точное воспроизведение оригинального стиля:
      - Три строки Arial 32pt, по центру, без bold/цвета
      - Строка периода: курсив Arial 28pt, по центру
    """
    # Параграф 1: три строки заголовка в одном параграфе
    p1 = doc.add_paragraph()
    pPr1 = p1._p.get_or_add_pPr()

    sp1 = OxmlElement("w:spacing")
    sp1.set(qn("w:before"), "100")
    sp1.set(qn("w:beforeAutospacing"), "1")
    sp1.set(qn("w:after"), "100")
    sp1.set(qn("w:afterAutospacing"), "1")
    pPr1.append(sp1)

    jc1 = OxmlElement("w:jc")
    jc1.set(qn("w:val"), "center")
    pPr1.append(jc1)

    XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

    def _title_run(para, text, add_break=False):
        r = OxmlElement("w:r")
        rPr = OxmlElement("w:rPr")
        fonts = OxmlElement("w:rFonts")
        for attr in ("w:ascii", "w:cs", "w:eastAsia", "w:hAnsi"):
            fonts.set(qn(attr), "Arial")
        rPr.append(fonts)
        sz  = OxmlElement("w:sz");  sz.set(qn("w:val"),   "32"); rPr.append(sz)
        szC = OxmlElement("w:szCs"); szC.set(qn("w:val"), "32"); rPr.append(szC)
        r.append(rPr)
        t = OxmlElement("w:t")
        t.set(XML_SPACE, "preserve")
        t.text = text
        r.append(t)
        if add_break:
            r.append(OxmlElement("w:br"))
        para._p.append(r)

    _title_run(p1, "Ежесуточный отчёт ", add_break=True)
    _title_run(p1, "о фактической численности персонала и трудозатратах", add_break=True)
    _title_run(p1, "на сортировочных линиях КПО \u00abНева\u00bb")

    # Параграф 2: период — курсив 28pt
    p2 = doc.add_paragraph()
    pPr2 = p2._p.get_or_add_pPr()

    sp2 = OxmlElement("w:spacing")
    sp2.set(qn("w:before"), "100")
    sp2.set(qn("w:beforeAutospacing"), "1")
    sp2.set(qn("w:after"), "100")
    sp2.set(qn("w:afterAutospacing"), "1")
    pPr2.append(sp2)

    jc2 = OxmlElement("w:jc")
    jc2.set(qn("w:val"), "center")
    pPr2.append(jc2)

    XML_SPACE_P = "{http://www.w3.org/XML/1998/namespace}space"

    def _period_run(para, text, add_break=False):
        r = OxmlElement("w:r")
        rPr = OxmlElement("w:rPr")
        fonts = OxmlElement("w:rFonts")
        for attr in ("w:ascii", "w:cs", "w:eastAsia", "w:hAnsi"):
            fonts.set(qn(attr), "Arial")
        rPr.append(fonts)
        for tag in ("w:i", "w:iCs"):
            rPr.append(OxmlElement(tag))
        sz  = OxmlElement("w:sz");  sz.set(qn("w:val"),   "28"); rPr.append(sz)
        szC = OxmlElement("w:szCs"); szC.set(qn("w:val"), "28"); rPr.append(szC)
        r.append(rPr)
        t = OxmlElement("w:t")
        t.set(XML_SPACE_P, "preserve")
        t.text = text
        r.append(t)
        if add_break:
            r.append(OxmlElement("w:br"))
        para._p.append(r)

    _period_run(p2, "Производственные сутки:", add_break=True)
    _period_run(p2, _period_line(start, end))


# ──────────────────────────────────────────────────────────────
# 5.2 ТАБЛИЦА ОБЩЕЙ СТАТИСТИКИ
# ──────────────────────────────────────────────────────────────

def _add_stats_table(doc: Document, stats: dict):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    # 1 дюйм = 1440 DXA (Twips)
    left_w = int(round(3.6 * 1440))  # 5083 DXA
    right_w = int(round(3.09 * 1440))  # 4824 DXA
    total_w = left_w + right_w  # 9907 DXA (~6.88 дюйма)

    table = doc.add_table(rows=2, cols=2)
    table.style = "Table Grid"

    # 1️⃣ Фиксируем общую ширину таблицы (иначе Word сожмёт её под контент)
    tbl_pr = table._element.xpath('./w:tblPr')
    if not tbl_pr:
        tbl_pr = OxmlElement('w:tblPr')
        table._element.insert(0, tbl_pr)
    else:
        tbl_pr = tbl_pr[0]

    tbl_w = OxmlElement('w:tblW')
    tbl_w.set(qn('w:w'), str(total_w))
    tbl_w.set(qn('w:type'), 'dxa')

    existing_w = tbl_pr.find(qn('w:tblW'))
    if existing_w is not None:
        tbl_pr.remove(existing_w)
    tbl_pr.append(tbl_w)

    # 2️⃣ Задаём точную ширину каждой колонки
    grid = table._element.xpath('./w:tblGrid')
    if not grid:
        grid = OxmlElement('w:tblGrid')
        table._element.insert(0, grid)
    else:
        grid = grid[0]

    # Удаляем старые определения колонок
    for gc in grid.findall(qn('w:gridCol')):
        grid.remove(gc)

    gc1 = OxmlElement('w:gridCol')
    gc1.set(qn('w:w'), str(left_w))
    grid.append(gc1)

    gc2 = OxmlElement('w:gridCol')
    gc2.set(qn('w:w'), str(right_w))
    grid.append(gc2)

    # Заголовки
    _add_header_cell(table.cell(0, 0), "Численность персонала", left_w)
    _add_header_cell(table.cell(0, 1), "Трудозатраты", right_w)

    # Данные
    c = stats
    left_lines = [
        (f"максимальная численность: ", f"{c['max_total']} человек"),
        (f"средняя в режиме сортировки: ", f"{_fmt_float(c['avg_sort'])} человека"),
        (f"средняя в технологические перерывы: ", f"{_fmt_float(c['avg_brk'])} человека"),
    ]
    right_lines = [
        ("общие человеко-часы за сутки: ", f"{_fmt_float(c['total_ph'])} чел. ч."),
        ("сортировка: ", f"{_fmt_float(c['sort_ph'])} чел. ч."),
        ("технологические перерывы: ", f"{_fmt_float(c['brk_ph'])} чел. ч."),
    ]

    def _fill_stat_cell(cell, lines, col_w):
        _set_cell_fill(cell, "F2F8FD")
        _set_cell_borders(cell)
        _set_cell_margins(cell, top=100, bottom=100, left=160, right=160)
        for i, (label, value) in enumerate(lines):
            p = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
            pPr = p._p.get_or_add_pPr()
            sp = OxmlElement("w:spacing")
            sp.set(qn("w:before"), "60")
            sp.set(qn("w:after"), "60")
            pPr.append(sp)
            _add_run(p, label, font_size_pt=9.5)
            _add_run(p, value, font_size_pt=9.5, bold=True)

    _fill_stat_cell(table.cell(1, 0), left_lines, left_w)
    _fill_stat_cell(table.cell(1, 1), right_lines, right_w)


# ──────────────────────────────────────────────────────────────
# 5.3 ТАБЛИЦА ПО КАБИНАМ
# ──────────────────────────────────────────────────────────────

def _add_cabin_table(doc: Document, cabins: dict):
    W     = 9026
    cols  = [900, 1200, 1200, 1000, 1200, 1100]
    hdrs  = ["Каб.", "Ср. в\nсортировке", "Ср. в\nперерыве",
             "ЧЧ\nвсего", "ЧЧ\nсортировка", "ЧЧ\nперерывы"]

    n_cols = len(cols)
    table = doc.add_table(rows=1 + len(cabins), cols=n_cols)
    table.style = "Table Grid"

    # Заголовочная строка
    for j, (hdr, w) in enumerate(zip(hdrs, cols)):
        _add_header_cell(table.cell(0, j), hdr, w)

    # Строки кабин
    for i, cn in enumerate(sorted(cabins.keys(), key=lambda x: (isinstance(x, str), x))):
        row_fill = "FFFFFF" if i % 2 == 0 else "F5F9FF"
        s = cabins[cn]
        status_key = s["status"]
        sc = STATUS_COLORS.get(status_key, STATUS_COLORS["простой"])
        is_idle = (status_key == "простой")

        dash = "—"
        values = [
            f"№{cn}",
            dash if is_idle else _fmt_float(s["avg_sort"]),
            dash if is_idle else _fmt_float(s["avg_brk"]),
            dash if is_idle else _fmt_float(s["total_ph"]),
            dash if is_idle else _fmt_float(s["sort_ph"]),
            dash if is_idle else _fmt_float(s["brk_ph"])
        ]
        fills  = [row_fill] * 6 + [sc["fill"]]
        bolds  = [True]      + [False] * 5 + [True]
        colors = ["000000"]  + ["AAAAAA" if is_idle else "000000"] * 5 + [sc["text"]]

        tr = table.rows[i + 1]
        for j, (val, w, fill, bold, color) in enumerate(
                zip(values, cols, fills, bolds, colors)):
            _add_data_cell(tr.cells[j], val, w, fill=fill,
                           bold=bold, color_hex=color)


# ──────────────────────────────────────────────────────────────
# 5.4 ВСТРАИВАНИЕ ГРАФИКА
# ──────────────────────────────────────────────────────────────

def _add_chart(doc: Document, chart_png: bytes):
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing")
    sp.set(qn("w:before"), "80"); sp.set(qn("w:after"), "80")
    pPr.append(sp)
    run = p.add_run()
    run.add_picture(io.BytesIO(chart_png), width=Inches(6.5), height=Inches(1.6))


# ──────────────────────────────────────────────────────────────
# 5.5 ГЛАВНАЯ ФУНКЦИЯ СБОРКИ ДОКУМЕНТА
# ──────────────────────────────────────────────────────────────

def _callout_texts(stats: dict) -> list:
    """
    Формирует тексты плашек в зависимости от статусов кабин.
    🔥 УНИВЕРСАЛЬНАЯ ВЕРСИЯ — работает для любого количества кабин
    """
    cabins = stats["cabins"]

    # 🔥 Динамически определяем кабины по статусам (уже сделано вами)
    idle = [cn for cn in cabins.keys() if cabins[cn]["status"] == "простой"]
    partial = [cn for cn in cabins.keys() if cabins[cn]["status"] == "частичная"]
    working = [cn for cn in cabins.keys() if cabins[cn]["status"] == "работает"]

    texts = []

    # ── Плашка: простаивающие кабины ───────────────────────────
    if idle:
        safe_sorted_idle = sorted(idle, key=lambda x: (isinstance(x, str), x))
        # Красивое отображение: для чисел "№1", для строк просто имя
        names = ", ".join(f"№{cn}" if isinstance(cn, int) else cn for cn in safe_sorted_idle)
        noun = "Кабина " if len(idle) == 1 else "Кабины "
        verb = "не эксплуатировалась " if len(idle) == 1 else "не эксплуатировались "
        texts.append({
            "text": (f"Сортировочная {noun} {names} в течение отчётного периода "
                     f"{verb}. Производственная деятельность по данной кабине не велась."),
            "border": "F4B942", "color": "7B4A00",
        })

    # ── Плашка: частичная активность (УНИВЕРСАЛЬНО) ────────────
    for cn in sorted(partial, key=lambda x: (isinstance(x, str), x)):
        s = cabins[cn]

        # 🔥 Находим основную сессию для ЛЮБОЙ кабины
        sessions = sorted(s["sessions"], reverse=True)
        longest = sessions[0] if sessions else 0

        # 🔥 Определяем тип сообщения по характеристикам (не по номеру!)
        if longest >= 10 and s["n_sessions"] >= 2:
            # ✅ Есть устойчивые сессии — показываем как "частичная работа"
            texts.append({
                "text": (f"Сортировочная кабина №{cn} показала частичную активность. "
                         f"Зафиксирована производственная сессия продолжительностью "
                         f"~{int(longest)} мин (до {s['max']} чел. одновременно). "
                         f"Итого {_fmt_float(s['total_ph'])} чел. ч."),
                "border": "2E75B6", "color": "1A3A5A",
            })
        else:
            # ⚠️ Нет устойчивых сессий — предупреждение о "формальной частичной"
            texts.append({
                "text": (f"Кабина №{cn} — формально «частичная активность» по критериям К1–К6, "
                         f"однако устойчивых производственных сессий не выявлено "
                         f"(макс. {s['max']} чел., разовые фиксации). "
                         f"Фактический статус: простой."),
                "border": "F4B942", "color": "7B4A00",
            })

    return texts


# ──────────────────────────────────────────────────────────────
# 3.5 ГРАФИК ОСТАНОВОК ЛЕНТ (из belt_stop_chart.py, адаптированный)
# ──────────────────────────────────────────────────────────────

def build_belt_status_chart(belt_chart_data: dict, regulatory_breaks: list,
                            start_dt: datetime, end_dt: datetime) -> bytes:
    """
    Строит график статуса конвейерных лент (работает/стоит) с наложением
    регламентных перерывов. Возвращает PNG как bytes.

    belt_chart_data: {
        'belts': ['1_1', '1_2', ...],
        'stops': {'1_1': [(start_dt, end_dt), ...], ...},
        'initial_states': {'1_1': 'stopped'/'working', ...}
    }
    regulatory_breaks: [(name, start_time, end_time), ...]
    """
    belts = belt_chart_data.get('belts', [])
    stops = belt_chart_data.get('stops', {})
    initial_states = belt_chart_data.get('initial_states', {})

    if not belts:
        # Пустой график
        fig, ax = plt.subplots(figsize=(13, 3.2), dpi=130)
        ax.text(0.5, 0.5, "Нет данных о лентах для отображения",
                ha='center', va='center', transform=ax.transAxes)
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.axis('off')
        buf = io.BytesIO()
        plt.savefig(buf, format="png", bbox_inches="tight", dpi=130, facecolor="white")
        plt.close(fig)
        buf.seek(0)
        return buf.read()

    # Константы визуализации
    COLOR_WORK = "#66BB6A"  # зелёный — лента работает
    COLOR_STOP = "#A02828"  # тёмно-красный — лента стоит
    COLOR_BREAK_BG = "#BFBFBF"  # светло-серый — фон технологических перерывов
    COLOR_BREAK_ALPHA = 0.55  # прозрачность фона перерывов
    BAR_HEIGHT = 0.72  # высота полосы ленты
    BAR_GAP = 1.15  # множитель расстояния между полосами
    FIGURE_WIDTH = 11.17
    FIGURE_HEIGHT = max(4.0, 0.5 + len(belts) * 0.45)  # Адаптивная высота
    FIGURE_DPI = 150

    # Длительность периода в часах
    duration_hours = (end_dt - start_dt).total_seconds() / 3600

    # Создаём фигуру
    fig, ax = plt.subplots(figsize=(FIGURE_WIDTH, FIGURE_HEIGHT), dpi=FIGURE_DPI)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    # 1. Рисуем фон регламентных перерывов
    if regulatory_breaks:
        for break_name, reg_start_time, reg_end_time in regulatory_breaks:
            # 🔥 Начинаем с начала суток start_dt (полночь)
            current_check = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)

            # 🔥 Проходим по ВСЕМ дням, включая последний (<=)
            while current_check <= end_dt:
                break_start_day = current_check.replace(
                    hour=reg_start_time.hour,
                    minute=reg_start_time.minute,
                    second=0,
                    microsecond=0
                )
                break_end_day = current_check.replace(
                    hour=reg_end_time.hour,
                    minute=reg_end_time.minute,
                    second=0,
                    microsecond=0
                )

                # 🔥 Обработка перерывов через полночь (например, 23:00-01:00)
                if reg_end_time <= reg_start_time:
                    break_end_day += timedelta(days=1)

                # Проверяем пересечение с отчётным периодом
                if break_start_day < end_dt and break_end_day > start_dt:
                    actual_start = max(break_start_day, start_dt)
                    actual_end = min(break_end_day, end_dt)

                    h_start = (actual_start - start_dt).total_seconds() / 3600
                    h_end = (actual_end - start_dt).total_seconds() / 3600

                    if h_end > h_start:
                        ax.axvspan(h_start, h_end, color=COLOR_BREAK_BG,
                                   alpha=COLOR_BREAK_ALPHA, zorder=0)

                current_check += timedelta(days=1)

    # 2. Рисуем полосы для каждой ленты
    y_positions = [i * BAR_GAP for i in range(len(belts))]
    y_labels = [f"Лента {belt}" for belt in belts]

    for bi, belt in enumerate(belts):
        ypos = y_positions[bi]

        # Определяем начальное состояние
        initial_state = initial_states.get(belt, 'working')

        # Строим поминутный массив состояния (0=работает, 1=стоит)
        minutes = int(duration_hours * 60)
        state = np.zeros(minutes, dtype=int)

        # Если лента стояла с самого начала периода
        if initial_state == 'stopped':
            state[:] = 1  # Вся лента красная по умолчанию

        # Применяем все остановки внутри периода
        belt_stops = stops.get(belt, [])
        for s_start, s_end in belt_stops:
            m0 = max(int((s_start - start_dt).total_seconds() / 60), 0)
            m1 = min(int((s_end - start_dt).total_seconds() / 60) + 1, minutes)
            if m1 > m0:
                state[m0:m1] = 1

        # Рисуем сегменты
        seg_start = 0
        cur_state = state[0]

        for m in range(1, minutes):
            if state[m] != cur_state:
                h0 = seg_start / 60
                h1 = m / 60
                color = COLOR_STOP if cur_state == 1 else COLOR_WORK
                ax.barh(ypos, h1 - h0, left=h0, height=BAR_HEIGHT,
                        color=color, linewidth=0, zorder=2)
                seg_start = m
                cur_state = state[m]

        # Последний сегмент
        h0 = seg_start / 60
        color = COLOR_STOP if cur_state == 1 else COLOR_WORK
        ax.barh(ypos, duration_hours - h0, left=h0, height=BAR_HEIGHT,
                color=color, linewidth=0, zorder=2)

    # 3. Настройка осей
    ax.set_yticks(y_positions)
    ax.set_yticklabels(y_labels, fontsize=9)
    ax.invert_yaxis()  # Первая лента сверху

    ax.set_xlim(0, duration_hours)

    # Подписи по оси X (каждые 2 часа для суточного периода)
    if duration_hours <= 24:
        tick_interval = 2
        xticks = range(0, int(duration_hours) + 1, tick_interval)
        ax.set_xticks(xticks)
        ax.set_xticklabels(
            [f"{int(start_dt.hour + h) % 24:02d}:00" for h in xticks],
            fontsize=7.5, rotation=45
        )
    else:
        # Для длинных периодов показываем даты
        tick_interval = max(1, int(duration_hours / 12))
        xticks = range(0, int(duration_hours) + 1, tick_interval)
        ax.set_xticks(xticks)
        ax.set_xticklabels(
            [(start_dt + timedelta(hours=h)).strftime("%d.%m %H:%M") for h in xticks],
            fontsize=7.5, rotation=45
        )

    ax.set_xlabel(
        f"Время ({start_dt.strftime('%d.%m.%Y %H:%M')} — {end_dt.strftime('%d.%m.%Y %H:%M')})",
        fontsize=9, color='#555'
    )

    # Сетка
    ax.grid(axis='x', color="#C8D8E8", linestyle="--", linewidth=0.4, alpha=0.5, zorder=1)

    # Рамка
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    for spine in ['left', 'bottom']:
        ax.spines[spine].set_color("#C8D8E8")

    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", bbox_inches="tight", dpi=FIGURE_DPI, facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf.read()

def build_report(stats: dict, chart_png: bytes,
                 regulatory_breaks: list = None,
                 belt_chart_data: dict = None) -> Document:
    doc = Document()

    # Страница A4, поля ~2 см
    section = doc.sections[0]
    section.page_width  = Cm(21)
    section.page_height = Cm(29.7)
    for attr in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, attr, Cm(2))

    # Стиль Heading 1
    h1 = doc.styles["Heading 1"]
    h1.font.name = "Arial"
    h1.font.size = Pt(13)
    h1.font.bold = True
    h1.font.color.rgb = RGBColor(0x1A, 0x3A, 0x5A)
    h1.paragraph_format.space_before = Pt(14)
    h1.paragraph_format.space_after  = Pt(6)

    # Стиль List Bullet
    try:
        lb = doc.styles["List Bullet"]
        lb.font.name = "Arial"
        lb.font.size = Pt(10)
    except KeyError:
        pass

    start, end = stats["start"], stats["end"]

    # ── 1. Шапка ──────────────────────────────────────────────
    _add_title_block(doc, start, end)

    # ── 2. Раздел 1: Краткое резюме ───────────────────────────
    # _add_spacer(doc, 60)
    # _add_heading_section(doc, 1, "Краткое резюме")
    # _add_spacer(doc, 40)
    #
    # _add_body_para(doc,
    #     "В анализируемые производственные сутки сортировочные линии КПО «Нева» "
    #     "работали в штатном режиме.")
    # _add_spacer(doc, 60)
    # # 🔥 ДИНАМИЧЕСКИЙ ТЕКСТ О ПЕРЕРЫВАХ
    # if regulatory_breaks:
    #     breaks_str = ", ".join([
    #         f"{name} ({start.strftime('%H:%M')}–{end.strftime('%H:%M')})"  # ✅
    #         for name, start, end in regulatory_breaks  # ← Распаковка кортежа!
    #     ])
    #     _add_body_para(doc,
    #                    f"Регламентные технологические перерывы ({breaks_str}) "
    #                    f"проходили в пределах установленного временного интервала.")
    # else:
    #     # Дефолтный текст если перерывы не переданы
    #     _add_body_para(doc,
    #                    "Регламентные технологические перерывы (13:00–14:00, 19:00–20:00, "
    #                    "01:00–02:00, 07:00–08:00) проходили в пределах установленного "
    #                    "временного интервала.")
    # _add_spacer(doc, 60)
    # _add_body_para(doc,
    #     "Внеплановых простоев по работающим кабинам не зафиксировано.")
    # _add_spacer(doc, 60)
    #
    # for ct in _callout_texts(stats):
    #     _add_callout(doc, ct["text"], ct["border"], ct["color"])
    #     _add_spacer(doc, 40)


    # ── 3. Раздел 2: Общая статистика ─────────────────────────
    _add_spacer(doc, 50)
    _add_heading_section(doc, 1, "Общая статистика по объекту")
    # _add_spacer(doc, 60)
    _add_stats_table(doc, stats)
    _add_spacer(doc, 60)

    brk_pct_str = _fmt_float(stats["brk_pct"], 0)
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    sp = OxmlElement("w:spacing"); sp.set(qn("w:before"), "60"); sp.set(qn("w:after"), "40")
    pPr.append(sp)
    # _add_run(p, "Доля перерывов в общем фонде рабочего времени: ",
    #          font_size_pt=9.5, color_hex="444444")
    # _add_run(p, f"~{brk_pct_str}%", font_size_pt=9.5, bold=True)
    # _add_run(p, f"  ({_fmt_float(stats['brk_ph'])} из {_fmt_float(stats['total_ph'])} чел·час)",
    #          font_size_pt=9.5, color_hex="444444")

    # ── 4. Раздел 3: По кабинам ───────────────────────────────
    # _add_spacer(doc, 50)
    _add_heading_section(doc, 2, "Распределение по сортировочным кабинам")
    # _add_spacer(doc, 60)
       # 🔥 Фильтруем кабины только те что есть в stats['cabins']
    _add_cabin_table(doc, stats["cabins"])

    p_note = doc.add_paragraph()
    pPr_note = p_note._p.get_or_add_pPr()
    sp_note = OxmlElement("w:spacing")
    sp_note.set(qn("w:before"), "40"); sp_note.set(qn("w:after"), "40")
    pPr_note.append(sp_note)
    # _add_run(p_note,
    #          "Статус кабин определён по системе критериев К1–К6 ",
    #          font_size_pt=8.5, italic=True, color_hex="666666")

    # ── 5. Раздел 4: График ───────────────────────────────────
    # _add_spacer(doc, 50)
    _add_heading_section(doc, 3, "График загрузки")
    # _add_spacer(doc, 60)
    _add_chart(doc, chart_png)
    _add_spacer(doc, 40)
    _add_body_para(doc,
        "\tНа графике отображена суммарная численность персонала по работающим кабинам "
        "в заданном интервале.")

    if belt_chart_data and belt_chart_data.get('belts'):
        _add_spacer(doc, 50)
        _add_heading_section(doc, 4, "Статус работы конвейерных лент сортировочных кабин")

        # Строим график остановок
        belt_chart_png = build_belt_status_chart(
            belt_chart_data=belt_chart_data,
            regulatory_breaks=regulatory_breaks,
            start_dt=start,
            end_dt=end
        )
        _add_chart(doc, belt_chart_png)
        _add_spacer(doc, 40)
        _add_body_para(doc,
                       "\tНа графике отображён статус каждой конвейерной ленты в течение отчётного периода. "
                       "Зелёным цветом обозначены периоды работы ленты, красным — остановки. "
                       "Серые вертикальные полосы соответствуют регламентным технологическим перерывам.")
    # _add_spacer(doc, 60)
    # _add_body_para(doc, "Характер наблюдаемой динамики:", bold=True)
    # _add_bullet(doc, "Выраженные снижения численности в регламентные интервалы перерывов.")
    # _add_bullet(doc, "Стабильная рабочая нагрузка в дневные, вечерние и ночные часы.")
    # _add_bullet(doc, "Отсутствие аномальных провалов вне установленных временных окон.")
    # _add_bullet(doc, "Сохранение обслуживающего персонала в часы остановки конвейера.")
    #
    # # ── 6. Раздел 5: Вывод ────────────────────────────────────
    # _add_spacer(doc, 100)
    # _add_heading_section(doc, 5, "Вывод")
    # _add_spacer(doc, 60)
    # _add_body_para(doc, "Производственная деятельность осуществлялась стабильно.")
    # _add_body_para(doc, "Фактическая загрузка смены соответствует установленному режиму работы.")
    # _add_body_para(doc, "Внеплановые отклонения не выявлены.")
    # _add_spacer(doc, 60)
    #
    # # Итоговые плашки вывода
    # cabins = stats["cabins"]
    # idle_cabins = [cn for cn in cabins.keys() if cabins[cn]["status"] == "простой"]
    # partial_cabins = [cn for cn in cabins.keys()  if cabins[cn]["status"] == "частичная"]
    #
    # if idle_cabins:
    #     names = ", ".join(f"№{cn}" for cn in idle_cabins)
    #     _add_callout(
    #         doc,
    #         f"Кабины {names} находятся в режиме простоя. "
    #         "Статус подтверждён по критериям системы оценки.",
    #         border_color="C00000", text_color="A50000",
    #     )
    #     _add_spacer(doc, 40)
    #
    # if partial_cabins:
    #     for cn in partial_cabins:
    #         s = cabins[cn]
    #         _add_callout(
    #             doc,
    #             f"Кабина №{cn} зафиксирована в режиме частичной активности "
    #             f"({_fmt_float(s['total_ph'])} чел·час). "
    #             "Рекомендуется уточнить основание для ввода в работу.",
    #             border_color="2E75B6", text_color="1A3A5A",
    #         )
    #         _add_spacer(doc, 40)

    return doc


# ──────────────────────────────────────────────────────────────
# 6. ТОЧКА ВХОДА
# ──────────────────────────────────────────────────────────────

def infer_period(rows: list) -> tuple[datetime, datetime]:
    """
    Определяет отчётный период автоматически:
    ближайшее 09:00 до первой записи → ближайшее 09:00 после последней.
    """
    times = [dt for _, dt, _ in rows]
    first, last = min(times), max(times)

    def prev_9(dt):
        d = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        return d if d <= dt else d - timedelta(days=1)

    def next_9(dt):
        d = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        return d if d >= dt else d + timedelta(days=1)

    return prev_9(first), next_9(last)


def main():
    parser = argparse.ArgumentParser(
        description="Генерация ежесуточного отчёта КПО «Нева»"
    )
    parser.add_argument("xlsx", help="Путь к файлу данных (.xlsx)")
    parser.add_argument(
        "--output", "-o", default=None,
        help="Путь для сохранения отчёта (.docx). По умолчанию — рядом с xlsx."
    )
    parser.add_argument(
        "--start", default=None,
        help="Начало периода, например '2026-03-02 09:00'"
    )
    parser.add_argument(
        "--end", default=None,
        help="Конец периода, например '2026-03-03 09:00'"
    )
    args = parser.parse_args()

    xlsx_path = Path(args.xlsx)
    if not xlsx_path.exists():
        print(f"Ошибка: файл не найден: {xlsx_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Загрузка данных из {xlsx_path.name}...")
    rows = load_xlsx(str(xlsx_path))

    if args.start and args.end:
        start = datetime.strptime(args.start, "%Y-%m-%d %H:%M")
        end   = datetime.strptime(args.end,   "%Y-%m-%d %H:%M")
    else:
        start, end = infer_period(rows)
        print(f"Отчётный период определён автоматически: {start} → {end}")

    rows = filter_period(rows, start, end)
    print(f"Записей в периоде: {len(rows)}")

    print("Расчёт статистики...")
    stats = compute_stats(rows, start, end)

    print("Построение графика...")
    chart_png = build_chart(stats["chart_points"], start, end)

    print("Формирование документа...")
    doc = build_report(stats, chart_png)

    # Путь для сохранения
    if args.output:
        out_path = Path(args.output)
    else:
        date_str = end.strftime("%Y-%m-%d")
        out_path = xlsx_path.parent / f"Отчет_{date_str}.docx"

    doc.save(str(out_path))
    print(f"Отчёт сохранён: {out_path}")

    # Краткая статистика в консоль
    print(f"\n{'─'*50}")
    print(f"Период:          {start.strftime('%d.%m %H:%M')} → {end.strftime('%d.%m %H:%M')}")
    print(f"Макс. численность: {stats['max_total']} чел.")
    print(f"Ср. в сортировке:  {_fmt_float(stats['avg_sort'])} чел.")
    print(f"Общие ЧЧ:          {_fmt_float(stats['total_ph'])} чел. ч.")
    print(f"{'─'*50}")
    for cn in range(1, len(stats)+1):
        s = stats["cabins"][cn]
        print(f"  Кабина №{cn}: {s['status']:12s}  ЧЧ={_fmt_float(s['total_ph'])}")


if __name__ == "__main__":
    main()
