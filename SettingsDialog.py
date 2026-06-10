import requests
from PyQt5.QtCore import Qt, QTime
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QGroupBox, QLabel, QPushButton, QSlider, QLineEdit, QHBoxLayout, \
    QCheckBox, QTimeEdit, QSpinBox, QMessageBox

from logger import logger

class SettingsDialog(QDialog):
    def __init__(self, initial_settings=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройки")
        self.setGeometry(200, 200, 550, 500)  # 🔥 Увеличили высоту
        self.initial_settings = initial_settings or {}

        self.telegram_token_input = QLineEdit()
        self.telegram_token_input.setText(initial_settings.get('telegram_bot_token', ''))
        self.telegram_token_input.setPlaceholderText("Введите токен бота")
        self.telegram_token_input.setEchoMode(QLineEdit.Password)

        self.telegram_chat_id_input = QLineEdit()
        self.telegram_chat_id_input.setText(initial_settings.get('telegram_chat_id', ''))
        self.telegram_chat_id_input.setPlaceholderText("Введите Chat ID")

        self.telegram_enabled_checkbox = QCheckBox("Включить уведомления Telegram")
        self.telegram_enabled_checkbox.setChecked(initial_settings.get('telegram_enabled', False))

        self.std_mail_checkbox = QCheckBox("Стандартная почта")
        self.corp_mail_checkbox = QCheckBox("Корпоративная почта")

        from TelegramConfig import TelegramConfig
        telegram_config = TelegramConfig()
        telegram_settings = telegram_config.load_settings()

        self.init_ui()

        # Установим начальные значения, если переданы
        if initial_settings:
            self.vk_enabled_checkbox.setChecked(initial_settings.get('vk_enabled', False))
            self.vk_peer_id_input.setText(initial_settings.get('vk_peer_id', ''))
            self.vk_token_input.setText(initial_settings.get('vk_access_token', ''))
            self.vk_group_id_input.setText(initial_settings.get('vk_group_id', ''))
            initial_settings['telegram_enabled'] = telegram_settings.get('enabled', True)
            initial_settings['telegram_bot_token'] = telegram_settings.get('bot_token', '')
            initial_settings['telegram_chat_id'] = telegram_settings.get('chat_id', '')
            self.model_path.setText(initial_settings.get('model_path', ''))
            threshold_value = int(initial_settings.get('threshold', 0.5) * 100)
            self.threshold.setValue(threshold_value)
            self.threshold_value_label.setText(f"{initial_settings.get('threshold', 0.5):.2f}")
            self.resolution.setText(initial_settings.get('resolution', '820x640'))
            self.show_confidence.setChecked(initial_settings.get('show_confidence', False))
            time_str = initial_settings.get('report_time', '09:00')

            try:
                qtime = QTime.fromString(time_str, "HH:mm")
                self.report_time.setTime(qtime)
            except:
                self.report_time.setTime(QTime(9, 00))
            # 🔥 Устанавливаем порог остановки ленты
            self.belt_stop_threshold.setValue(initial_settings.get('belt_stop_threshold', 300))
        else:
            self.resolution.setText('820x640')
            self.belt_stop_threshold.setValue(300)  # 🔥 По умолчанию 5 минут

        self.std_mail_checkbox.setChecked(initial_settings.get('standard_mail_enabled', False))
        self.corp_mail_checkbox.setChecked(initial_settings.get('corporate_mail_enabled', False))


    def init_ui(self):
        layout = QVBoxLayout()

        # === Модель ===
        model_group = QGroupBox("Модель")
        model_layout = QVBoxLayout()
        self.model_path = QLineEdit()
        browse_model = QPushButton("Выбрать модель")
        model_layout.addWidget(QLabel("Путь к модели:"))
        model_layout.addWidget(self.model_path)
        model_layout.addWidget(browse_model)
        model_group.setLayout(model_layout)
        layout.addWidget(model_group)

        # === Параметры ===
        params_group = QGroupBox("Параметры")
        params_layout = QVBoxLayout()

        # Порог уверенности
        threshold_layout = QHBoxLayout()
        threshold_layout.addWidget(QLabel("Порог уверенности:"))
        self.threshold = QSlider(Qt.Horizontal)
        self.threshold.setRange(10, 90)
        self.threshold.setValue(50)
        threshold_layout.addWidget(self.threshold)
        self.threshold_value_label = QLabel("0.50")
        self.threshold_value_label.setAlignment(Qt.AlignCenter)
        self.threshold_value_label.setMinimumWidth(50)
        threshold_layout.addWidget(self.threshold_value_label)
        params_layout.addLayout(threshold_layout)

        # Разрешение
        params_layout.addWidget(QLabel("Разрешение:"))
        self.resolution = QLineEdit("820x640")
        params_layout.addWidget(self.resolution)

        # Показывать уверенность
        self.show_confidence = QCheckBox("Показывать уверенность")
        self.show_confidence.setChecked(False)
        params_layout.addWidget(self.show_confidence)

        # 🔥 Порог остановки ленты (НОВОЕ)
        belt_stop_layout = QHBoxLayout()
        belt_stop_layout.addWidget(QLabel("Порог остановки ленты (сек):"))
        self.belt_stop_threshold = QSpinBox()
        self.belt_stop_threshold.setRange(30, 3600)  # от 30 сек до 1 часа
        self.belt_stop_threshold.setValue(300)  # 5 минут по умолчанию
        self.belt_stop_threshold.setSingleStep(30)  # шаг 30 секунд
        belt_stop_layout.addWidget(self.belt_stop_threshold)
        params_layout.addLayout(belt_stop_layout)

        # Время отчёта
        report_time_layout = QHBoxLayout()
        report_time_layout.addWidget(QLabel("Время генерации отчёта:"))
        self.report_time = QTimeEdit()
        self.report_time.setTime(QTime(23, 59))
        report_time_layout.addWidget(self.report_time)
        params_layout.addLayout(report_time_layout)



        params_group.setLayout(params_layout)
        layout.addWidget(params_group)



        telegram_group = QGroupBox("Telegram уведомления")
        telegram_layout = QVBoxLayout()
        telegram_layout.addWidget(self.telegram_enabled_checkbox)
        telegram_layout.addWidget(QLabel("Token бота:"))
        telegram_layout.addWidget(self.telegram_token_input)
        telegram_layout.addWidget(QLabel("Chat ID:"))
        telegram_layout.addWidget(self.telegram_chat_id_input)

        # Кнопка проверки
        self.test_telegram_btn = QPushButton("Проверить подключение")
        self.test_telegram_btn.clicked.connect(self.test_telegram_connection)
        telegram_layout.addWidget(self.test_telegram_btn)

        telegram_group.setLayout(telegram_layout)
        layout.addWidget(telegram_group)

        vk_group = QGroupBox("VK уведомления")
        vk_layout = QVBoxLayout()
        # === VK Поля ===
        self.vk_enabled_checkbox = QCheckBox("Включить уведомления VK")
        self.vk_peer_id_input = QLineEdit()
        self.vk_peer_id_input.setPlaceholderText("Числовой ID пользователя или беседы (напр. 2000000042)")
        self.vk_token_input = QLineEdit()
        self.vk_token_input.setPlaceholderText("Access Token сообщества")
        self.vk_token_input.setEchoMode(QLineEdit.Password)
        self.vk_group_id_input = QLineEdit()
        self.vk_group_id_input.setPlaceholderText("ID сообщества (напр. 187456321, без минуса)")


        # === VK Уведомления ===
        vk_group = QGroupBox("VK уведомления")
        vk_layout = QVBoxLayout()
        vk_layout.addWidget(self.vk_enabled_checkbox)
        vk_layout.addWidget(QLabel("ID пользователя/беседы (peer_id):"))
        vk_layout.addWidget(self.vk_peer_id_input)
        vk_layout.addWidget(QLabel("Токен доступа:"))
        vk_layout.addWidget(self.vk_token_input)
        vk_layout.addWidget(QLabel("ID сообщества (group_id): "))
        vk_layout.addWidget(self.vk_group_id_input)

        self.test_vk_btn = QPushButton("Проверить подключение VK")
        self.test_vk_btn.clicked.connect(self.test_vk_connection)
        vk_layout.addWidget(self.test_vk_btn)

        vk_group.setLayout(vk_layout)
        layout.addWidget(vk_group)

        # 🔥 НОВОЕ: Блок настроек Email
        email_group = QGroupBox("Настройки Email рассылок")
        email_layout = QVBoxLayout()
        email_layout.addWidget(self.std_mail_checkbox)
        email_layout.addWidget(self.corp_mail_checkbox)
        email_group.setLayout(email_layout)
        layout.addWidget(email_group)

        # === Кнопка "Сохранить" ===
        save_btn = QPushButton("Сохранить параметры")
        layout.addWidget(save_btn)

        self.setLayout(layout)

        # Подключаем сигналы
        browse_model.clicked.connect(self.select_model)
        save_btn.clicked.connect(self.save_settings)
        self.threshold.valueChanged.connect(self.update_threshold_label)

    # В SettingsDialog.py добавьте метод:
    def test_telegram_connection(self):
        """Отправляет тестовое сообщение с кнопками"""
        token = self.telegram_token_input.text().strip()
        chat_id = self.telegram_chat_id_input.text().strip()

        if not token or not chat_id:
            QMessageBox.warning(self, "Ошибка", "Заполните Token и Chat ID")
            return

        from TelegramBotThread import TelegramBotManager
        manager = TelegramBotManager(token, chat_id)

        message = """
        ✅ <b>Тестовое сообщение работает!</b>

        Теперь вы можете использовать команды:
        /status — Полный отчёт
        /problems — Проблемные группы
        /short — Краткий статус
            """

        keyboard = {
            'inline_keyboard': [
                [{'text': '📊 Полный отчёт', 'callback_data': 'full_report'}],
                [{'text': '🔴 Проблемные', 'callback_data': 'problem_groups'}]
            ]
        }

        if manager.send_message(message, reply_markup=keyboard):
            QMessageBox.information(self, "Успех", "Тестовое сообщение отправлено!\nПроверьте Telegram.")
        else:
            QMessageBox.critical(self, "Ошибка", "Не удалось отправить сообщение.")

    def update_threshold_label(self, value):
        threshold_float = value / 100.0
        self.threshold_value_label.setText(f"{threshold_float:.2f}")

    def select_model(self):
        from PyQt5.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(self, "Select Model", "", "PyTorch (*.pt)")
        if path:
            self.model_path.setText(path)

    def test_vk_connection(self):
        from VKBotThread import VKBotManager
        token = self.vk_token_input.text().strip()
        gid = self.vk_peer_id_input.text().strip()

        if not token or not gid or not gid.isdigit():
            QMessageBox.warning(self, "Ошибка", "Заполните корректные данные")
            return

        # 🔥 Для теста: отправляем в "служебный" диалог сообщества (2000000000 + group_id)
        # Но это работает ТОЛЬКО если пользователь уже написал боту!
        peer_id = int(gid)  # Формат для групповых чатов/сообщества

        mgr = VKBotManager(token)

        # 🔥 Сначала проверяем, есть ли диалог (простой запрос getHistory)
        try:
            url = "https://api.vk.com/method/messages.getHistory"
            resp = requests.get(url, params={
                'access_token': token,
                'v': '5.199',
                'peer_id': peer_id,
                'count': 1
            }, timeout=5).json()

            if 'error' in resp and resp['error']['error_code'] == 914:
                QMessageBox.warning(
                    self, "Требуется действие",
                    "❗ Бот не может писать первым.\n"
                    "1. Откройте диалог с сообществом в ВК.\n"
                    "2. Напишите любое сообщение (например, 'тест').\n"
                    "3. Нажмите 'Проверить подключение' снова."
                )
                return

        except Exception as e:
            logger.warning(f"Dialog check: {e}")

        if mgr.send_message(peer_id, "✅ Тестовое подключение..."):
            QMessageBox.information(self, "Успех", "Сообщение отправлено!")
        else:
            QMessageBox.critical(self, "Ошибка", "Проверьте токен и права `messages`")

    def get_settings(self):
        base = super().get_settings() if hasattr(super(), 'get_settings') else {}
        # Если у вас get_settings переопределён, просто добавьте ключи:
        return {
            **base,
            'model_path': self.model_path.text(),
            'threshold': self.threshold.value() / 100,
            'resolution': self.resolution.text(),
            'show_confidence': self.show_confidence.isChecked(),
            'report_time': self.report_time.time().toString("HH:mm"),
            'belt_stop_threshold': self.belt_stop_threshold.value(),
            'telegram_bot_token': self.telegram_token_input.text().strip(),
            'telegram_chat_id': self.telegram_chat_id_input.text().strip(),
            'telegram_enabled': self.telegram_enabled_checkbox.isChecked(),
            'vk_group_id': self.vk_group_id_input.text().strip(),
            'vk_peer_id': self.vk_peer_id_input.text().strip(),      #  НОВОЕ
            'vk_access_token': self.vk_token_input.text().strip(),  #  НОВОЕ
            'vk_enabled': self.vk_enabled_checkbox.isChecked(),
            'standard_mail_enabled': self.std_mail_checkbox.isChecked(),
            'corporate_mail_enabled': self.corp_mail_checkbox.isChecked()
        }

    def save_settings(self):
        if self.parent():
            self.parent().current_settings = self.get_settings()
            logger.info("Settings saved.")
        self.accept()

