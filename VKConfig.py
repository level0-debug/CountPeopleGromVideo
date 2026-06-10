import xml.etree.ElementTree as ET
import os
from logger import logger


class VKConfig:
    CONFIG_FILE = 'vk_config.xml'

    def __init__(self):
        self.settings = self.load_settings()

    def load_settings(self):
        defaults = {'enabled': False, 'group_id': '', 'peer_id': '', 'access_token': ''}
        if not os.path.exists(self.CONFIG_FILE):
            self.save_settings(defaults)
            return defaults

        try:
            tree = ET.parse(self.CONFIG_FILE)
            root = tree.getroot()
            return {
                'enabled': root.find('enabled').text.lower() == 'true' if root.find('enabled') is not None else False,
                'group_id': root.find('group_id').text.strip() if root.find('group_id') is not None else '',
                'peer_id': root.find('peer_id').text.strip() if root.find('peer_id') is not None else '',
                'access_token': root.find('access_token').text.strip() if root.find('access_token') is not None else ''
            }
        except Exception as e:
            logger.exception(f"VK config load error: {e}")
            return defaults

    def save_settings(self, settings):
        try:
            root = ET.Element('vk_config')
            ET.SubElement(root, 'enabled').text = str(settings.get('enabled', False)).lower()
            ET.SubElement(root, 'group_id').text = str(settings.get('group_id', ''))
            ET.SubElement(root, 'peer_id').text = str(settings.get('peer_id', ''))
            ET.SubElement(root, 'access_token').text = str(settings.get('access_token', ''))
            tree = ET.ElementTree(root)
            tree.write(self.CONFIG_FILE, encoding='utf-8', xml_declaration=True)
            return True
        except Exception as e:
            logger.exception(f"VK config save error: {e}")
            return False

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)