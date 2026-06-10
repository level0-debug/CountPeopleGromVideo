from PyQt5.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QTableWidget, QTableWidgetItem, QLineEdit, QDateEdit, \
    QComboBox, QPushButton, QLabel, QCheckBox, QHeaderView, QWidget
from PyQt5.QtCore import Qt
import psycopg2
from logger import logger

class DatabaseViewDialog(QDialog):
    def __init__(self, db_config, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.current_page = 0
        self.limit = 10
        self.sort_column = 'date'
        self.sort_order = 'DESC'

        self.init_ui()
        self.load_data()
        self.setModal(False)  # <-- делаем немодальным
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
        self.setWindowTitle("Просмотр записей базы данных")
        self.setGeometry(100, 100, 800, 600)

        layout = QVBoxLayout()

        # Фильтры
        filter_layout = QHBoxLayout()

        filter_layout.addWidget(QLabel("Имя группы:"))
        self.group_name_filter = QLineEdit()
        filter_layout.addWidget(self.group_name_filter)

        filter_layout.addWidget(QLabel("Дата:"))
        self.date_filter = QDateEdit()
        self.date_filter.setCalendarPopup(True)
        from PyQt5.QtCore import QDate
        self.date_filter.setDate(QDate.currentDate())
        filter_layout.addWidget(self.date_filter)

        layout.addLayout(filter_layout)

        # Сортировка
        sort_layout = QHBoxLayout()

        sort_layout.addWidget(QLabel("Сортировать:"))
        self.sort_column_combo = QComboBox()
        self.sort_column_combo.addItems(["Дата", "Имя группы", "Количество"])
        self.sort_column_combo.setCurrentText("Дата")
        sort_layout.addWidget(self.sort_column_combo)

        self.sort_order_check = QCheckBox("По убыванию")
        self.sort_order_check.setChecked(True)
        sort_layout.addWidget(self.sort_order_check)

        layout.addLayout(sort_layout)

        # Количество записей на странице
        limit_layout = QHBoxLayout()

        limit_layout.addWidget(QLabel("Количество записей на странице:"))
        self.limit_combo = QComboBox()
        self.limit_combo.addItems(["10", "15", "50", "100", "200"])
        self.limit_combo.setCurrentText("10")
        limit_layout.addWidget(self.limit_combo)

        layout.addLayout(limit_layout)

        # Кнопка обновить
        self.refresh_btn = QPushButton("Обновить")
        self.refresh_btn.clicked.connect(self.load_data)
        layout.addWidget(self.refresh_btn)

        # Таблица
        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Дата", "Имя группы", "Количество"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        layout.addWidget(self.table)

        # Кнопки пагинации
        pagination_layout = QHBoxLayout()

        self.prev_btn = QPushButton("Назад")
        # Создаём контейнер для центрирования
        page_container = QWidget()
        page_container_layout = QHBoxLayout(page_container)
        page_container_layout.addStretch()  # <-- растяжение слева

        self.page_label = QLabel("Страница 1")
        self.page_label.setStyleSheet("font-weight: bold;")  # <-- жирный текст
        page_container_layout.addWidget(self.page_label)

        page_container_layout.addStretch()  # <-- растяжение справа

        self.next_btn = QPushButton("Вперёд")

        pagination_layout.addWidget(self.prev_btn)
        pagination_layout.addWidget(page_container)  # <-- добавляем контейнер
        pagination_layout.addWidget(self.next_btn)

        layout.addLayout(pagination_layout)

        self.setLayout(layout)

        # Подключаем сигналы
        self.sort_column_combo.currentTextChanged.connect(self.on_sort_changed)
        self.sort_order_check.stateChanged.connect(self.on_sort_changed)
        self.limit_combo.currentTextChanged.connect(self.on_limit_changed)
        self.prev_btn.clicked.connect(self.go_to_prev_page)
        self.next_btn.clicked.connect(self.go_to_next_page)


    def on_limit_changed(self):
        self.limit = int(self.limit_combo.currentText())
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
            group_name = self.group_name_filter.text()
            if group_name: where_parts.append("name_group ILIKE %s"); params.append(f"%{group_name}%")
            date = self.date_filter.date()
            if date.isValid(): where_parts.append("date::date = %s"); params.append(date.toString("yyyy-MM-dd"))

            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            offset = (self.current_page + 1) * self.limit

            query = f"SELECT date FROM \"Personal_stats\" {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s"
            cur.execute(query, params + [self.limit + 1, offset])
            if len(cur.fetchall()) > self.limit:
                self.current_page += 1
                self.load_data()
        except Exception as e:
            logger.exception(f"Error checking next page: {e}")
        finally:
            self.release_db_connection(conn)

    def update_pagination_label(self):
        current_page_display = self.current_page + 1
        self.page_label.setText(f"Страница {current_page_display}")

    def on_sort_changed(self):
        self.sort_column = self.translate_rus_in_eng(self.sort_column_combo.currentText())
        self.sort_order = 'DESC' if self.sort_order_check.isChecked() else 'ASC'
        self.current_page = 0  # <-- сбрасываем страницу
        self.load_data()

    def translate_rus_in_eng(self, rus):
        if (rus == "Дата"):
            return "date"
        if (rus == "Имя группы"):
            return "name_group"
        if (rus == "Количество"):
            return "count"
    def on_limit_changed(self):
        self.limit = int(self.limit_combo.currentText())
        self.current_page = 0
        self.load_data()

    def load_data(self):
        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            where_parts, params = [], []
            group_name = self.group_name_filter.text()
            if group_name: where_parts.append("name_group ILIKE %s"); params.append(f"%{group_name}%")
            date = self.date_filter.date()
            if date.isValid(): where_parts.append("date::date = %s"); params.append(date.toString("yyyy-MM-dd"))

            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            offset = self.current_page * self.limit

            query = f"SELECT date, name_group, count FROM \"Personal_stats\" {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s"
            cur.execute(query, params + [self.limit, offset])
            rows = cur.fetchall()

            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    if j == 0:
                        formatted = value.strftime("%Y-%m-%d %H:%M") if value else ""
                    else:
                        formatted = str(value) if value is not None else ""
                    self.table.setItem(i, j, QTableWidgetItem(formatted))
            self.update_pagination_label()
        except Exception as e:
            logger.exception(f"Error loading data: {e}")
        finally:
            self.release_db_connection(conn)

