"""
ExportReportThread.py
Обновлённая версия с интеграцией алгоритма generate_report.py
Сохраняет Excel экспорт и добавляет улучшенную статистику по кабинам
"""
import datetime
import sys
import os
import uuid
import time
import psycopg2
import numpy as np
import collections
import io
import re
from PyQt5.QtCore import QThread, pyqtSignal
from docx import Document
from docx.shared import Pt, Inches, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_ALIGN_VERTICAL
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from emailer import send_email_with_attachment
from logger import logger
import openpyxl
import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.ticker
from generate_report import (
    load_xlsx,
    compute_stats,
    build_chart,
    build_report,
    build_belt_status_chart
)
# ============================================================================
# КОНСТАНТЫ (из generate_report.py)
# ============================================================================

# Ленты по кабинам
CABIN_BELTS = {
    1: ["1_1", "1_2", "1_3"],
    2: ["2"],
    3: ["3"],
    4: ["4"],
    5: ["5"],
    6: ["6_1", "6_2", "6_3", "6_4"],
    7: ["7"],
}

ALL_BELTS = [b for n, belts in CABIN_BELTS.items() if n != 7 for b in belts]

# Часы регламентных перерывов
BREAK_HOURS = {1, 7, 13, 19}

# Пороги критериев К1–К6 для оценки статуса кабины
CRITERIA_THRESHOLDS = {
    "K1_records": (200, 20),  # (работает>=, частич>=)
    "K2_pm": (500, 50),
    "K3_session": (30, 5),
    "K4_max": (5, 2),
    "K5_avg_work": (2.5, 0.5),
    "K6_sessions": (15, 3),
}

# Названия месяцев
MONTHS_RU = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

# Цвета статусов
STATUS_COLORS = {
    "работает": {"fill": "E2EFDA", "text": "1A5C2A"},
    "простой": {"fill": "FCE4D6", "text": "A50000"},
    "частичная": {"fill": "FFF2CC", "text": "7B4A00"},
}


# ============================================================================
# ФУНКЦИИ ИЗ generate_report.py (интегрированы)
# ============================================================================

def build_carry_forward(rows: list, belts: list, start: datetime, end: datetime) -> dict:
    """
    Для каждой ленты строит поминутный ряд методом carry-forward.
    Returns: {belt: {minute: count}}
    """
    belt_records = collections.defaultdict(list)
    for b, dt, c in rows:
        if b in belts:
            belt_records[b].append((dt, c))

    for b in belt_records:
        belt_records[b].sort()

    all_minutes = [
        start + datetime.timedelta(minutes=i)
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


def compute_sessions(minute_series: dict, break_hours: set, gap_tolerance_min: int = 5) -> list:
    """
    Возвращает список длительностей непрерывных рабочих сессий (мин).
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
        score(raw_records, *CRITERIA_THRESHOLDS["K1_records"]),
        score(sum_pm, *CRITERIA_THRESHOLDS["K2_pm"]),
        score(longest_session, *CRITERIA_THRESHOLDS["K3_session"]),
        score(max_count, *CRITERIA_THRESHOLDS["K4_max"]),
        score(avg_work, *CRITERIA_THRESHOLDS["K5_avg_work"]),
        score(n_sessions, *CRITERIA_THRESHOLDS["K6_sessions"]),
    ]

    counts = collections.Counter(grades)

    if counts["работает"] >= 4:
        return "работает"
    if counts["простой"] >= 5:
        return "простой"
    return "частичная"


# ============================================================================
# XML-ФУНКЦИИ ДЛЯ WORD (из generate_report.py)
# ============================================================================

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


def _add_run(paragraph, text: str, font_size_pt: float = 11,
             bold=False, italic=False, color_hex: str = None):
    run = paragraph.add_run(text)
    run.font.name = "Arial"
    run.font.size = Pt(font_size_pt)
    run.font.bold = bold
    run.font.italic = italic
    if color_hex:
        r, g, b = int(color_hex[0:2], 16), int(color_hex[2:4], 16), int(color_hex[4:6], 16)
        run.font.color.rgb = RGBColor(r, g, b)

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
    _add_run(p, text, font_size_pt=font_size_pt, bold=True, color_hex="FFFFFF")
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


def _fmt_float(val: float, decimals: int = 1) -> str:
    """Форматирует число с запятой-разделителем ('12,5')."""
    return f"{val:.{decimals}f}".replace(".", ",")


def _period_line(start: datetime, end: datetime) -> str:
    return (
        f"с {start.strftime('%H:%M')} {start.day} {MONTHS_RU[start.month]}"
        f" по {end.strftime('%H:%M')} {end.day} {MONTHS_RU[end.month]}"
        f" {end.year} года"
    )


# ============================================================================
# ОСНОВНОЙ КЛАСС
# ============================================================================

class ExportReportThread(QThread):
    finished = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, db_config, current_settings=None, gui_cabin_config=None, gui_belts_list=None, parent=None):
        """
        🔥 УБРАНО: use_ai_analytics
        """
        super().__init__(parent)
        self.db_config = db_config
        self.current_settings = current_settings or {}
        self.is_manual = bool(current_settings.get('manual_start') and current_settings.get('manual_end'))
        self.gui_cabin_config = gui_cabin_config or {}
        self.gui_belts_list = gui_belts_list or []
    def run(self):
        try:
            conn = psycopg2.connect(**self.db_config)

            # === 1. Определяем временные границы отчёта ===
            # 🔥 НОВОЕ: Поддержка ручного диапазона
            if self.is_manual:
                start_dt = self.current_settings.get('manual_start')
                end_dt = self.current_settings.get('manual_end')
                logger.info(f"🔥 Manual report period: {start_dt} → {end_dt}")
            else:
                # Стандартный режим (по расписанию)
                report_time_str = self.current_settings.get('report_time', '09:00')
                report_time = datetime.datetime.strptime(report_time_str, '%H:%M').time()

                end_dt = datetime.datetime.combine(datetime.date.today(), report_time)
                start_dt = end_dt - datetime.timedelta(days=1)

                logger.info(f"🔥 Scheduled report period: {start_dt} → {end_dt}")

            # === 2. Собираем ВСЕ данные заранее ===
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT DISTINCT name_group FROM "Personal_stats"
                    WHERE date >= %s AND date <= %s ORDER BY name_group;
                """, (start_dt, end_dt))
                groups = [row[0] for row in cur.fetchall()]

            if not groups:
                self.error.emit("Нет данных за указанный период")
                conn.close()
                return

            # === 2.2. Регламентные перерывы (с фактической длительностью) ===
            regulatory_breaks = []
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT break_name, start_time, end_time 
                    FROM public.reglatory_breaks 
                    ORDER BY start_time
                """)
                regulatory_breaks = cur.fetchall()  # [(name, time, time), ...]
                logger.info(f"🔥 Загружено {len(regulatory_breaks)} регламентных перерывов")

            # === 2.3. Сбор данных для графика остановок лент ===
            belt_chart_data = self._prepare_belt_chart_data(conn, start_dt, end_dt)

            # === 2.4. События простоев лент (для обратной совместимости, если используется где-то еще) ===
            # Можно оставить или убрать, если belt_chart_data полностью заменяет эту логику
            belt_stops = {}
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT group_name, start_time, end_time FROM "Belt_stop_events"
                    WHERE start_time >= %s OR end_time >= %s OR (start_time <= %s AND end_time IS NULL)
                    ORDER BY group_name, start_time;
                """, (start_dt, start_dt, end_dt))
                for group_name, start_time, end_time in cur.fetchall():
                    if group_name not in belt_stops:
                        belt_stops[group_name] = []
                    belt_stops[group_name].append((start_time, end_time))


            # === 3. Создаём папку для отчётов ===
            if getattr(sys, 'frozen', False):
                app_path = os.path.dirname(sys.executable)
            else:
                app_path = os.path.dirname(os.path.abspath(__file__))

            report_dir = os.path.join(app_path, "Report")
            os.makedirs(report_dir, exist_ok=True)

            # === 5. Генерируем Excel ===
            excel_path = self._create_excel_report(groups, start_dt, end_dt, report_dir, conn)

            if not excel_path:
                self.error.emit("Не удалось создать Excel-отчёт")
                conn.close()
                return
            word_path = self._create_word_from_excel(
                excel_path, report_dir, start_dt, end_dt,
                belt_chart_data=belt_chart_data,
                regulatory_breaks=regulatory_breaks
            )

            conn.close()

            # === 6. Отправка email ===
            attachments_by_mode = {
                'standard': [f for f in [word_path, excel_path] if f],  # Word + Excel
                'corporate': [word_path] if word_path else []  # Только Word
            }

            # Проверяем, есть ли хоть что-то для отправки в принципе
            if any(attachments_by_mode.values()):
                subject = f"Ежедневный отчёт КПО «Нева» ({end_dt.strftime('%d.%m.%Y')})"
                body = "Во вложении — единый сводный отчёт по всем сортировочным линиям."

                # Функция сама прочитает email_config.xml и разложит файлы по каналам
                email_sent = send_email_with_attachment(subject, body, attachments_by_mode)

                if email_sent:
                    logger.info("✅ Отчёт успешно отправлен по email")
                else:
                    logger.warning("⚠️ Отправка отчёта по email не удалась. Проверьте mail_config.xml и логи.")
            else:
                logger.warning("⚠️ Файлы отчёта не созданы, отправка email пропущена.")

            self.finished.emit(report_dir)

        except Exception as e:
            logger.exception(f"Ошибка в потоке экспорта: {e}")
            self.error.emit(str(e))
        finally:
            # ✅ Гарантированное закрытие соединения
            if conn:
                try:
                    conn.close()
                    logger.info("✅ Database connection closed")
                except Exception as e:
                    logger.warning(f"Error closing DB connection: {e}")

    # def _merge_cabin_configs(self, base_config: dict, dynamic_config: dict) -> dict:
    #     """
    #     Объединяет базовую конфигурацию (все известные кабины)
    #     с динамической (найденные в БД). Гарантирует, что ни одна кабина не потеряется.
    #     """
    #     # Копируем базовую конфигурацию
    #     final = {k: list(v) for k, v in base_config.items()}
    #
    #     # Добавляем/обновляем лентами из БД
    #     for cabin, belts in dynamic_config.items():
    #         if cabin in final:
    #             for b in belts:
    #                 if b not in final[cabin]:
    #                     final[cabin].append(b)
    #         else:
    #             # Если в БД появилась совершенно новая кабина, добавляем её
    #             final[cabin] = list(belts)
    #
    #     return final

    def _prepare_belt_chart_data(self, conn, start_dt, end_dt):
        """
        Собирает данные для графика остановок лент напрямую из БД.
        """
        result = {
            'belts': set(),
            'stops': {},
            'initial_states': {}
        }

        try:
            with conn.cursor() as cur:
                # 1. Получаем ВСЕ уникальные ленты из Belt_stop_events
                cur.execute("""
                    SELECT DISTINCT group_name 
                    FROM "Belt_stop_events"
                    WHERE start_time < %s AND (end_time IS NULL OR end_time > %s)
                       OR (start_time >= %s AND start_time <= %s)
                """, (end_dt, start_dt, start_dt, end_dt))

                db_belts = [row[0] for row in cur.fetchall()]
                result['belts'].update(db_belts)

                # 🔥 ПОДРОБНОЕ ЛОГИРОВАНИЕ
                logger.info(f"📊 Найдено лент в БД за период: {len(db_belts)}")
                if db_belts:
                    logger.info(f"   Ленты из БД: {sorted(db_belts)}")

                # 2. Добавляем ленты из GUI конфигурации
                # 🔥 ИСПРАВЛЕНО: Используем реальные имена групп из GUI, а не стандартные из gui_cabin_config
                if self.gui_belts_list:
                    result['belts'].update(self.gui_belts_list)
                    logger.info(f"📊 Ленты из GUI (реальные имена групп): {len(self.gui_belts_list)}")
                    logger.info(f"   Ленты из GUI: {sorted(self.gui_belts_list)}")
                elif self.gui_cabin_config:
                    # Fallback, если список не передан (для обратной совместимости)
                    gui_belts = []
                    for belts_list in self.gui_cabin_config.values():
                        result['belts'].update(belts_list)
                        gui_belts.extend(belts_list)
                    logger.info(f"📊 Ленты из GUI конфига (fallback): {len(gui_belts)}")
                    if gui_belts:
                        logger.info(f"   Ленты из GUI: {sorted(gui_belts)}")

                # 3. Для каждой ленты проверяем начальное состояние
                for belt in result['belts']:
                    cur.execute("""
                        SELECT id FROM "Belt_stop_events"
                        WHERE group_name = %s 
                          AND start_time < %s 
                          AND end_time IS NULL
                        LIMIT 1
                    """, (belt, start_dt))

                    if cur.fetchone():
                        result['initial_states'][belt] = 'stopped'
                    else:
                        result['initial_states'][belt] = 'working'

                # 🔥 ПОДРОБНОЕ ЛОГИРОВАНИЕ начальных состояний
                stopped_count = sum(1 for s in result['initial_states'].values() if s == 'stopped')
                working_count = sum(1 for s in result['initial_states'].values() if s == 'working')
                logger.info(f"📊 Начальные состояния: {stopped_count} стоят, {working_count} работают")
                if stopped_count > 0:
                    stopped_belts = [b for b, s in result['initial_states'].items() if s == 'stopped']
                    logger.info(f"   Стоят с начала периода: {sorted(stopped_belts)}")

                # 4. Загружаем все остановки ВНУТРИ отчётного периода
                cur.execute("""
                    SELECT group_name, start_time, end_time
                    FROM "Belt_stop_events"
                    WHERE (start_time >= %s AND start_time <= %s)
                       OR (end_time >= %s AND end_time <= %s)
                       OR (start_time < %s AND end_time > %s)
                       OR (start_time < %s AND end_time IS NULL)
                    ORDER BY group_name, start_time
                """, (start_dt, end_dt, start_dt, end_dt, start_dt, end_dt, start_dt))

                for group_name, s_time, e_time in cur.fetchall():
                    if group_name not in result['stops']:
                        result['stops'][group_name] = []

                    # Обрезаем по границам периода
                    actual_start = max(s_time, start_dt) if s_time else start_dt
                    actual_end = min(e_time, end_dt) if e_time else end_dt

                    result['stops'][group_name].append((actual_start, actual_end))

            # Преобразуем set в отсортированный список
            result['belts'] = sorted(list(result['belts']))

            # 🔥 ИТОГОВОЕ ЛОГИРОВАНИЕ
            total_stops = sum(len(v) for v in result['stops'].values())
            logger.info(f"📊 ИТОГО для графика:")
            logger.info(f"   Всего лент: {len(result['belts'])}")
            logger.info(f"   Всего событий остановок: {total_stops}")
            logger.info(f"   Период: {start_dt} → {end_dt}")
            logger.info(f"   Длительность: {(end_dt - start_dt).total_seconds() / 3600:.1f} часов")

            # 🔥 Детализация по лентам
            if result['belts']:
                logger.info(f"📊 Детализация по лентам:")
                for belt in result['belts']:
                    state = result['initial_states'].get(belt, 'unknown')
                    stops_count = len(result['stops'].get(belt, []))
                    logger.info(f"   {belt}: начальное={state}, остановок={stops_count}")

        except Exception as e:
            logger.exception(f"❌ Ошибка подготовки данных для графика остановок: {e}")
            result = {'belts': [], 'stops': {}, 'initial_states': {}}

        return result

    def _create_word_from_excel(self, excel_path, report_dir, start_dt, end_dt,
                                 belt_chart_data=None, regulatory_breaks=None):
        """
        Создаёт Word-отчёт на основе данных из Excel и конфигурации кабин.
        Объединяет данные из БД и базовую конфигурацию (из GUI).
        """
        try:
            # 1. Загружаем и фильтруем данные по дате
            rows = load_xlsx(excel_path)
            rows = [(b, dt, c) for b, dt, c in rows if start_dt <= dt <= end_dt]

            if not rows:
                logger.warning("Нет данных для Word-отчёта в указанном периоде")
                # Даже если нет записей, создаём отчёт с таблицами для всех кабин из GUI-конфига
                base_config = self.gui_cabin_config if self.gui_cabin_config else CABIN_BELTS
                stats = compute_stats([], start_dt, end_dt, cabin_belts=base_config)
                regulatory_breaks = self._load_regulatory_breaks()
                chart_png = build_chart(stats['chart_points'], start_dt, end_dt, regulatory_breaks=regulatory_breaks)
                doc = build_report(stats, chart_png,
                                   regulatory_breaks=regulatory_breaks,
                                   belt_chart_data=belt_chart_data)
                filename = f"Report_document_{end_dt.strftime('%Y-%m-%d')}.docx"
                filepath = os.path.join(report_dir, filename)
                doc.save(filepath)
                logger.info(f"Word-отчёт создан (пустой): {filepath}")
                return filepath

            # 2. Динамически собираем ленты, которые реально передавали данные в БД
            dynamic_cabin_belts = self._build_cabin_belts_from_rows(rows)

            # 3. Берём базовую конфигурацию (из GUI или DEFAULT)
            base_config = self.gui_cabin_config if self.gui_cabin_config else CABIN_BELTS

            # 4. Объединяем: гарантируем наличие ВСЕХ кабин из GUI + добавляем найденные в БД
            final_cabin_belts = self._merge_cabin_configs(base_config, dynamic_cabin_belts)

            # 5. Расчёт статистики по ПОЛНОЙ конфигурации
            stats = compute_stats(rows, start_dt, end_dt, cabin_belts=final_cabin_belts)

            # 6. Загружаем регламентные перерывы и строим график
            regulatory_breaks = self._load_regulatory_breaks()
            chart_png = build_chart(stats['chart_points'], start_dt, end_dt, regulatory_breaks=regulatory_breaks)

            # 7. Формируем и сохраняем Word-документ
            doc = build_report(stats, chart_png,
                               regulatory_breaks=regulatory_breaks,
                               belt_chart_data=belt_chart_data)
            filename = f"Report_document_{end_dt.strftime('%Y-%m-%d')}.docx"
            filepath = os.path.join(report_dir, filename)
            stats['belt_chart_data'] = belt_chart_data or {'belts': [], 'stops': {}, 'initial_states': {}}
            stats['regulatory_breaks'] = regulatory_breaks or []
            doc.save(filepath)

            logger.info(f"Word-отчёт успешно создан: {filepath}")
            return filepath

        except FileNotFoundError:
            logger.error(f"Файл Excel не найден: {excel_path}")
            return None
        except PermissionError:
            logger.error(f"Нет прав доступа для записи отчёта: {report_dir}")
            return None
        except Exception as e:
            logger.error(f"Критическая ошибка при создании Word-отчёта: {e}", exc_info=True)
            return None

    def _load_regulatory_breaks(self):
        """Загружает регламентные перерывы из таблицы reglatory_breaks."""
        try:
            conn = psycopg2.connect(**self.db_config)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT break_name, start_time, end_time 
                    FROM public.reglatory_breaks 
                    ORDER BY start_time
                """)
                breaks = cur.fetchall()  # [(name, time, time), ...]
            conn.close()
            logger.info(f"🔥 Загружено {len(breaks)} регламентных перерывов из БД")
            return breaks
        except Exception as e:
            logger.error(f"Ошибка загрузки перерывов: {e}")
            return None

     # =========================================================================
    # 🔥 МЕТОД: Создание Excel-отчёта
    # =========================================================================
    def _create_excel_report(self, groups, start_dt, end_dt, report_dir, conn):
        """Создаёт Excel-отчёт с детальными данными"""
        try:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Детальные данные"

            headers = ["Лента", "Дата/Время", "Количество"]
            ws.append(headers)

            # Стилизация заголовка
            for cell in ws[1]:
                cell.font = openpyxl.styles.Font(bold=True, color="FFFFFF")
                cell.fill = openpyxl.styles.PatternFill(
                    start_color="4472C4", end_color="4472C4", fill_type="solid"
                )

            with conn.cursor() as cur:
                cur.execute("""
                    SELECT name_group, date, count 
                    FROM public."Personal_stats"
                    WHERE date >= %s AND date <= %s
                    ORDER BY name_group, date DESC
                """, (start_dt, end_dt))

                for row in cur.fetchall():
                    ws.append([
                        row[0],
                        row[1].strftime("%d.%m.%Y %H:%M"),
                        row[2]
                    ])

            # Авто-ширина колонок
            for column in ws.columns:
                max_length = 0
                column_letter = column[0].column_letter
                for cell in column:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
                ws.column_dimensions[column_letter].width = min(max_length + 2, 50)

            filename = f"Report_Data_{end_dt.strftime('%Y%m%d_%H%M')}.xlsx"
            filepath = os.path.join(report_dir, filename)
            wb.save(filepath)

            logger.info(f"Excel-отчёт создан: {filepath}")
            return filepath

        except Exception as e:
            logger.error(f"Ошибка при создании Excel-отчёта: {e}")
            return None

    def _merge_cabin_configs(self, db_config: dict, gui_config: dict) -> dict:
        """
        Объединяет конфиг из GUI (базовый) с конфигами из БД (динамический).
        Гарантирует, что в отчёте будут ВСЕ известные кабины.
        """
        # Берём GUI как основу
        final = {k: list(v) for k, v in gui_config.items()}

        # Добавляем ленты из БД
        for cabin, belts in db_config.items():
            if cabin in final:
                for b in belts:
                    if b not in final[cabin]:
                        final[cabin].append(b)
            else:
                # Если в БД появилась новая кабина, которой нет в GUI
                final[cabin] = list(belts)

        return final

    def _build_cabin_belts_from_rows(self, rows: list) -> dict:
        """
        Собирает конфиг кабинет из записей Excel/БД.
        Поддерживает как цифровые имена (7_1 -> кабина 7),
        так и произвольные строки (авпаввап, цу и т.д.).
        """
        cabin_belts = {}
        for belt_name, timestamp, count in rows:
            belt_name = str(belt_name).strip()
            if not belt_name:
                continue

            # Если имя начинается с цифры -> парсим номер кабины
            match = re.match(r'^(\d+)', belt_name)
            if match:
                key = int(match.group(1))
            else:
                # 🔥 Любое другое имя -> используем саму строку как ключ
                key = belt_name

            if key not in cabin_belts:
                cabin_belts[key] = set()
            cabin_belts[key].add(belt_name)

        return {k: list(v) for k, v in cabin_belts.items()}
# ============================================================================
# ТОЧКА ВХОДА ДЛЯ ТЕСТИРОВАНИЯ
# ============================================================================

if __name__ == "__main__":
    # Тестовый запуск
    from PyQt5.QtWidgets import QApplication
    import sys

    app = QApplication(sys.argv)

    # Пример конфигурации БД (замените на свои)
    db_config = {
        'host': 'localhost',
        'port': 5432,
        'database': 'Personal',
        'user': 'postgres',
        'password': 'postgres'
    }

    current_settings = {
        'report_time': '09:00',

    }

    thread = ExportReportThread(db_config, current_settings=current_settings)
    thread.finished.connect(lambda path: print(f"✅ Отчёты созданы: {path}"))
    thread.error.connect(lambda err: print(f"❌ Ошибка: {err}"))
    thread.start()

    sys.exit(app.exec_())