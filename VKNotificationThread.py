from datetime import datetime
import json
import random
import threading
import time
from collections import deque
from PyQt5.QtCore import QThread, pyqtSignal
import requests

from VKAPIClient import VKAPIClient
from logger import logger
from vk_utils import make_vk_inline_keyboard

class VKNotificationThread(QThread):
    finished = pyqtSignal(bool)
    error = pyqtSignal(str)

    def __init__(self, access_token, peer_id, message, keyboard=None, parent=None):
        super().__init__(parent)
        self.access_token = access_token
        self.peer_id = peer_id
        self.message = message
        self.keyboard = keyboard
        self.running = False

    def run(self):
        self.running = True
        try:
            url = "https://api.vk.com/method/messages.send"
            payload = {
                'access_token': self.access_token,
                'v': '5.199',
                'peer_id': int(self.peer_id),
                'message': self.message,
                'random_id': random.randint(-2**31, 2**31 - 1)
            }
            if self.keyboard:
                payload['keyboard'] = json.dumps(self.keyboard)

            response = requests.post(url, data=payload, timeout=10)
            data = response.json()

            if 'response' in data:
                self.finished.emit(True)
                if hasattr(self, 'on_success_callback') and self.on_success_callback:
                    self.on_success_callback()
            else:
                err = data.get('error', {}).get('error_msg', 'Unknown')
                logger.error(f"VK API error: {err}")
                self.error.emit(f"VK API error: {err}")
                self.finished.emit(False)
        except Exception as e:
            logger.exception(f"VK notification error: {e}")
            self.error.emit(str(e))
            self.finished.emit(False)
        self.running = False

    def stop(self):
        self.running = False


class VKNotificationQueue:
    def __init__(self, max_size=100):
        self.queue = deque(maxlen=max_size)
        self.lock = threading.Lock()
        self.last_notifications = {}
        self.dedup_window = 300

    def add(self, notification, priority=0):
        """
        Добавляет уведомление в очередь
        priority: 0=normal, 1=high, 2=critical
        """
        with self.lock:
            # 🔥 ИСПРАВЛЕНО: включаем status в ключ, чтобы stopped/working не считались дублями
            dedup_key = f"{notification.get('type')}:{notification.get('group_name')}:{notification.get('status')}"
            current_time = time.time()

            if dedup_key in self.last_notifications:
                if current_time - self.last_notifications[dedup_key] < self.dedup_window:
                    logger.debug(f"⏭️ Skipping duplicate notification: {dedup_key}")
                    return False

            # Добавляем с приоритетом
            self.queue.append({
                'priority': priority,
                'timestamp': current_time,
                'data': notification
            })
            self.last_notifications[dedup_key] = current_time

            # Очищаем старые записи дедупликации
            self._cleanup_dedup_cache()

            return True

    def get(self):
        with self.lock:
            if not self.queue: return None
            sorted_q = sorted(self.queue, key=lambda x: (-x['priority'], x['timestamp']))
            notif = sorted_q[0]
            self.queue.remove(notif)
            return notif

    def _cleanup_dedup_cache(self):
        now = time.time()
        expired = [k for k, ts in self.last_notifications.items() if now - ts > self.dedup_window * 2]
        for k in expired: del self.last_notifications[k]

    def size(self):
        with self.lock: return len(self.queue)



class VKNotifierOptimized:
    def __init__(self, access_token):
        self.api = VKAPIClient(access_token)
        self.access_token = access_token
        self.queue = VKNotificationQueue()
        self.notification_cooldown = 10
        self.last_notification_time = {}
        self.request_timeout = 10
        self.max_retries = 3
        self.stats = {'sent': 0, 'failed': 0, 'skipped': 0}
        self._last_request_time = 0

    def _rate_limit(self):
        """VK лимит ~3 запроса/сек. Делаем паузу 0.35 сек между запросами"""
        now = time.time()
        diff = now - self._last_request_time
        if diff < 0.35:
            time.sleep(0.35 - diff)
        self._last_request_time = time.time()

    def send_notification(self, group_name, status, peer_id=None, source_path=None, priority=0):
        """
        🔥 Production-ready: Добавляет уведомление в очередь VK

        Args:
            group_name (str): Имя группы конвейера
            status (str): 'working', 'stopped', 'signal_lost'
            peer_id (int, optional): ID пользователя/беседы в VK
            priority (int): 0=normal, 1=high, 2=critical

        Returns:
            bool: True если уведомление добавлено в очередь, False если отклонено
        """
        now = time.time()

        # === 🔥 1. Валидация peer_id (обязателен для отправки) ===
        if peer_id is None:
            logger.warning(f"⚠️ VK notification rejected: peer_id is None for group '{group_name}'")
            return False

        try:
            peer_id = int(peer_id)
        except (ValueError, TypeError):
            logger.error(f"❌ VK notification rejected: invalid peer_id '{peer_id}' for group '{group_name}'")
            return False

        # === 🔥 2. Определяем кулдаун в зависимости от критичности статуса ===
        if status in ['stopped', 'signal_lost']:
            # Критичные события: можно отправлять чаще
            min_interval = 60  # 1 минута
            log_level = logger.info
        else:
            # Обычные события ('working'): стандартный кулдаун
            min_interval = self.notification_cooldown  # 300 сек по умолчанию
            log_level = logger.debug

        # === 🔥 3. Проверка кулдауна (дедупликация) ===
        last_time = self.last_notification_time.get(group_name, 0)
        if now - last_time < min_interval:
            self.stats['skipped'] += 1
            log_level(
                f"⏭️ VK notification SKIPPED (cooldown {min_interval}s): "
                f"group='{group_name}', status='{status}', peer_id={peer_id}"
            )
            return False

        # === 🔥 4. Формируем уведомление ===
        notification = {
            'type': 'belt_status',
            'group_name': group_name,
            'status': status,
            'peer_id': peer_id,  # Сохраняем для process_queue()
            'source_path': source_path,
            'timestamp': now,
            'priority': priority
        }

        # === 🔥 5. Добавляем в очередь (с дедупликацией внутри queue.add) ===
        if self.queue.add(notification, priority=priority):
            logger.info(
                f"💬 VK notification QUEUED: group='{group_name}', status='{status}', "
                f"peer_id={peer_id}, priority={priority}"
            )
            return True
        else:
            # Очередь переполнена или дубликат в окне дедупликации
            self.stats['skipped'] += 1
            logger.warning(
                f"⚠️ VK notification DROPPED: queue full or duplicate, "
                f"group='{group_name}', status='{status}'"
            )
            return False

    def send_message(self, peer_id, text, keyboard=None):
        return self.api.send_message(peer_id, text, keyboard)

    def process_queue(self):
        notif = self.queue.get()
        if not notif:
            return

        data = notif['data']

        # 🔥 ИСПРАВЛЕНО: явно извлекаем source_path из data
        group = data['group_name']
        status = data['status']
        peer_id = data.get('peer_id')
        source_path = data.get('source_path')  # ✅ Теперь переменная определена

        # 🔥 РАСШИРЕННАЯ обработка статусов для VK
        if status == 'stopped':
            emoji = "🔴 "
            title = "ЛЕНТА ОСТАНОВЛЕНА"
        elif status == 'working':
            emoji = "🟢 "
            title = "ЛЕНТА ЗАРАБОТАЛА"
        elif status == 'signal_lost':
            emoji = "⚠️ "
            title = "ПОТЕРЯ СИГНАЛА"
        elif status == 'disconnected':
            emoji = "🔴 "
            title = "КАМЕРА НЕДОСТУПНА"
        elif status == 'reconnected':
            emoji = "🟢 "
            title = "КАМЕРА ПОДКЛЮЧЕНА"
        else:
            emoji = "📊 "
            title = "СТАТУС"

        # ✅ Теперь source_path корректно подставится в сообщение
        msg = f"{emoji} {title}\n📋 Группа: {group}\n📹 Источник: {source_path or 'Все источники'}\n⏰ Время: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"

        # 🔥 Кнопки только для статусов ленты
        keyboard = None
        if status in ['stopped', 'working', 'signal_lost']:
            keyboard = make_vk_inline_keyboard([[
                {'label': '📊 Статус лент', 'cmd': 'full_report', 'color': 'primary'}
            ]])

        if self.send_message(peer_id, msg, keyboard):
            self.last_notification_time[group] = time.time()
        else:
            self.queue.add(data, priority=notif['priority'])

    def get_stats(self):
        return {**self.stats, 'queue_size': self.queue.size()}


class VKNotificationWorker(QThread):
    def __init__(self, notifier):
        super().__init__()
        self.notifier = notifier
        self.running = True

    def run(self):
        logger.info("🔧 VK notification worker started")
        while self.running:
            try:
                if self.notifier: self.notifier.process_queue()
            except Exception as e:
                logger.exception(f"VK worker error: {e}")
            time.sleep(2)

    def stop(self):
        self.running = False