import json
import random
import time
import requests
from logger import logger


class VKAPIClient:
    """Единый клиент для отправки сообщений в VK API"""

    def __init__(self, access_token, rate_limit_delay=0.35, max_retries=3):
        self.access_token = access_token
        self.rate_limit_delay = rate_limit_delay
        self.max_retries = max_retries
        self._last_request_time = 0

    def _rate_limit(self):
        now = time.time()
        delay = self.rate_limit_delay - (now - self._last_request_time)
        if delay > 0:
            time.sleep(delay)
        self._last_request_time = time.time()

    def send_message(self, peer_id, text, keyboard=None):
        self._rate_limit()
        url = "https://api.vk.com/method/messages.send"

        payload = {
            'access_token': self.access_token,
            'v': '5.199',
            'peer_id': int(peer_id),
            'message': text,
            'random_id': random.randint(1, 2147483647),
            'parse_mode': 'html'
        }

        if keyboard:
            payload['keyboard'] = keyboard if isinstance(keyboard, str) else json.dumps(keyboard)

        for attempt in range(self.max_retries):
            try:
                resp = requests.post(url, data=payload, timeout=10)
                data = resp.json()
                if 'response' in data:
                    logger.debug(f"✅ VK message sent to peer_id={peer_id}")
                    return True
                logger.warning(f"⚠️ VK API error (attempt {attempt + 1}): {data.get('error', {})}")
            except Exception as e:
                logger.warning(f"❌ VK request failed (attempt {attempt + 1}): {e}")

            if attempt < self.max_retries - 1:
                time.sleep(2 ** attempt)

        return False