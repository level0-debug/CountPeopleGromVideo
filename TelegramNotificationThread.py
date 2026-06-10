import datetime
import json
import threading
from collections import deque

from PyQt5.QtCore import QThread, pyqtSignal
import requests
from logger import logger
import time


class TelegramNotificationThread(QThread):
    """Поток для отправки уведомлений в Telegram"""
    finished = pyqtSignal(bool)
    error = pyqtSignal(str)

    def __init__(self, bot_token, chat_id, message, parent=None):
        super().__init__(parent)
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.message = message
        self.running = False

    # В классе TelegramNotificationThread, метод run():

    def run(self):
        self.running = True
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            data = {
                'chat_id': self.chat_id,
                'text': self.message,
                'parse_mode': 'HTML'
            }

            response = requests.post(url, json=data, timeout=10)

            if response.status_code == 200:
                logger.info(f"✅ Telegram notification sent")
                self.finished.emit(True)
                # 🔥 НОВОЕ: Обновляем cooldown сразу после успешной отправки
                if hasattr(self, 'on_success_callback') and self.on_success_callback:
                    self.on_success_callback()
            else:
                error_msg = f"Telegram API error: {response.status_code} - {response.text}"
                logger.error(error_msg)
                self.error.emit(error_msg)
                self.finished.emit(False)

        except Exception as e:
            error_msg = f"Telegram notification error: {str(e)}"
            logger.exception(error_msg)
            self.error.emit(error_msg)
            self.finished.emit(False)

        self.running = False

    def stop(self):
        self.running = False


class TelegramNotifier:
    """Менеджер уведомлений Telegram"""

    def __init__(self, bot_token, chat_id):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.last_notification_time = {}
        self.notification_cooldown = 1

    def send_group_status_notification(self, group_name, status, source_path=None):
        current_time = time.time()

        # Проверка cooldown
        last_time = self.last_notification_time.get(group_name, 0)
        if current_time - last_time < self.notification_cooldown:
            logger.info(
                f"Telegram: Cooldown active for group {group_name} (wait {self.notification_cooldown - (current_time - last_time):.0f}s)")
            return None

        # Формирование сообщения
        if status == 'stopped':
            emoji = "🔴"
            status_text = "ОСТАНОВЛЕНА"
        else:
            emoji = "🟢"
            status_text = "РАБОТАЕТ"

        message = f"""
    {emoji} <b>Статус конвейерной ленты</b>

    <b>Группа:</b> {group_name}
    <b>Статус:</b> {status_text}
    <b>Время:</b> {time.strftime('%Y-%m-%d %H:%M:%S')}
    {f'<b>Источник:</b> {source_path}' if source_path else ''}
        """.strip()

        # 🔥 НОВОЕ: Callback для обновления cooldown
        def on_success():
            self.last_notification_time[group_name] = time.time()
            logger.info(f"✅ Cooldown updated for {group_name}")

        thread = TelegramNotificationThread(
            bot_token=self.bot_token,
            chat_id=self.chat_id,
            message=message
        )
        # Передаём callback в поток
        thread.on_success_callback = on_success

        thread.finished.connect(lambda: self._on_notification_finished(group_name, current_time))
        thread.start()

        return thread

    def _on_notification_finished(self, group_name, timestamp):
        self.last_notification_time[group_name] = timestamp

    def test_connection(self):
        """Проверка подключения к Telegram API"""
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/getMe"
            response = requests.get(url, timeout=10)

            if response.status_code == 200:
                bot_info = response.json().get('result', {})
                return True, f"Bot: @{bot_info.get('username', 'unknown')}"
            else:
                return False, f"API Error: {response.status_code}"

        except Exception as e:
            return False, str(e)


class TelegramNotificationQueue:
    """🔥 Очередь уведомлений с приоритетами и дедупликацией"""

    def __init__(self, max_size=100):
        self.queue = deque(maxlen=max_size)
        self.lock = threading.Lock()
        self.last_notifications = {}  # {key: timestamp} для дедупликации
        self.dedup_window = 300  # 5 минут окно дедупликации

    def add(self, notification, priority=0):
        """
        Добавляет уведомление в очередь
        priority: 0=normal, 1=high, 2=critical
        """
        with self.lock:
            # 🔥 Дедупликация
            dedup_key = f"{notification.get('type')}:{notification.get('group_name')}"
            current_time = time.time()

            if dedup_key in self.last_notifications:
                if current_time - self.last_notifications[dedup_key] < self.dedup_window:
                    logger.debug(f"⏭️ Skipping duplicate notification: {dedup_key}")
                    return False

            # 🔥 Добавляем с приоритетом
            self.queue.append({
                'priority': priority,
                'timestamp': current_time,
                'data': notification
            })
            self.last_notifications[dedup_key] = current_time

            # 🔥 Очищаем старые записи дедупликации
            self._cleanup_dedup_cache()

            return True

    def get(self):
        """Получает следующее уведомление (с учётом приоритета)"""
        with self.lock:
            if not self.queue:
                return None

            # 🔥 Сортируем по приоритету и времени
            sorted_queue = sorted(
                self.queue,
                key=lambda x: (-x['priority'], x['timestamp'])
            )

            notification = sorted_queue[0]
            self.queue.remove(notification)

            return notification

    def _cleanup_dedup_cache(self):
        """Очищает старые записи дедупликации"""
        current_time = time.time()
        expired_keys = [
            key for key, ts in self.last_notifications.items()
            if current_time - ts > self.dedup_window * 2
        ]
        for key in expired_keys:
            del self.last_notifications[key]

    def size(self):
        with self.lock:
            return len(self.queue)


class TelegramNotifierOptimized:
    """🔥 Оптимизированный нотификатор с очередью"""

    def __init__(self, bot_token, chat_id):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.base_url = f"https://api.telegram.org/bot{bot_token}"

        # 🔥 Очередь уведомлений
        self.queue = TelegramNotificationQueue(max_size=100)

        # 🔥 Настройки
        self.notification_cooldown = 300  # 5 минут между уведомлениями одной группы
        self.last_notification_time = {}  # {group_name: timestamp}
        self.request_timeout = 10
        self.max_retries = 3

        # 🔥 Статистика
        self.stats = {
            'sent': 0,
            'failed': 0,
            'skipped': 0
        }

    def send_notification(self, group_name, status, source_path=None, priority=0):
        """
        Добавляет уведомление в очередь
        priority: 0=normal, 1=high (stopped), 2=critical (signal_lost)
        """
        current_time = time.time()

        # 🔥 Проверка cooldown
        last_time = self.last_notification_time.get(group_name, 0)
        if current_time - last_time < self.notification_cooldown:
            logger.debug(f"⏭️ Cooldown active for {group_name}")
            self.stats['skipped'] += 1
            return False

        # 🔥 Формируем уведомление
        notification = {
            'type': 'belt_status',
            'group_name': group_name,
            'status': status,
            'source_path': source_path,
            'timestamp': current_time
        }

        # 🔥 Добавляем в очередь
        if self.queue.add(notification, priority=priority):
            logger.info(f"📱 Notification queued: {group_name} -> {status} (priority={priority})")
            return True

        return False

    def send_message(self, message, reply_markup=None):
        """🔥 Отправляет сообщение с retry логикой"""
        url = f"{self.base_url}/sendMessage"

        payload = {
            'chat_id': self.chat_id,
            'text': message,
            'parse_mode': 'HTML'
        }

        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)

        # 🔥 Retry с exponential backoff
        for attempt in range(self.max_retries):
            try:
                response = requests.post(
                    url,
                    json=payload,
                    timeout=self.request_timeout
                )

                if response.status_code == 200:
                    self.stats['sent'] += 1
                    logger.debug(f"✅ Telegram message sent successfully")
                    return True
                else:
                    logger.warning(f"⚠️ Telegram API error: {response.status_code}")

            except requests.exceptions.Timeout:
                logger.warning(f"⏱️ Request timeout (attempt {attempt + 1}/{self.max_retries})")

            except requests.exceptions.RequestException as e:
                logger.warning(f"❌ Request error: {e}")

            # 🔥 Exponential backoff
            if attempt < self.max_retries - 1:
                sleep_time = 2 ** attempt  # 2, 4, 8 секунд
                time.sleep(sleep_time)

        self.stats['failed'] += 1
        logger.error(f"❌ Failed to send Telegram message after {self.max_retries} attempts")
        return False

    def process_queue(self):
        """🔥 Обрабатывает очередь уведомлений (вызывается из рабочего потока)"""
        notification = self.queue.get()

        if not notification:
            return

        data = notification['data']
        group_name = data['group_name']
        status = data['status']
        source_path = data.get('source_path')

        # 🔥 Формируем сообщение
        if status == 'stopped':
            emoji = "🔴"
            title = "ЛЕНТА ОСТАНОВЛЕНА"
            priority = 1
        elif status == 'working':
            emoji = "🟢"
            title = "ЛЕНТА ЗАРАБОТАЛА"
            priority = 0
        elif status == 'signal_lost':
            emoji = "⚠️"
            title = "ПОТЕРЯ СИГНАЛА"
            priority = 2
        elif status == 'disconnected':  # 🔥 НОВОЕ
            emoji = "🔴 "
            title = "КАМЕРА НЕДОСТУПНА"
            priority = 2
        elif status == 'reconnected':  # 🔥 НОВОЕ
            emoji = "🟢 "
            title = "КАМЕРА ПОДКЛЮЧЕНА"
            priority = 0
        else:
            emoji = "📊"
            title = "СТАТУС"
            priority = 0

        message = f"""
{emoji} <b>{title}</b>

📋 <b>Группа:</b> {group_name}
📹 <b>Источник:</b> {source_path or 'Все источники'}
⏰ <b>Время:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
"""

        # 🔥 Отправляем с кнопками
        keyboard = {
            'inline_keyboard': [
                [{'text': '🔄 Обновить статус', 'callback_data': 'refresh_status'}]
            ]
        }

        if self.send_message(message, reply_markup=keyboard):
            self.last_notification_time[group_name] = time.time()
            logger.info(f"✅ Notification sent: {group_name} -> {status}")
        else:
            # 🔥 Возвращаем в очередь при ошибке
            self.queue.add(data, priority=priority)

    def get_stats(self):
        """Возвращает статистику уведомлений"""
        return {
            **self.stats,
            'queue_size': self.queue.size()
        }


class TelegramNotificationWorker(QThread):
    """🔥 Рабочий поток для обработки очереди Telegram уведомлений"""

    def __init__(self, notifier):
        super().__init__()
        self.notifier = notifier
        self.running = True
        self.check_interval = 2  # Проверка очереди каждые 2 секунды

    def run(self):
        logger.info("🔧 Telegram notification worker started")

        while self.running:
            try:
                # 🔥 Обрабатываем очередь
                if self.notifier:
                    self.notifier.process_queue()

                # 🔥 Логируем статистику каждые 5 минут
                if hasattr(self, '_last_stats_log'):
                    if time.time() - self._last_stats_log >= 300:
                        stats = self.notifier.get_stats()
                        logger.info(f"📊 Telegram stats: {stats}")
                        self._last_stats_log = time.time()
                else:
                    self._last_stats_log = time.time()

            except Exception as e:
                logger.exception(f"Error in Telegram worker: {e}")

            time.sleep(self.check_interval)

    def stop(self):
        self.running = False
        self.wait()