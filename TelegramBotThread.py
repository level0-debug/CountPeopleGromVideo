import json

from PyQt5.QtCore import QThread, pyqtSignal, QObject
import requests
import time
from logger import logger


class TelegramBotThread(QThread):
    """Поток для получения команд от Telegram бота"""
    command_received = pyqtSignal(str)  # Сигнал: получена команда
    error_occurred = pyqtSignal(str)  # Сигнал: ошибка

    def __init__(self, bot_token, chat_id, parent=None):
        super().__init__(parent)
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.running = False
        self.last_update_id = 0
        self.poll_interval = 2  # Опрос каждые 2 секунды
        self.consecutive_409_errors = 0

    def run(self):
        self.running = True
        logger.info(f"🤖 Telegram bot poller started (chat_id: {self.chat_id})")

        # 🔥 При запуске пробуем удалить webhook (на всякий случай)
        self._delete_webhook()

        while self.running:
            try:
                updates = self.get_updates()

                # 🔥 Сбрасываем счётчик ошибок при успешном ответе
                self.consecutive_409_errors = 0

                for update in updates:
                    update_id = update.get('update_id', 0)

                    if update_id <= self.last_update_id:
                        continue

                    self.last_update_id = update_id

                    message = update.get('message', {})
                    chat_id_msg = message.get('chat', {}).get('id')
                    text = message.get('text', '')

                    if str(chat_id_msg) == str(self.chat_id):
                        logger.info(f"📩 Command received from Telegram: {text}")
                        self.command_received.emit(text)

                    callback = update.get('callback_query', {})
                    if callback:
                        callback_id = callback.get('id')
                        data = callback.get('data', '')
                        logger.info(f"🔘 Button pressed: {data}")
                        self.command_received.emit(f"callback:{data}")
                        self.answer_callback(callback_id)

            except Exception as e:
                error_str = str(e)

                # 🔥 Специальная обработка ошибки 409
                if '409' in error_str:
                    self.consecutive_409_errors += 1
                    logger.warning(f"⚠️ Telegram 409 Conflict (attempt {self.consecutive_409_errors})")

                    # 🔥 Если 3 ошибки подряд — пробуем удалить webhook
                    if self.consecutive_409_errors >= 3:
                        logger.warning("🔧 Attempting to delete webhook due to repeated 409 errors")
                        self._delete_webhook()
                        self.consecutive_409_errors = 0

                    # 🔥 Ждём дольше перед следующей попыткой
                    time.sleep(5)
                    continue

                logger.exception(f"Error in Telegram bot poller: {e}")
                self.error_occurred.emit(error_str)

            time.sleep(self.poll_interval)

    def _delete_webhook(self):
        """Удаляет webhook (если установлен)"""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/deleteWebhook"
            response = requests.post(url, timeout=10)

            if response.status_code == 200:
                logger.info("✅ Telegram webhook deleted successfully")
            else:
                logger.warning(f"⚠️ Failed to delete webhook: {response.status_code}")

        except Exception as e:
            logger.exception(f"Error deleting webhook: {e}")

    def get_updates(self):
        """Получает обновления от Telegram API"""
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        params = {
            'offset': self.last_update_id + 1,
            'timeout': 10
        }

        response = requests.get(url, params=params, timeout=15)

        if response.status_code == 200:
            return response.json().get('result', [])
        elif response.status_code == 409:
            # 🔥 Вызываем исключение для обработки в run()
            raise Exception(f"Telegram 409 Conflict: {response.text}")
        else:
            logger.error(f"Telegram getUpdates error: {response.status_code}")
            return []

    def answer_callback(self, callback_id):
        """Подтверждает нажатие кнопки"""
        url = f"https://api.telegram.org/bot{self.bot_token}/answerCallbackQuery"
        data = {'callback_query_id': callback_id}
        requests.post(url, json=data, timeout=5)

    def stop(self):
        self.running = False
        self.wait()


class TelegramBotManager(QObject):
    """Менеджер для отправки сообщений и клавиатур в Telegram"""

    def __init__(self, bot_token, chat_id):
        super().__init__()
        self.bot_token = bot_token
        self.chat_id = chat_id

    def send_message(self, text, reply_markup=None, parse_mode='HTML'):
        """Отправляет сообщение с клавиатурой (Reply или Inline)"""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            data = {
                'chat_id': self.chat_id,
                'text': text,
                'parse_mode': parse_mode,
                'disable_web_page_preview': True
            }

            if reply_markup:
                # 🔥 Определяем тип клавиатуры
                if 'inline_keyboard' in reply_markup:
                    data['reply_markup'] = json.dumps(reply_markup)
                elif 'keyboard' in reply_markup:
                    data['reply_markup'] = json.dumps(reply_markup)

            response = requests.post(url, json=data, timeout=10)

            if response.status_code == 200:
                logger.info(f"✅ Telegram message sent ({len(text)} chars)")
                return True
            else:
                logger.error(f"Telegram send error: {response.status_code} - {response.text}")
                return False

        except Exception as e:
            logger.exception(f"Error sending Telegram message: {e}")
            return False

    def remove_reply_keyboard(self):
        """Удаляет постоянную клавиатуру из поля ввода"""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            data = {
                'chat_id': self.chat_id,
                'text': '❌ Клавиатура удалена. Используйте /help для возврата.',
                'reply_markup': json.dumps({'remove_keyboard': True})
            }

            response = requests.post(url, json=data, timeout=10)
            return response.status_code == 200

        except Exception as e:
            logger.exception(f"Error removing keyboard: {e}")
            return False

    def send_group_status_report(self, groups_data):
        """
        Отправляет полный отчёт по группам

        groups_data: список словарей [{
            'name': 'Группа 1',
            'status': 'working',
            'sources': [{'path': 'rtsp://...', 'status': 'working', 'count': 5}]
        }]
        """
        # Формируем сообщение
        message = "📊 <b>Статус всех групп</b>\n\n"
        message += f"<b>Время:</b> {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        message += f"<b>Всего групп:</b> {len(groups_data)}\n\n"

        for group in groups_data:
            status_icon = "✅" if group['status'] == 'working' else "❌"
            status_text = "Работает" if group['status'] == 'working' else "⚠️ Не работает"

            message += f"{status_icon} <b>{group['name']}</b> — {status_text}\n"

            for source in group['sources']:
                src_icon = "🟢" if source['status'] == 'working' else "🔴"
                message += f"   {src_icon} <code>{self._truncate_path(source['path'])}</code>\n"
                message += f"       Объектов: {source['count']} | Лента: {source['status']}\n"

            message += "\n"

        # Клавиатура с кнопками
        keyboard = {
            'inline_keyboard': [
                [{'text': '🔄 Обновить статус', 'callback_data': 'refresh_status'}],
                [{'text': '📊 Только группы', 'callback_data': 'groups_only'}],
                [{'text': '🔴 Проблемные группы', 'callback_data': 'problem_groups'}]
            ]
        }

        return self.send_message(message, reply_markup=keyboard)

    def send_problem_groups_report(self, groups_data):
        """Отправляет отчёт только по проблемным группам"""
        problem_groups = [g for g in groups_data if g['status'] == 'stopped']

        if not problem_groups:
            message = "✅ <b>Все группы работают нормально!</b>\n\n🎉 Проблем не обнаружено."
        else:
            message = "🔴 <b>Проблемные группы</b>\n\n"
            message += f"<b>Время:</b> {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            message += f"<b>Всего проблем:</b> {len(problem_groups)}\n\n"

            for group in problem_groups:
                message += f"❌ <b>{group['name']}</b>\n"
                for source in group['sources']:
                    if source['status'] == 'stopped':
                        message += f"   🔴 <code>{self._truncate_path(source['path'])}</code>\n"
                message += "\n"

        keyboard = {
            'inline_keyboard': [
                [{'text': '📊 Полный отчёт', 'callback_data': 'full_report'}],
                [{'text': '🔄 Обновить', 'callback_data': 'refresh_status'}]
            ]
        }

        return self.send_message(message, reply_markup=keyboard)

    def send_groups_only_report(self, groups_data):
        """Отправляет краткий отчёт только по группам"""
        message = "📋 <b>Статус групп (кратко)</b>\n\n"

        working = sum(1 for g in groups_data if g['status'] == 'working')
        stopped = len(groups_data) - working

        message += f"✅ Работают: {working}\n"
        message += f"❌ Не работают: {stopped}\n\n"

        for group in groups_data:
            icon = "✅" if group['status'] == 'working' else "❌"
            message += f"{icon} {group['name']}\n"

        keyboard = {
            'inline_keyboard': [
                [{'text': '📊 Подробно', 'callback_data': 'full_report'}],
                [{'text': '🔄 Обновить', 'callback_data': 'refresh_status'}]
            ]
        }

        return self.send_message(message, reply_markup=keyboard)

    def send_welcome_message(self):
        """Отправляет приветственное сообщение с постоянной клавиатурой"""
        message = """
    🤖 <b>Бот мониторинга конвейерных лент</b>

    Я могу отправлять статус всех групп по запросу.

    <b>Доступные команды:</b>
    /status — Полный отчёт по всем группам
    /problems — Только проблемные группы
    /short — Краткий статус групп
    /help — Эта справка

    <b>Или используйте кнопки ниже:</b>
        """

        # 🔥 REPLY KEYBOARD (в поле ввода, постоянная)
        keyboard = {
            'keyboard': [
                [{'text': '/status'}, {'text': '/problems'}],  # ❌ БЫЛО: '📊 Полный отчёт'
                [{'text': '/short'}, {'text': '/help'}]  # ❌ БЫЛО: '📋 Кратко'
            ],
            'resize_keyboard': True,
            'one_time_keyboard': False,
            'persistent': True
        }

        return self.send_message(message, reply_markup=keyboard)

    def _truncate_path(self, path, max_length=40):
        """Сокращает длинный путь для отображения"""
        if len(path) <= max_length:
            return path

        # Показываем начало и конец
        return f"{path[:20]}...{path[-15:]}"