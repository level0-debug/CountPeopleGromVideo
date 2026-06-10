import smtplib
import os
import sys  # 🔥 ДОБАВЛЕНО: требуется для определения режима запуска
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from email.utils import formataddr
from logger import logger

# 🔥 КЛЮЧЕВОЕ ИСПРАВЛЕНИЕ: Корректный путь рядом с .exe или .py
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(BASE_DIR, 'mail_config.xml')


def load_email_config():
    """Загружает конфигурацию из mail_config.xml"""
    try:
        if not os.path.exists(CONFIG_PATH):
            logger.error(f"❌ Файл mail_config.xml не найден по пути: {CONFIG_PATH}")
            return None

        tree = ET.parse(CONFIG_PATH)
        root = tree.getroot()
        configs = {}

        for mode in ['standard', 'corporate']:
            node = root.find(mode)
            if node is None:
                continue

            login = node.find('smtp_login').text.strip()
            password = node.find('smtp_password').text.strip()
            recipients_raw = node.find('recipients').text.strip()

            configs[mode] = {
                'active': node.find('active').text.lower() == 'true',
                'server': node.find('smtp_server').text.strip(),
                'port': int(node.find('smtp_port').text),
                'login': login,
                'password': password,
                'recipients': [r.strip() for r in recipients_raw.split(',') if r.strip()]
            }
        return configs

    except Exception as e:
        logger.error(f"❌ Ошибка парсинга mail_config.xml: {e}")
        import traceback
        logger.debug(traceback.format_exc())
        return None


def _send_email_via_smtp(cfg, subject, body, file_paths):
    """Внутренняя функция отправки по одному SMTP-каналу"""
    sender_addr = cfg['login'] if cfg['login'] else (cfg['recipients'][0] if cfg['recipients'] else 'system@local')
    msg = MIMEMultipart()
    msg['From'] = formataddr(("Система мониторинга", sender_addr))
    msg['To'] = ", ".join(cfg['recipients'])
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain', 'utf-8'))

    files = file_paths if isinstance(file_paths, (list, tuple)) else [file_paths]
    for fp in files:
        if os.path.isfile(fp):
            with open(fp, "rb") as f:
                part = MIMEBase('application', 'octet-stream')
                part.set_payload(f.read())
                encoders.encode_base64(part)
                part.add_header('Content-Disposition', f'attachment; filename*="UTF-8\'\'{os.path.basename(fp)}"')
                msg.attach(part)

    server = None
    try:
        port = cfg['port']

        # 1. Создаем соединение
        if port == 465:
            server = smtplib.SMTP_SSL(cfg['server'], port, timeout=15)
        else:
            server = smtplib.SMTP(cfg['server'], port, timeout=15)

        # 🔥 КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: Вызываем ehlo() СРАЗУ для любого типа соединения
        # Это нужно, чтобы сервер вернул список расширений (включая AUTH)
        server.ehlo()

        # 2. Если порт требует STARTTLS (обычно 587 или 25)
        if port in (25, 587):
            server.starttls()
            server.ehlo()  # После STARTTLS нужно снова запросить расширения

        # 3. Авторизация
        if cfg['login'] and cfg['password']:
            if server.has_extn('AUTH'):
                server.login(cfg['login'], cfg['password'])
                logger.debug(f"✅ Авторизация на {cfg['server']} выполнена ")
            else:
                logger.warning(f"⚠️ Сервер {cfg['server']} не поддерживает SMTP AUTH. Отправляем без авторизации. ")
        else:
            logger.warning(f"⚠️ Не указаны логин/пароль для {cfg['server']}. Отправляем без авторизации. ")

        server.sendmail(sender_addr, cfg['recipients'], msg.as_string())
        logger.info(f"✅ Письмо отправлено через {cfg['server']}:{port}")
        return True

    except smtplib.SMTPAuthenticationError:
        logger.error(f"❌ Ошибка аутентификации ({cfg['server']})")
    except Exception as e:
        logger.error(f"❌ Ошибка отправки ({cfg['server']}:{port}): {e}")
        import traceback
        logger.debug(traceback.format_exc())  # 🔥 Полный стек для диагностики
        return False
    finally:
        if server:
            try:
                server.quit()
            except:
                pass
    return False


def send_email_with_attachment(subject, body, attachments_by_mode: dict):
    """
    Универсальная функция отправки отчёта.
    attachments_by_mode: словарь, где ключи - 'standard'/'corporate',
    а значения - списки путей к файлам.
    """
    config = load_email_config()
    if not config:
        return False

    results = {'standard': False, 'corporate': False}
    any_active = False

    for mode, cfg in config.items():
        if cfg['active'] and cfg['recipients']:
            any_active = True

            # 🔥 Получаем файлы именно для этого режима отправки
            files_to_send = attachments_by_mode.get(mode, [])

            if not files_to_send:
                logger.info(f"ℹ️ Пропуск отправки для режима '{mode}': нет файлов для отправки.")
                continue

            # Отправляем только те файлы, которые положены для этого режима
            results[mode] = _send_email_via_smtp(cfg, subject, body, files_to_send)

    if not any_active:
        logger.info("ℹ️ Email отправка пропущена: все каналы отключены в настройках.")
        return False

    success = any(results.values())
    logger.info(f"📊 Итог отправки: Стандарт={results['standard']}, Корп={results['corporate']}")
    return success