# ExportReportThread.py
import datetime
import sys
import os
import uuid
import time
import psycopg2
import numpy as np
from PyQt5.QtCore import QThread, pyqtSignal
from docx import Document
from docx.shared import Pt, Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH
import matplotlib
from emailer import send_email_with_attachment

from logger import logger

matplotlib.use('Agg')
import matplotlib.pyplot as plt
import requests

class ExportReportThread(QThread):
    finished = pyqtSignal(str)  # Путь к папке с отчётами
    error = pyqtSignal(str)     # Сообщение об ошибке

    def __init__(self, db_config, use_ai_analytics=False, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.use_ai_analytics = use_ai_analytics

    def run(self):
        try:
            conn = psycopg2.connect(**self.db_config)
            # Получаем временные границы
            with conn.cursor() as cur:
                cur.execute("SELECT NOW() - INTERVAL '1 day', NOW();")
                start_dt, end_dt = cur.fetchone()

                # Получаем все уникальные группы за период
                cur.execute("""
                    SELECT DISTINCT name_group
                    FROM "Personal_stats"
                    WHERE date >= %s AND date <= %s
                    ORDER BY name_group;
                """, (start_dt, end_dt))
                groups = [row[0] for row in cur.fetchall()]

            if not groups:
                self.error.emit("Нет данных за последние 24 часа")
                conn.close()
                return

            # Создаём папку Report
            if getattr(sys, 'frozen', False):
                app_path = os.path.dirname(sys.executable)
            else:
                app_path = os.path.dirname(os.path.abspath(__file__))
            report_dir = os.path.join(app_path, "Report")
            os.makedirs(report_dir, exist_ok=True)

            # Генерируем отчёт для каждой группы
            for group_name in groups:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT date, count
                        FROM "Personal_stats"
                        WHERE name_group = %s AND date >= %s AND date <= %s
                        ORDER BY date;
                    """, (group_name, start_dt, end_dt))
                    rows = cur.fetchall()

                if rows:
                    self._create_word_report(group_name, rows, start_dt, end_dt, report_dir, self.use_ai_analytics)

            conn.close()

            # Собираем пути к созданным файлам
            created_files = []
            for group_name in groups:
                filename = f"Report_{self.translit_ru_to_en(group_name.replace(' ', '_'))}_{end_dt.strftime('%Y%m%d_%H%M')}.docx"
                filepath = os.path.join(report_dir, filename)
                if os.path.exists(filepath):
                    created_files.append(filepath)

            # Отправляем email
            if created_files:
                subject = f"Ежедневный отчёт по численности сотрудников ({end_dt.strftime('%d.%m.%Y')})"
                body = "Во вложении — автоматически сгенерированные отчёты за сутки."
                send_email_with_attachment(subject, body, created_files)

            self.finished.emit(report_dir)


        except Exception as e:
            self.error.emit(str(e))

    def _create_word_report(self, group_name, rows, start_dt, end_dt, report_dir, use_ai_analytics):
        """Создаёт Word-отчёт для одной группы"""
        try:
            # === График ===
            times = [row[0] for row in rows]
            counts = [row[1] for row in rows]

            plt.figure(figsize=(10, 5))
            plt.step(times, counts, where='post', color='orange', linewidth=2)
            plt.title('Динамика изменения количества сотрудников на сортировочной линии\nв течение анализируемого периода', fontsize=10, fontweight='bold')
            plt.xlabel('Время', fontsize=9)
            plt.ylabel('Количество сотрудников', fontsize=9)
            plt.grid(True, linestyle='--', linewidth=0.5)

            min_time = min(times)
            max_time = max(times)
            x_ticks = []
            current = min_time.replace(minute=0, second=0, microsecond=0)
            while current <= max_time:
                x_ticks.append(current)
                current += datetime.timedelta(hours=1)
            plt.xticks(x_ticks[::2] if len(x_ticks) > 24 else x_ticks, rotation=45, ha='right', fontsize=8)
            plt.tight_layout()

            temp_graph = os.path.join(report_dir, f"temp_graph_{uuid.uuid4().hex}.png")
            plt.savefig(temp_graph, dpi=150)
            plt.close()

            # === Word-документ ===
            doc = Document()
            title = doc.add_heading(level=1)
            title_run = title.add_run(
                f"Отчет по результатам анализа численности сотрудников\n"
                f"сортировочной линии «{group_name}»\n"
                f"за период {start_dt.strftime('%d.%m.%Y %H:%M')} по {end_dt.strftime('%d.%m.%Y %H:%M')}"
            )
            title_run.font.size = Pt(14)
            title_run.font.bold = True
            title.alignment = WD_ALIGN_PARAGRAPH.CENTER

            doc.add_picture(temp_graph, width=Inches(6))
            doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER

            doc.add_paragraph(
                "\tДинамика изменения количества сотрудников на сортировочной "
                "линии в течение анализируемого периода представлена на графике, "
                "который наглядно отображает рабочие интервалы и характер распределения "
                "персонала в дневные и ночные часы."
            )



            if use_ai_analytics:
                analytics = self.generate_analytics_with_qwen_api(group_name, rows)
                if analytics:
                    doc.add_paragraph("\tДалее представлена аналитика.")
                    para = doc.add_paragraph()
                    para.add_run("\t" + analytics)
                    para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                else:
                    # Если ИИ недоступен — показываем стандартную аналитику
                    doc.add_paragraph("Аналитика ИИ временно недоступна.")
                    self._add_standard_analytics(doc, rows)  # вынесем в отдельный метод
            else:
                # Если ИИ отключён — сразу стандартная аналитика
                self._add_standard_analytics(doc, rows)

            # filename = f"Отчет_{group_name.replace(' ', '_')}_{end_dt.strftime('%Y%m%d_%H%M')}.docx"
            safe_group_name = "".join(c if c.isalnum() else "_" for c in group_name)

            filename = f"Report_{self.translit_ru_to_en(safe_group_name)}_{end_dt.strftime('%Y%m%d_%H%M')}.docx"
            filepath = os.path.join(report_dir, filename)
            doc.save(filepath)
            os.remove(temp_graph)

        except Exception as e:
            # Не прерываем основной цикл, просто логируем
            logger.error(f"Ошибка при создании отчёта для {group_name}: {e}")

    def _add_standard_analytics(self, doc, rows):
        """Добавляет стандартную аналитику (без ИИ)"""
        counts_vals = [count for _, count in rows]
        if counts_vals:
            avg_count = int(sum(counts_vals) / len(counts_vals))
            min_count = min(counts_vals)
            max_count = max(counts_vals)
            doc.add_paragraph(
                f"\tОбщая характеристика работы линии: На основании данных "
                f"непрерывного наблюдения численность сотрудников на "
                f"сортировочной линии в активные периоды находилась "
                f"преимущественно в диапазоне {min_count}–{max_count} человек "
                f"(среднее значение: {avg_count})."
            )

    def generate_analytics_with_qwen_api(self, group_name, data_points):
        """
        Генерирует аналитику через облачный API Qwen (от io.solutions).

        :param group_name: Название линии
        :param data_points: Список [(datetime, count), ...]
        :param planned_stops: Список ['13:00', '19:00', ...]
        :return: Текст аналитики или None
        """
        try:
            # URL API (убраны пробелы!)
            url = os.getenv('URL')



            headers = {
                "Authorization": f"Bearer {os.getenv('API_KEY')}",
                "Content-Type": "application/json",
                "accept": "application/json"
            }

            # Формируем строку данных
            data_lines = []
            for dt, count in data_points:
                data_lines.append(f"{dt.strftime('%d.%m.%Y %H:%M')}: {count} человек")

            data_str = "\n".join(data_lines)


            # Промпт в стиле твоего отчёта
            prompt = (
                f"Анализируй данные по сортировочной линии «{group_name}» за последние сутки и напиши краткую аналитику в формате делового отчёта.\n\n"
                f"Данные по численности сотрудников:\n{data_str}\n\n"
                f"Требования:\n"
                f"- Пиши на русском языке.\n"
                f"- Объём: 3–4 предложения.\n"
                f"- Отметь: паттерны работы (дневные/ночные смены), отклонения, связь с остановками.\n"
                f"- Дай одну рекомендацию по оптимизации.\n"
                f"- Не используй списки, таблицы, заголовки."
            )

            payload = {
                "model": os.getenv('AI_MODEL', 'Qwen/Qwen3-Next-80B-A3B-Instruct'),
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.6,
                "max_tokens": 500
            }

            # Отправка запроса
            response = requests.post(url, json=payload, headers=headers, timeout=30)
            response.raise_for_status()

            # Извлечение текста
            reply = response.json()['choices'][0]['message']['content'].strip()
            logger.info(f"Qwen API: аналитика для {group_name} получена")
            return reply

        except Exception as e:
            logger.error(f"Ошибка Qwen API для {group_name}: {e}")
            return None

    def translit_ru_to_en(self, text) -> str:
        """
        Транслитерирует русский текст в латиницу по интуитивной схеме.
        Пример: "Лента" → "Lenta"
        """
        translit_map = {
            'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd',
            'е': 'e', 'ё': 'e', 'ж': 'zh', 'з': 'z', 'и': 'i',
            'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n',
            'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't',
            'у': 'u', 'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch',
            'ш': 'sh', 'щ': 'shch', 'ъ': '', 'ы': 'y', 'ь': '',
            'э': 'e', 'ю': 'yu', 'я': 'ya',

            'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D',
            'Е': 'E', 'Ё': 'E', 'Ж': 'Zh', 'З': 'Z', 'И': 'I',
            'Й': 'Y', 'К': 'K', 'Л': 'L', 'М': 'M', 'Н': 'N',
            'О': 'O', 'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T',
            'У': 'U', 'Ф': 'F', 'Х': 'Kh', 'Ц': 'Ts', 'Ч': 'Ch',
            'Ш': 'Sh', 'Щ': 'Shch', 'Ъ': '', 'Ы': 'Y', 'Ь': '',
            'Э': 'E', 'Ю': 'Yu', 'Я': 'Ya'
        }

        return ''.join(translit_map.get(char, char) for char in text)