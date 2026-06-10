from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QTableWidget,
                             QTableWidgetItem, QLineEdit, QDateEdit, QComboBox,
                             QPushButton, QLabel, QCheckBox, QHeaderView, QWidget,
                             QMessageBox)
from PyQt5.QtCore import Qt, QDate, QTime
import psycopg2
from logger import logger


class BeltStopEventsDialog(QDialog):
    def __init__(self, db_config, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.current_page = 0
        self.limit = 10
        self.sort_column = 'start_time'
        self.sort_order = 'DESC'

        self.init_ui()
        self.load_data()
        self.setModal(False)
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)

    def get_db_connection(self):
        """🔥 Безопасное получение соединения (из пула MainApp или напрямую)"""
        if hasattr(self.parent(), 'get_db_connection'):
            conn = self.parent().get_db_connection()
            if conn:
                return conn

        # Фоллбэк (только если диалог открыт НЕ из MainApp)
        logger.warning("⚠️ Using direct DB connection (fallback). Consider opening dialog from MainApp.")
        try:
            return psycopg2.connect(**self.db_config)
        except Exception as e:
            logger.exception(f"DB connect error: {e}")
            return None

    def release_db_connection(self, conn):
        """🔥 Гарантированный возврат соединения в пул"""
        if not conn:
            return
        if hasattr(self.parent(), 'release_db_connection'):
            try:
                self.parent().release_db_connection(conn)
            except Exception:
                pass
        else:
            try:
                conn.close()
            except Exception:
                pass

    def init_ui(self):
        self.setWindowTitle("Просмотр событий остановки ленты")
        self.setGeometry(100, 100, 900, 600)

        layout = QVBoxLayout()

        # === Фильтры ===
        filter_layout = QHBoxLayout()

        # Фильтр по имени группы
        filter_layout.addWidget(QLabel("Имя группы:"))
        self.group_name_filter = QLineEdit()
        self.group_name_filter.setPlaceholderText("Введите имя группы...")
        filter_layout.addWidget(self.group_name_filter)

        # Чекбокс: только активные остановки (end_time IS NULL)
        self.active_only_checkbox = QCheckBox("Только активные остановки (end_time IS NULL)")
        self.active_only_checkbox.setChecked(False)
        filter_layout.addWidget(self.active_only_checkbox)

        layout.addLayout(filter_layout)

        # === Сортировка ===
        sort_layout = QHBoxLayout()

        sort_layout.addWidget(QLabel("Сортировать по:"))
        self.sort_column_combo = QComboBox()
        self.sort_column_combo.addItems(["Время начала", "Имя группы", "Время окончания"])
        self.sort_column_combo.setCurrentText("Время начала")
        sort_layout.addWidget(self.sort_column_combo)

        self.sort_order_check = QCheckBox("По убыванию")
        self.sort_order_check.setChecked(True)
        sort_layout.addWidget(self.sort_order_check)

        layout.addLayout(sort_layout)

        # === Количество записей на странице ===
        limit_layout = QHBoxLayout()

        limit_layout.addWidget(QLabel("Количество записей на странице:"))
        self.limit_combo = QComboBox()
        self.limit_combo.addItems(["10", "15", "50", "100", "200"])
        self.limit_combo.setCurrentText("10")
        limit_layout.addWidget(self.limit_combo)

        layout.addLayout(limit_layout)

        # === Кнопка обновить ===
        self.refresh_btn = QPushButton("Обновить")
        self.refresh_btn.clicked.connect(self.load_data)
        layout.addWidget(self.refresh_btn)

        # === Таблица ===
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["ID", "Имя группы", "Время начала", "Время окончания"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)  # Имя группы растягивается
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)  # ID по содержимому
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)  # Время начала
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)  # Время окончания
        layout.addWidget(self.table)

        # === Кнопки пагинации ===
        pagination_layout = QHBoxLayout()

        self.prev_btn = QPushButton("Назад")
        self.prev_btn.clicked.connect(self.go_to_prev_page)

        # Контейнер для центрирования метки страницы
        page_container = QWidget()
        page_container_layout = QHBoxLayout(page_container)
        page_container_layout.addStretch()
        self.page_label = QLabel("Страница 1")
        self.page_label.setStyleSheet("font-weight: bold;")
        page_container_layout.addWidget(self.page_label)
        page_container_layout.addStretch()

        self.next_btn = QPushButton("Вперёд")
        self.next_btn.clicked.connect(self.go_to_next_page)

        pagination_layout.addWidget(self.prev_btn)
        pagination_layout.addWidget(page_container)
        pagination_layout.addWidget(self.next_btn)

        layout.addLayout(pagination_layout)

        self.setLayout(layout)

        # === Подключение сигналов ===
        self.sort_column_combo.currentTextChanged.connect(self.on_sort_changed)
        self.sort_order_check.stateChanged.connect(self.on_sort_changed)
        self.limit_combo.currentTextChanged.connect(self.on_limit_changed)
        self.group_name_filter.textChanged.connect(self.on_filter_changed)
        self.active_only_checkbox.stateChanged.connect(self.on_filter_changed)

    def on_limit_changed(self):
        self.limit = int(self.limit_combo.currentText())
        self.current_page = 0
        self.load_data()

    def on_sort_changed(self):
        self.sort_column = self.translate_rus_to_eng(self.sort_column_combo.currentText())
        self.sort_order = 'DESC' if self.sort_order_check.isChecked() else 'ASC'
        self.current_page = 0
        self.load_data()

    def on_filter_changed(self):
        self.current_page = 0
        self.load_data()

    def go_to_prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self.load_data()

    def go_to_next_page(self):
        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            where_parts, params = [], []
            group_name = self.group_name_filter.text().strip()
            if group_name: where_parts.append("group_name ILIKE %s"); params.append(f"%{group_name}%")
            if self.active_only_checkbox.isChecked(): where_parts.append("end_time IS NULL")

            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            offset = (self.current_page + 1) * self.limit

            query = f"SELECT id FROM \"Belt_stop_events\" {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s"
            cur.execute(query, params + [self.limit + 1, offset])
            if len(cur.fetchall()) > self.limit:
                self.current_page += 1
                self.load_data()
        except Exception as e:
            logger.exception(f"Error checking next page: {e}")
            QMessageBox.critical(self, "Ошибка", f"Ошибка проверки следующей страницы:\n{str(e)}")
        finally:
            self.release_db_connection(conn)

    def update_pagination_label(self):
        current_page_display = self.current_page + 1
        self.page_label.setText(f"Страница {current_page_display}")

    def translate_rus_to_eng(self, rus):
        """Перевод русских названий колонок в английские для SQL"""
        mapping = {
            "Время начала": "start_time",
            "Имя группы": "group_name",
            "Время окончания": "end_time"
        }
        return mapping.get(rus, "start_time")

    def load_data(self):
        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            where_parts, params = [], []
            group_name = self.group_name_filter.text().strip()
            if group_name: where_parts.append("group_name ILIKE %s"); params.append(f"%{group_name}%")
            if self.active_only_checkbox.isChecked(): where_parts.append("end_time IS NULL")

            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            offset = self.current_page * self.limit

            query = f"SELECT id, group_name, start_time, end_time FROM \"Belt_stop_events\" {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s"
            cur.execute(query, params + [self.limit, offset])
            rows = cur.fetchall()

            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                self.table.setItem(i, 0, QTableWidgetItem(str(row[0])))
                self.table.setItem(i, 1, QTableWidgetItem(str(row[1]) if row[1] else ""))

                start_str = row[2].strftime("%Y-%m-%d %H:%M:%S") if row[2] else ""
                self.table.setItem(i, 2, QTableWidgetItem(start_str))

                if row[3] is not None:
                    end_item = QTableWidgetItem(row[3].strftime("%Y-%m-%d %H:%M:%S"))
                    end_item.setForeground(Qt.darkGreen)
                else:
                    end_item = QTableWidgetItem("⏳ Активно")
                    end_item.setForeground(Qt.red)
                    end_item.setBackground(Qt.yellow)
                self.table.setItem(i, 3, end_item)
                for col in range(4): self.table.item(i, col).setFlags(
                    self.table.item(i, col).flags() & ~Qt.ItemIsEditable)

            self.update_pagination_label()
            self.setWindowTitle(f"Просмотр событий остановки ленты (найдено: {len(rows)})")
        except Exception as e:
            logger.exception(f"Error loading data: {e}")
            QMessageBox.critical(self, "Ошибка", f"Ошибка загрузки данных:\n{str(e)}")
        finally:
            self.release_db_connection(conn)
