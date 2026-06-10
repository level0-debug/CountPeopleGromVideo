import json
import random
import time
import requests
from PyQt5.QtCore import QThread, pyqtSignal, QObject

from VKAPIClient import VKAPIClient
from logger import logger
from vk_utils import make_vk_inline_keyboard

class VKBotThread(QThread):
    command_received = pyqtSignal(str, int)  # (command, peer_id)
    error_occurred = pyqtSignal(str)

    def __init__(self, group_id, access_token, parent=None):
        super().__init__(parent)
        self.group_id = str(group_id).lstrip('-') if group_id else ''
        self.access_token = access_token
        self.running = False
        self.server, self.key, self.ts = None, None, None
        self.poll_interval = 2

    def run(self):
        self.running = True
        logger.info(f"🤖 VK bot poller started (group: {self.group_id})")
        self._init_longpoll()

        while self.running:
            if not self.server:
                time.sleep(2)
                continue
            try:
                # 🔥 Универсальный способ: если server уже содержит протокол — используем как есть
                if self.server.startswith(('http://', 'https://')):
                    url = f"{self.server}?act=a_check&key={self.key}&ts={self.ts}&wait=25"
                else:
                    url = f"https://{self.server}?act=a_check&key={self.key}&ts={self.ts}&wait=25"
                resp = requests.get(url, timeout=30).json()


                if resp.get('failed'):
                    logger.warning(f"VK Long Poll failed (code {resp['failed']}), re-init...")
                    self._init_longpoll()
                    time.sleep(1)
                    continue

                self.ts = resp['ts']
                for update in resp.get('updates', []):
                    obj = update.get('object', {})
                    if update['type'] == 'message_new':
                        msg = obj.get('message', {})
                        text = (msg.get('text', '') or '').strip().lower()
                        peer_id = msg.get('peer_id')
                        self._handle_text_command(text, peer_id)
                    elif update['type'] == 'message_event':
                        self._handle_callback(obj)
            except Exception as e:
                logger.exception(f"VK poller error: {e}")
                self.error_occurred.emit(str(e))
                time.sleep(self.poll_interval)

    def _init_longpoll(self):
        try:
            url = "https://api.vk.com/method/groups.getLongPollServer"
            resp = requests.get(url, params={
                'group_id': self.group_id,
                'access_token': self.access_token,
                'v': '5.199'
            }, timeout=10).json()
            if 'response' in resp:
                self.server = resp['response']['server']
                self.key = resp['response']['key']
                self.ts = resp['response']['ts']
                logger.info("✅ VK Long Poll server initialized")
            else:
                logger.error(f"VK getLongPollServer failed: {resp}")
        except Exception as e:
            logger.exception(f"VK init longpoll: {e}")

    def _handle_text_command(self, text, peer_id):
        if not peer_id: return
        cmd_map = {'статус': 'callback:full_report',
                    'помощь': 'callback:help', 'start': '/start'}
        cmd = text if text.startswith('/') else cmd_map.get(text, text)
        if cmd in ['/status', '/help', '/start',
                   'callback:full_report',  'callback:groups_only', 'callback:help']:
            self.command_received.emit(cmd, peer_id)

    def _handle_callback(self, obj):
        event_id = obj.get('event_id')
        user_id = obj.get('user_id')
        peer_id = obj.get('peer_id')
        raw_payload = obj.get('payload', '{}')

        # 🔍 Лог для отладки (можно удалить после проверки)
        logger.debug(f"🔍 Raw VK payload: {repr(raw_payload)}")

        payload = {}
        if isinstance(raw_payload, dict):
            payload = raw_payload
        elif isinstance(raw_payload, str):
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError as e:
                logger.error(f"❌ JSON parse error in VK payload: {e} | Raw: {raw_payload}")
        else:
            logger.warning(f"⚠️ Unexpected payload type: {type(raw_payload)}")

        cmd = payload.get('cmd', '') if isinstance(payload, dict) else ''
        logger.info(f"📥 Parsed callback cmd: '{cmd}' from peer_id {peer_id}")

        self.command_received.emit(f"callback:{cmd}", peer_id)
        self._send_callback_answer(event_id, user_id, peer_id)

    def _send_callback_answer(self, event_id, user_id, peer_id):
        try:
            url = "https://api.vk.com/method/messages.sendMessageEventAnswer"
            requests.post(url, data={
                'access_token': self.access_token,
                'v': '5.199',
                'event_id': event_id,
                'user_id': user_id,
                'peer_id': peer_id,
                'event_data': json.dumps({"event_id": event_id})  # 🔥 Убран пробел в ключе!
            }, timeout=5)
        except Exception as e:
            logger.error(f"VK callback answer error: {e}")

    def stop(self):
        self.running = False


class VKBotManager(QObject):
    def __init__(self, access_token):
        super().__init__()
        self.api = VKAPIClient(access_token)
        self.access_token = access_token
        self._last_req = 0

    def _rate_limit(self):
        now = time.time()
        if now - self._last_req < 0.4: time.sleep(0.4)
        self._last_req = time.time()

    def send_message(self, peer_id, text, keyboard=None):
        return self.api.send_message(peer_id, text, keyboard)

    def _make_kb(self, buttons):
        """buttons: [[{'text': '...', 'cmd': '...'}]]"""
        kb = {"inline": True, "buttons": []}
        for row in buttons:
            kb["buttons"].append([{
                "action": {"type": "callback", "label": b["text"], "payload": json.dumps({"cmd": b["cmd"]})},
                "color": b.get("color", "primary")
            } for b in row])
        return kb



    # def send_group_status_report(self, groups_data, peer_id):
    #     message = f"📊 Статус всех групп\n\n"
    #     message += f"Время: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
    #     message += f"Всего групп: {len(groups_data)}\n\n"
    #
    #     for group in groups_data:
    #         status_icon = "✅" if group['status'] == 'working' else "❌"
    #         status_text = "Работает" if group['status'] == 'working' else "⚠️ Остановлена"
    #         count = group.get('total_count', 0)
    #         people_icon = "👥" if count > 0 else "🚶"
    #         message += f"{status_icon} {group['name']} — {status_text} | {people_icon} {count} чел.\n"
    #
    #     keyboard = make_vk_inline_keyboard([
    #         [{'label': '🔄 Обновить статус', 'cmd': 'refresh_status', 'color': 'primary'}],
    #         [{'label': '📊 Только группы', 'cmd': 'groups_only', 'color': 'default'}],
    #         [{'label': '🔴 Проблемные', 'cmd': 'problem_groups', 'color': 'negative'}]
    #     ])
    #     return self.send_message(peer_id, message, keyboard)

    def send_problem_groups_report(self, groups_data, peer_id):
        probs = [g for g in groups_data if g['status'] == 'stopped']
        if not probs:
            msg = "✅ Все группы работают нормально!\n🎉 Проблем не обнаружено."
        else:
            msg = f"🔴 Проблемные группы\n\n⏰ Время: {time.strftime('%Y-%m-%d %H:%M:%S')}\n📦 Всего проблемных: {len(probs)}\n\n"
            for g in probs:
                count = g.get('total_count', 0)
                msg += f"❌ {g['name']} | {count} чел.\n"

        keyboard = make_vk_inline_keyboard([
            [{'label': '📊 Статус лент', 'cmd': 'full_report', 'color': 'primary'}],
            [{'label': '🔄 Обновить', 'cmd': 'problem_groups', 'color': 'default'}]
        ])
        return self.send_message(peer_id, msg, keyboard)

    def send_groups_only_report(self, groups_data, peer_id):
        w = sum(1 for g in groups_data if g['status'] == 'working')
        s = len(groups_data) - w
        total_people = sum(g.get('total_count', 0) for g in groups_data)

        msg = f"📋 Статус работы сортировочных линий КПО «Нева»\n\n"
        msg += f"✅ Работают: {w}\n❌ Остановлены: {s}\n👥 Всего людей: {total_people}\n\n"

        for g in groups_data:
            count = g.get('total_count', 0)
            msg += f"{'✅' if g['status'] == 'working' else '❌'} {g['name']} — {count} чел.\n"

        kb = make_vk_inline_keyboard([
            #[{'label': '📊 Статус лент', 'cmd': 'full_report', 'color': 'primary'}],
            #[{'label': '🔴 Неработающие ленты', 'cmd': 'problem_groups', 'color': 'negative'}],
            [{'label': '🔄 Обновить', 'cmd': 'full_report', 'color': 'default'}]
        ])
        return self.send_message(peer_id, msg, kb)

    def send_welcome_message(self, peer_id):
        """Отправляет приветственное сообщение с inline-кнопками"""
        message = """🤖 Бот мониторинга конвейерных лент

Добро пожаловать в систему мониторинга!

Доступные команды:
/status — Полный отчёт
/problems — Проблемные группы
/short — Краткий статус

Или используйте кнопки ниже:"""

        # 🔥 INLINE KEYBOARD для VK
        keyboard = make_vk_inline_keyboard([
           # [{'label': '📊 Полный отчёт', 'cmd': 'full_report', 'color': 'primary'}],
            [{'label': '📊 Статус лент', 'cmd': 'full_report', 'color': 'default'}],
            #[{'label': '🔴 Неработающие ленты', 'cmd': 'problem_groups', 'color': 'negative'}],
            [{'label': '❓ FAQ', 'cmd': 'help', 'color': 'default'}]
        ])

        return self.send_message(peer_id, message, keyboard)


    def check_permissions(self, group_id):
            """Проверяет права токена и настройки сообщества"""
            try:
                # 1. Проверяем токен
                url = "https://api.vk.com/method/groups.getById"
                resp = requests.get(url, params={
                    'access_token': self.access_token,
                    'v': '5.199',
                    'group_id': group_id,
                    'fields': 'can_message'
                }, timeout=10).json()

                if 'error' in resp:
                    return False, f"Token error: {resp['error'].get('error_msg')}"

                # 2. Проверяем, включены ли сообщения
                group = resp['response']['items'][0]
                if not group.get('can_message'):
                    return False, "Сообщения сообщества отключены в настройках"

                # 3. Проверяем Long Poll настройки
                url = "https://api.vk.com/method/groups.getLongPollSettings"
                resp = requests.get(url, params={
                    'access_token': self.access_token,
                    'v': '5.199',
                    'group_id': group_id
                }, timeout=10).json()

                if 'error' in resp:
                    return False, f"Long Poll check failed: {resp['error'].get('error_msg')}"

                settings = resp['response']
                if not settings.get('message_new'):
                    return False, "Событие 'message_new' не включено в Long Poll"

                return True, "OK"

            except Exception as e:
                return False, str(e)

