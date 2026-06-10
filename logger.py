import os
import logging
import sys
from logging.handlers import RotatingFileHandler


def setup_logger(name: str = "app", log_dir: str = "log", level: int = logging.INFO) -> logging.Logger:
    """Создаёт логгер с ротацией файлов и защитой от дублирования хендлеров."""

    # 1. Гарантированно создаём папку для логов
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "app.log")

    logger = logging.getLogger(name)

    # 🔥 Защита от дублирования хендлеров при повторных импортах
    if logger.handlers:
        return logger

    logger.setLevel(level)
    logger.propagate = False  # Отключаем передачу логов в родительские логгеры

    # 2. Подробный формат, критичный для многопоточных приложений
    formatter = logging.Formatter(
        '%(asctime)s | %(levelname)-8s | %(threadName)-20s | %(module)s:%(lineno)d | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # 3. Файловый хендлер с ротацией (10 МБ × 5 файлов = 50 МБ максимум)
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,  # Хранить 5 старых файлов
        encoding='utf-8',  # Корректная работа с кириллицей
        delay=False  # Создавать файл сразу
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # 4. Консольный хендлер (stdout)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger


# Глобальный экземпляр для импорта: `from logger import logger`
logger = setup_logger()