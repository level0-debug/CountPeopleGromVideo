"""
ReportDialog.py
Диалог для ручного формирования отчёта с выбором диапазона дат
"""
from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QPushButton, QDateTimeEdit, QMessageBox, QGroupBox)
from PyQt5.QtCore import Qt, QDateTime
from PyQt5.QtGui import QFont
from logger import logger
import datetime


class ReportDialog(QDialog):
    def __init__(self, db_config, current_settings=None, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.current_settings = current_settings or {}
        self.parent = parent

        self.setWindowTitle("Генерация отчёта")
        self.setFixedSize(500, 400)
        self.setWindowFlags(Qt.Window | Qt.WindowCloseButtonHint)

        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(15)

        # === Заголовок ===
        title_label = QLabel("📊 Формирование отчёта")
        title_label.setFont(QFont("Arial", 14, QFont.Bold))
        title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(title_label)

        # === Выбор диапазона дат ===
        date_group = QGroupBox("Период отчёта")
        date_layout = QVBoxLayout()

        # Дата начала
        start_layout = QHBoxLayout()
        start_layout.addWidget(QLabel("Дата начала:"))
        self.start_datetime = QDateTimeEdit()
        self.start_datetime.setDateTime(QDateTime.currentDateTime().addDays(-1))
        self.start_datetime.setCalendarPopup(True)
        self.start_datetime.setDisplayFormat("dd.MM.yyyy HH:mm")
        start_layout.addWidget(self.start_datetime)
        date_layout.addLayout(start_layout)

        # Дата окончания
        end_layout = QHBoxLayout()
        end_layout.addWidget(QLabel("Дата окончания:"))
        self.end_datetime = QDateTimeEdit()
        self.end_datetime.setDateTime(QDateTime.currentDateTime())
        self.end_datetime.setCalendarPopup(True)
        self.end_datetime.setDisplayFormat("dd.MM.yyyy HH:mm")
        end_layout.addWidget(self.end_datetime)
        date_layout.addLayout(end_layout)

        # Быстрые пресеты
        preset_layout = QHBoxLayout()
        preset_layout.addWidget(QLabel("Быстрый выбор:"))

        btn_24h = QPushButton("24 часа")
        btn_24h.clicked.connect(lambda: self.set_preset(hours=24))
        preset_layout.addWidget(btn_24h)

        btn_week = QPushButton("Неделя")
        btn_week.clicked.connect(lambda: self.set_preset(days=7))
        preset_layout.addWidget(btn_week)

        btn_month = QPushButton("Месяц")
        btn_month.clicked.connect(lambda: self.set_preset(days=30))
        preset_layout.addWidget(btn_month)

        preset_layout.addStretch()
        date_layout.addLayout(preset_layout)

        date_group.setLayout(date_layout)
        layout.addWidget(date_group)

        # === Опции ===
        options_group = QGroupBox("Опции")
        options_layout = QVBoxLayout()

        self.send_email_checkbox = QPushButton("📧 Отправить на почту")
        self.send_email_checkbox.setCheckable(True)
        self.send_email_checkbox.setChecked(True)
        options_layout.addWidget(self.send_email_checkbox)

        options_group.setLayout(options_layout)
        layout.addWidget(options_group)

        layout.addStretch()

        self.status_label = QLabel("")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setStyleSheet("color: #007BFF; font-weight: bold; font-size: 12px;")
        layout.addWidget(self.status_label)

        # === Кнопки ===
        btn_layout = QHBoxLayout()

        self.generate_btn = QPushButton("🚀 Сгенерировать отчёт")
        self.generate_btn.setStyleSheet("""
            QPushButton {
                background-color: #28a745;
                color: white;
                font-weight: bold;
                padding: 10px 20px;
                border-radius: 5px;
            }
            QPushButton:hover {
                background-color: #218838;
            }
            QPushButton:disabled {
                background-color: #cccccc;
            }
        """)
        self.generate_btn.clicked.connect(self.generate_report)

        self.cancel_btn = QPushButton("Отмена")
        self.cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(self.generate_btn)
        btn_layout.addWidget(self.cancel_btn)

        layout.addLayout(btn_layout)

        self.setLayout(layout)

    def set_preset(self, hours=None, days=None):
        """Устанавливает пресет диапазона дат"""
        end_dt = QDateTime.currentDateTime()

        if hours:
            start_dt = end_dt.addSecs(-hours * 3600)
        elif days:
            start_dt = end_dt.addDays(-days)
        else:
            start_dt = end_dt.addDays(-1)

        self.start_datetime.setDateTime(start_dt)
        self.end_datetime.setDateTime(end_dt)

        logger.info(f"Preset applied: {start_dt.toString()} → {end_dt.toString()}")

    def generate_report(self):
        start_dt = self.start_datetime.dateTime().toPyDateTime()
        end_dt = self.end_datetime.dateTime().toPyDateTime()

        # Валидация
        if start_dt >= end_dt:
            QMessageBox.warning(self, "Ошибка", "Дата начала должна быть раньше даты окончания!")
            return

        if (end_dt - start_dt).total_seconds() > 31 * 24 * 3600:
            reply = QMessageBox.question(
                self, "Подтверждение", "Период более 31 дня. Это может занять много времени.\nПродолжить?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply == QMessageBox.No:
                return

        # 🔥 Блокируем интерфейс, обновляем статус, НЕ закрываем диалог
        self.generate_btn.setEnabled(False)
        self.generate_btn.setText("⏳ Генерация...")
        self.status_label.setText("⏳ Запуск потока экспорта... Пожалуйста, подождите.")
        self.status_label.setStyleSheet("color: #007BFF; font-weight: bold; font-size: 12px;")

        logger.info(f"Manual report: {start_dt} → {end_dt}")

        report_settings = self.current_settings.copy()
        report_settings['manual_start'] = start_dt
        report_settings['manual_end'] = end_dt
        report_settings['send_email'] = self.send_email_checkbox.isChecked()

        # 🔥 Передаём self (диалог) в MainApp для привязки сигналов
        if self.parent and hasattr(self.parent, 'start_manual_export'):
            self.parent.start_manual_export(self.db_config, report_settings, dialog=self)
        else:
            QMessageBox.critical(self, "Ошибка", "Не удалось запустить генерацию отчёта")
            self._reset_ui()

    def _reset_ui(self):
        """Возвращает интерфейс в исходное состояние"""
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("🚀 Сгенерировать отчёт")
        self.status_label.setText("")

    def on_export_success(self, report_dir):
        """Вызывается потоком при успешном создании отчёта"""
        self.status_label.setText("✅ Отчёт успешно сформирован!")
        self.status_label.setStyleSheet("color: #28a745; font-weight: bold; font-size: 12px;")

        QMessageBox.information(
            self, "Отчёт готов",
            f"✅ Файлы успешно созданы!\n📂 Папка: {report_dir}"
        )
        # Закрываем диалог только после подтверждения пользователем
        self.accept()

    def on_export_error(self, error_msg):
        """Вызывается потоком при ошибке"""
        self.status_label.setText("❌ Ошибка генерации!")
        self.status_label.setStyleSheet("color: #dc3545; font-weight: bold; font-size: 12px;")

        QMessageBox.critical(self, "Ошибка экспорта", f"❌ Не удалось создать отчёт:\n{error_msg}")
        self._reset_ui()
if __name__ == "__main__":
    from PyQt5.QtWidgets import QApplication
    import sys

    app = QApplication(sys.argv)

    db_config = {
        'host': 'localhost',
        'port': 5432,
        'database': 'Personal',
        'user': 'postgres',
        'password': 'postgres'
    }

    dialog = ReportDialog(db_config)
    dialog.show()

    sys.exit(app.exec_())