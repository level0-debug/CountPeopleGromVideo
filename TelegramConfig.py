import xml.etree.ElementTree as ET
import os
from logger import logger


class TelegramConfig:
    """Менеджер конфигурации Telegram (XML)"""

    CONFIG_FILE = 'telegram_config.xml'

    def __init__(self):
        self.settings = self.load_settings()

    def load_settings(self):
        """Загружает настройки из telegram_config.xml"""
        defaults = {
            'enabled': False,
            'bot_token': '',
            'chat_id': ''
        }

        if not os.path.exists(self.CONFIG_FILE):
            logger.info(f"Telegram config not found, creating default")
            self.save_settings(defaults)
            return defaults

        try:
            tree = ET.parse(self.CONFIG_FILE)
            root = tree.getroot()

            enabled = root.find('enabled')
            token = root.find('bot_token')
            chat_id = root.find('chat_id')

            settings = {
                'enabled': enabled.text.lower() == 'true' if enabled is not None else False,
                'bot_token': token.text if token is not None else '',
                'chat_id': chat_id.text if chat_id is not None else ''
            }

            logger.info("✅ Telegram config loaded")
            return settings

        except Exception as e:
            logger.exception(f"Error loading Telegram config: {e}")
            return defaults

    def save_settings(self, settings):
        """Сохраняет настройки в telegram_config.xml"""
        try:
            root = ET.Element('telegram_config')

            enabled = ET.SubElement(root, 'enabled')
            enabled.text = str(settings.get('enabled', False)).lower()

            token = ET.SubElement(root, 'bot_token')
            token.text = settings.get('bot_token', '')

            chat_id = ET.SubElement(root, 'chat_id')
            chat_id.text = settings.get('chat_id', '')

            # Форматирование
            self._indent(root)

            tree = ET.ElementTree(root)
            tree.write(self.CONFIG_FILE, encoding='utf-8', xml_declaration=True)

            logger.info("✅ Telegram config saved")
            return True

        except Exception as e:
            logger.exception(f"Error saving Telegram config: {e}")
            return False

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def _indent(self, elem, level=0):
        i = "\n" + level * "  "
        if len(elem):
            if not elem.text or not elem.text.strip():
                elem.text = i + "  "
            for elem in elem:
                self._indent(elem, level + 1)
            if not elem.tail or not elem.tail.strip():
                elem.tail = i