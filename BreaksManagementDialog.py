from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QTableWidget,
                             QTableWidgetItem, QLineEdit, QPushButton, QLabel,
                             QHeaderView, QMessageBox, QTimeEdit, QWidget, QSpinBox)
from PyQt5.QtCore import Qt, QTime
import psycopg2
from logger import logger


class BreaksManagementDialog(QDialog):
    def __init__(self, db_config, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.current_page = 0
        self.limit = 10
        self.sort_column = 'id'
        self.sort_order = 'DESC'

        self.init_ui()
        self.load_data()
        self.setModal(False)
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)

    def init_ui(self):
        self.setWindowTitle("Управление регламентными перерывами")
        self.setGeometry(100, 100, 900, 650)

        layout = QVBoxLayout()

        # === Фильтры ===
        filter_layout = QHBoxLayout()

        filter_layout.addWidget(QLabel("Имя перерыва:"))
        self.break_name_filter = QLineEdit()
        self.break_name_filter.setPlaceholderText("Поиск по имени...")
        filter_layout.addWidget(self.break_name_filter)

        self.search_btn = QPushButton("🔍 Поиск")
        self.search_btn.clicked.connect(self.load_data)
        filter_layout.addWidget(self.search_btn)

        layout.addLayout(filter_layout)

        # === Кнопки управления ===
        btn_layout = QHBoxLayout()

        self.add_btn = QPushButton("➕ Добавить")
        self.add_btn.clicked.connect(self.add_break)
        self.add_btn.setStyleSheet("background-color: #28a745; color: white; font-weight: bold;")

        self.edit_btn = QPushButton("✏️ Редактировать")
        self.edit_btn.clicked.connect(self.edit_break)
        self.edit_btn.setStyleSheet("background-color: #007bff; color: white; font-weight: bold;")

        self.delete_btn = QPushButton("🗑️ Удалить")
        self.delete_btn.clicked.connect(self.delete_break)
        self.delete_btn.setStyleSheet("background-color: #dc3545; color: white; font-weight: bold;")

        self.refresh_btn = QPushButton("🔄 Обновить")
        self.refresh_btn.clicked.connect(self.load_data)

        btn_layout.addWidget(self.add_btn)
        btn_layout.addWidget(self.edit_btn)
        btn_layout.addWidget(self.delete_btn)
        btn_layout.addStretch()
        btn_layout.addWidget(self.refresh_btn)

        layout.addLayout(btn_layout)

        # === Таблица ===
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["ID", "Имя перерыва", "Время начала", "Время завершения"])

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)

        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.doubleClicked.connect(self.edit_break)

        layout.addWidget(self.table)

        # === Пагинация ===
        pagination_layout = QHBoxLayout()

        self.prev_btn = QPushButton("⬅️ Назад")
        self.prev_btn.clicked.connect(self.go_to_prev_page)

        page_container = QWidget()
        page_container_layout = QHBoxLayout(page_container)
        page_container_layout.addStretch()

        self.page_label = QLabel("Страница 1")
        self.page_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        page_container_layout.addWidget(self.page_label)

        page_container_layout.addStretch()

        self.next_btn = QPushButton("Вперёд ➡️")
        self.next_btn.clicked.connect(self.go_to_next_page)

        pagination_layout.addWidget(self.prev_btn)
        pagination_layout.addWidget(page_container)
        pagination_layout.addWidget(self.next_btn)

        layout.addLayout(pagination_layout)

        # === Статистика ===
        stats_layout = QHBoxLayout()
        self.stats_label = QLabel("Всего записей: 0")
        self.stats_label.setStyleSheet("font-weight: bold; color: #007bff;")
        stats_layout.addWidget(self.stats_label)
        stats_layout.addStretch()
        layout.addLayout(stats_layout)

        self.setLayout(layout)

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

    def load_data(self):
        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            where_parts = []
            params = []
            break_name = self.break_name_filter.text().strip()
            if break_name:
                where_parts.append("break_name ILIKE %s")
                params.append(f"%{break_name}%")
            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""

            cur.execute(f"SELECT COUNT(*) FROM public.reglatory_breaks {where_clause}", params)
            total_count = cur.fetchone()[0]
            self.stats_label.setText(f"Всего записей: {total_count}")

            offset = self.current_page * self.limit
            query = f"SELECT id, break_name, start_time, end_time FROM public.reglatory_breaks {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s"
            cur.execute(query, params + [self.limit, offset])
            rows = cur.fetchall()

            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                id_item = QTableWidgetItem(str(row[0]))
                id_item.setData(Qt.UserRole, row[0])
                self.table.setItem(i, 0, id_item)
                self.table.setItem(i, 1, QTableWidgetItem(str(row[1])))
                self.table.setItem(i, 2, QTableWidgetItem(row[2].strftime("%H:%M") if row[2] else ""))
                self.table.setItem(i, 3, QTableWidgetItem(row[3].strftime("%H:%M") if row[3] else ""))
            self.update_pagination_label()
        except Exception as e:
            logger.exception(f"Error loading data: {e}")
            QMessageBox.critical(self, "Ошибка", f"Не удалось загрузить данные:\n{str(e)}")
        finally:
            self.release_db_connection(conn)

    def update_pagination_label(self):
        current_page_display = self.current_page + 1
        self.page_label.setText(f"Страница {current_page_display}")

    def go_to_prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self.load_data()

    def go_to_next_page(self):
        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            where_parts = []
            params = []
            break_name = self.break_name_filter.text().strip()
            if break_name:
                where_parts.append("break_name ILIKE %s")
                params.append(f"%{break_name}%")
            where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""
            offset = (self.current_page + 1) * self.limit

            cur.execute(
                f"SELECT id FROM public.reglatory_breaks {where_clause} ORDER BY {self.sort_column} {self.sort_order} LIMIT %s OFFSET %s",
                params + [self.limit + 1, offset])
            if len(cur.fetchall()) > self.limit:
                self.current_page += 1
                self.load_data()
        except Exception as e:
            logger.exception(f"Error checking next page: {e}")
        finally:
            self.release_db_connection(conn)

    def get_selected_row(self):
        """Возвращает данные выбранной строки"""
        selected_rows = self.table.selectedItems()
        if not selected_rows:
            QMessageBox.warning(self, "Предупреждение", "Выберите запись для операции")
            return None

        row = selected_rows[0].row()
        break_id = self.table.item(row, 0).data(Qt.UserRole)
        break_name = self.table.item(row, 1).text()
        start_time = self.table.item(row, 2).text()
        end_time = self.table.item(row, 3).text()

        return {
            'id': break_id,
            'break_name': break_name,
            'start_time': start_time,
            'end_time': end_time
        }

    def add_break(self):
        """Открывает диалог добавления нового перерыва"""
        dialog = BreakEditDialog(self.db_config, parent=self)
        if dialog.exec_() == QDialog.Accepted:
            self.load_data()
            QMessageBox.information(self, "Успех", "Перерыв успешно добавлен!")

    def edit_break(self):
        """Открывает диалог редактирования выбранного перерыва"""
        selected = self.get_selected_row()
        if not selected:
            return

        dialog = BreakEditDialog(self.db_config, break_data=selected, parent=self)
        if dialog.exec_() == QDialog.Accepted:
            self.load_data()
            QMessageBox.information(self, "Успех", "Перерыв успешно обновлён!")

    def delete_break(self):
        selected = self.get_selected_row()
        if not selected: return
        reply = QMessageBox.question(self, "Подтверждение удаления",
                                     f"Вы действительно хотите удалить перерыв '{selected['break_name']}'?",
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.No: return

        conn = self.get_db_connection()
        if not conn: return
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM public.reglatory_breaks WHERE id = %s', (selected['id'],))
            conn.commit()
            self.load_data()
            QMessageBox.information(self, "Успех", "Перерыв успешно удалён!")
        except Exception as e:
            logger.exception(f"Error deleting break: {e}")
            QMessageBox.critical(self, "Ошибка", f"Не удалось удалить перерыв:\n{str(e)}")
            conn.rollback()
        finally:
            self.release_db_connection(conn)


class BreakEditDialog(QDialog):
    """Диалог для добавления/редактирования перерыва"""

    def __init__(self, db_config, break_data=None, parent=None):
        super().__init__(parent)
        self.db_config = db_config
        self.break_data = break_data
        self.is_edit = break_data is not None

        self.init_ui()
        self.setModal(True)
        self.setWindowTitle("Редактирование перерыва" if self.is_edit else "Добавление перерыва")

    def init_ui(self):
        layout = QVBoxLayout()
        self.setGeometry(200, 200, 400, 250)

        # Имя перерыва
        name_layout = QHBoxLayout()
        name_layout.addWidget(QLabel("Имя перерыва:"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Например: Обед, Технический перерыв")
        name_layout.addWidget(self.name_input)
        layout.addLayout(name_layout)

        # Время начала
        start_layout = QHBoxLayout()
        start_layout.addWidget(QLabel("Время начала:"))
        self.start_time_input = QTimeEdit()
        self.start_time_input.setTime(QTime(9, 0))
        self.start_time_input.setDisplayFormat("HH:mm")
        start_layout.addWidget(self.start_time_input)
        layout.addLayout(start_layout)

        # Время завершения
        end_layout = QHBoxLayout()
        end_layout.addWidget(QLabel("Время завершения:"))
        self.end_time_input = QTimeEdit()
        self.end_time_input.setTime(QTime(10, 0))
        self.end_time_input.setDisplayFormat("HH:mm")
        end_layout.addWidget(self.end_time_input)
        layout.addLayout(end_layout)

        # Кнопки
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self.save_btn = QPushButton("💾 Сохранить")
        self.save_btn.clicked.connect(self.save_break)
        self.save_btn.setStyleSheet("background-color: #28a745; color: white; font-weight: bold; padding: 8px 16px;")

        self.cancel_btn = QPushButton("❌ Отмена")
        self.cancel_btn.clicked.connect(self.reject)
        self.cancel_btn.setStyleSheet("background-color: #6c757d; color: white; font-weight: bold; padding: 8px 16px;")

        btn_layout.addWidget(self.save_btn)
        btn_layout.addWidget(self.cancel_btn)
        layout.addLayout(btn_layout)

        self.setLayout(layout)

        # Если редактирование — заполняем поля
        if self.is_edit and self.break_data:
            self.name_input.setText(self.break_data['break_name'])

            try:
                start_parts = self.break_data['start_time'].split(':')
                start_time = QTime(int(start_parts[0]), int(start_parts[1]))
                self.start_time_input.setTime(start_time)
            except:
                pass

            try:
                end_parts = self.break_data['end_time'].split(':')
                end_time = QTime(int(end_parts[0]), int(end_parts[1]))
                self.end_time_input.setTime(end_time)
            except:
                pass

    def save_break(self):
        break_name = self.name_input.text().strip()
        start_time = self.start_time_input.time().toString("HH:mm:ss")
        end_time = self.end_time_input.time().toString("HH:mm:ss")

        if not break_name:
            QMessageBox.warning(self, "Ошибка", "Введите имя перерыва"); return
        if start_time >= end_time:
            QMessageBox.warning(self, "Ошибка", "Время начала должно быть меньше времени завершения"); return

        # 🔥 Используем родительский пул
        conn = self.parent().get_db_connection() if hasattr(self.parent(), 'get_db_connection') else psycopg2.connect(**self.db_config)
        if not conn: return

        try:
            cur = conn.cursor()
            if self.is_edit:
                cur.execute("UPDATE public.reglatory_breaks SET break_name=%s, start_time=%s, end_time=%s WHERE id=%s", (break_name, start_time, end_time, self.break_data['id']))
            else:
                cur.execute("INSERT INTO public.reglatory_breaks (break_name, start_time, end_time) VALUES (%s, %s, %s)", (break_name, start_time, end_time))
            conn.commit()
            self.accept()
        except Exception as e:
            logger.exception(f"Error saving break: {e}")
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить перерыв:\n{str(e)}")
            conn.rollback()
        finally:
            if hasattr(self.parent(), 'release_db_connection'):
                self.parent().release_db_connection(conn)
            else:
                try: conn.close()
                except: pass

