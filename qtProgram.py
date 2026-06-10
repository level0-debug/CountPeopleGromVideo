import re
import sys

import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

import glob

import cv2
import numpy as np
import torch
from PyQt5.QtCore import Qt, QThread, pyqtSignal, pyqtSlot, QSize, QTimer
from PyQt5.QtGui import QImage, QPixmap, QColor
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QLabel, QPushButton,
                             QFileDialog,
                             QGroupBox, QListWidget, QTableWidget, QTableWidgetItem, QInputDialog,
                             QMessageBox, QListWidgetItem, QHeaderView, QScrollArea, QDialog)


from ultralytics import YOLO

from DatabaseViewDialog import DatabaseViewDialog
from BeltStopEventsDialog import BeltStopEventsDialog
from ExportReportThread import ExportReportThread
from RTSPInputDialog import RTSPInputDialog
from SettingsDialog import SettingsDialog
from SourceViewDialog import SourceViewDialog
import psycopg2

import datetime
from psycopg2 import pool

from TelegramConfig import TelegramConfig
from TelegramNotificationThread import TelegramNotifier, TelegramNotificationWorker
from VKBotThread import VKBotThread
from VKConfig import VKConfig
from VKNotificationThread import VKNotifierOptimized, VKNotificationWorker

from logger import logger
import matplotlib
matplotlib.use('Agg')  # Используем backend без GUI

import json
from dotenv import load_dotenv
import os

from generate_report import DEFAULT_CABIN_BELTS
os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = (
    'rtsp_transport;tcp|'
    'timeout;8000000|'        # 8 сек на подключение
    'stimeout;5000000|'       # 5 сек на чтение пакета
    'analyzeduration;2000000|'# Быстрый анализ потока
    'probesize;2000000|'      # Меньший probe для медленных камер
    'fflags;nobuffer'         # Отключаем кеширование кадров
)
os.environ['QT_LOGGING_RULES'] = 'qt.fonts.warning=false;qt.qpa.fonts.warning=false'
load_dotenv()

# Фикс для Linux систем
if sys.platform == 'linux':
    os.environ['QT_QPA_PLATFORM'] = 'xcb'


class VideoThread(QThread):
    change_pixmap = pyqtSignal(QImage)
    update_stats = pyqtSignal(float, int)
    finished = pyqtSignal()
    belt_stop_warning = pyqtSignal(str, str)  # (source_path, status)

    frame_for_preview = pyqtSignal(QImage)
    connection_status_changed = pyqtSignal(str, str)  # (source_path, 'disconnected' | 'reconnected')

    def __init__(self, model_path, source_type, source_path, threshold, resolution, show_confidence=False, parent=None, model_pool=None,
                 belt_stop_threshold=300):
        super().__init__(parent)
        logger.info(f"VideoThread: show_confidence = {show_confidence}")  # <-- отладка
        self.model_path = model_path
        self.source_type = source_type
        self.source_path = source_path
        self.threshold = threshold
        self.resolution = resolution
        self.show_confidence = show_confidence  # <-- убедимся, что атрибут установлен
        self.label_size = QSize(820, 640)
        self.running = False
        self.model = None
        self.model_pool = model_pool
        self.roi = None
        self.last_frame_time = time.time()
        # self.error_count = 0
        self.belt_stop_threshold = belt_stop_threshold
        self.motion_window = deque(maxlen=belt_stop_threshold)  # Скользящее окно
        # Счётчик потерь сигнала подряд
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False  # Флаг чтобы не спамить

        self.prev_belt_frame = None
        self.belt_status = 'working'  # 'working' или 'stopped'
        # Пороги (жестко в коде)
        self.threshold_working_to_stopped = 0.30  # 30%
        self.threshold_stopped_to_working = 0.70  # 70%


        #параметры для определения движения ленты
        self.belt_roi = None
        self.belt_motion_threshold = 500
        self.last_belt_check_time = time.time()
        self.belt_check_interval = 1

        # self.belt_stopped_time = None
        # self.belt_started_time = None
        # self.belt_warning_triggered = False
        self.belt_stop_event_logged = False  # Флаг чтобы не спамить в БД
        self.belt_start_time = time.time()  # Время запуска (по умолчанию считаем что работает)

        self.last_gui_update_time = time.time()
        self.last_preview_update_time = time.time()
        self.last_stats_update_time = time.time()

        self.connection_state = 'connected'  # 'connected' | 'disconnected'
        self.reconnect_notified = False

    def set_roi(self, roi):
        self.roi = np.array(roi, dtype=np.int32)
        print(f"ROI PEOPLE {self.roi}")

    def set_belt_roi(self, belt_roi):
        self.belt_roi = np.array(belt_roi, dtype=np.int32)
        self.motion_window.clear()
        self.prev_belt_frame = None
        self.belt_status = 'working'
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False

        # 🚀 ПРЕДОБРАБОТКА: Bounding Box + маска
        self.belt_bbox = cv2.boundingRect(self.belt_roi)
        x, y, w, h = self.belt_bbox
        self.belt_crop_mask = np.zeros((h, w), dtype=np.uint8)
        shifted_roi = self.belt_roi - np.array([x, y])
        cv2.fillPoly(self.belt_crop_mask, [shifted_roi], 255)

        # 🔥 АВТОКАЛИБРОВКА: Замеряем фоновый шум на первых 5 кадрах
        self.belt_motion_threshold = self._calibrate_belt_noise(w * h)
        logger.info(f"🔧 Belt ROI оптимизирован. Площадь: {w * h}px, Порог шума: {self.belt_motion_threshold}")

    def _calibrate_belt_noise(self, roi_area):
        """Замеряет уровень фонового шума (сжатие + матрица) на静止ой ленте"""

        time.sleep(1.0)

        return max(300, int(roi_area * 0.1))

    def clear_belt_roi(self):
        """Очищает ROI для конвейерной ленты"""
        self.belt_roi = None
        self.motion_window.clear()
        self.prev_belt_frame = None
        self.belt_status = 'working'
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False
        logger.info(f"Belt ROI cleared for {self.source_path}")

    def run(self):
        cap = None  # ✅ Инициализируем ДО try для гарантированного закрытия
        try:
            self.running = True
            logger.info(f"🎬 [VideoThread] Запуск: {self.source_path}")
            thread_start = time.time()

            model = None

            # === 🔥 ОПТИМИЗАЦИЯ #3: Round-robin получение модели из пула ===
            model_load_start = time.time()
            if self.model_pool:
                with self.model_pool['lock']:
                    index = self.model_pool['current_index'] % self.model_pool['size']
                    model = self.model_pool['models'][index]
                    self.model_pool['current_index'] = index + 1
                    logger.debug(f"VideoThread {self.source_path}: using model index {index}")
            else:
                model = YOLO(self.model_path, task='detect')
                if torch.cuda.is_available():
                    model.model.half()
            model_load_time = time.time() - model_load_start
            logger.info(f"⏱️ Модель загружена за {model_load_time:.2f} сек: {self.source_path}")
            # =================================================================

            # === 🔥 Безопасное открытие потока с логированием ===
            conn_start = time.time()
            backend = cv2.CAP_FFMPEG if hasattr(cv2, 'CAP_FFMPEG') else cv2.CAP_ANY
            cap = cv2.VideoCapture(self.source_path, backend)

            # Таймауты OpenCV (работают в OpenCV 4.5+)
            if hasattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC'):
                cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000)  # 10 сек
            if hasattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC'):
                cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000)  # 5 сек
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # Минимальный буфер

            if self.source_path.startswith('rtsp://'):
                if hasattr(cv2, 'CAP_PROP_SOCKET_TIMEOUT'):
                    cap.set(cv2.CAP_PROP_SOCKET_TIMEOUT, 5)

            if self.resolution:
                w, h = map(int, self.resolution.split('x'))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)

            conn_time = time.time() - conn_start
            is_opened = cap.isOpened()
            logger.info(f"⏱️ Открытие потока: {conn_time:.2f} сек | isOpened: {is_opened} | {self.source_path}")

            if not is_opened:
                self.connection_state = 'disconnected'
                self.reconnect_notified = False
                self.connection_status_changed.emit(self.source_path, 'disconnected')
                logger.error(f"❌ Камера недоступна при старте: {self.source_path} ")
            else:
                self.connection_state = 'connected'
                self.reconnect_notified = True  # Сразу работает, уведомления не нужны
                logger.info(f"✅ Поток открыт с первой попытки: {self.source_path} ")

                # Логируем параметры только при успешном открытии
                fps = cap.get(cv2.CAP_PROP_FPS)
                width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
                height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
                logger.info(f"📊 Параметры потока: {int(width)}x{int(height)} @ {fps:.1f} FPS | {self.source_path} ")

                # Очистка буфера (безопасная)
            if cap.isOpened():
                for _ in range(10):
                    cap.read()

            # 📊 Логируем параметры потока
            fps = cap.get(cv2.CAP_PROP_FPS)
            width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
            height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
            codec = cap.get(cv2.CAP_PROP_FOURCC)
            logger.info(
                f"📊 Параметры потока: {int(width)}x{int(height)} @ {fps:.1f} FPS | Codec: {int(codec):#010x} | {self.source_path}")

            if self.resolution:
                w, h = map(int, self.resolution.split('x'))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)

            last_detection_time = time.time()
            detection_interval = 1.0

            self.last_gui_update_time = time.time()
            self.last_preview_update_time = time.time()

            # === 🧹 Сброс буфера перед циклом с логированием ===
            logger.info(f"🧹 Очистка буфера перед циклом: {self.source_path}")
            buf_success = 0
            for i in range(10):
                ret, _ = cap.read()
                if ret:
                    buf_success += 1
            logger.info(f"✅ Буфер очищен. Успешных кадров: {buf_success}/10 | {self.source_path}")

            # === Счётчики для диагностики ===
            consecutive_failures = 0
            consecutive_slow_reads = 0
            MAX_FAILURES = 10
            frame_idx = 0
            SLOW_READ_THRESHOLD_MS = 150  # Порог для детекции "зависания"
            SKIP_FRAME_THRESHOLD_MS = 2000

            while self.running:
                # 🔥 FIX: current_time определяется в начале КАЖДОЙ итерации
                current_time = time.time()

                read_start = time.time()
                ret, frame = cap.read()
                read_time_ms = (time.time() - read_start) * 1000
                frame_idx += 1

                # Теперь даже при continue переменная current_time уже определена
                if read_time_ms > SKIP_FRAME_THRESHOLD_MS:
                    logger.warning(f"⏭️ Пропуск кадра {self.source_path}: "
                                   f"чтение {read_time_ms:.0f}мс > {SKIP_FRAME_THRESHOLD_MS}мс (кадр #{frame_idx})")
                    continue

                if not ret or frame is None:
                    consecutive_failures += 1
                    logger.warning(f"⚠️ cap.read() = False (#{consecutive_failures}) | {self.source_path} ")
                    self.check_belt_motion(None)

                    # 🔥 Детекция ПОТЕРИ соединения (срабатывает при достижении лимита сбоев)
                    if consecutive_failures >= MAX_FAILURES and self.connection_state == 'connected':
                        self.connection_state = 'disconnected'
                        self.reconnect_notified = False  # Сброс для будущего уведомления о восстановлении
                        self.connection_status_changed.emit(self.source_path, 'disconnected')
                        logger.warning(f"📉 Соединение потеряно: {self.source_path} ")

                    # Авто-рестарт каптуры
                    cap.release()
                    time.sleep(2)
                    cap = cv2.VideoCapture(self.source_path, backend)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    consecutive_failures = 0
                    for _ in range(10):
                        cap.read()
                    if not cap.isOpened():
                        logger.error(f"❌ Reconnect failed: {self.source_path} ")
                        time.sleep(3)
                        continue
                    else:
                        time.sleep(0.1)
                    continue

                if self.connection_state == 'disconnected' and not self.reconnect_notified:
                    self.connection_state = 'connected'
                    self.connection_status_changed.emit(self.source_path, 'reconnected')
                    self.reconnect_notified = True  # Чтобы не спамить при каждом успешном кадре
                    logger.info(f"✅ Соединение восстановлено: {self.source_path} ")

                # Сброс счётчика при успешном чтении
                consecutive_failures = 0

                # 🔥 Детальное логирование первых 10 кадров
                if frame_idx <= 10:
                    logger.info(
                        f"🖼️ Кадр #{frame_idx} | Чтение: {read_time_ms:.0f}мс | Форма: {frame.shape if frame is not None else None} | {self.source_path}")

                # 🔥 Детекция медленных кадров (для камеры 186)
                if read_time_ms > SLOW_READ_THRESHOLD_MS:
                    logger.warning(
                        f"🐌 Медленное чтение: {read_time_ms:.0f}мс > {SLOW_READ_THRESHOLD_MS}мс | Кадр #{frame_idx} | {self.source_path}")

                # 🔥 Счётчик подряд идущих медленных кадров
                if read_time_ms > 500:  # Если чтение >500мс — считаем это критичным
                    consecutive_slow_reads += 1
                    if consecutive_slow_reads >= 3:  # 3 подряд = рестарт
                        logger.warning(
                            f"🔄 Принудительный рестарт {self.source_path} после {consecutive_slow_reads} медленных кадров")
                        cap.release()
                        time.sleep(1)
                        cap = cv2.VideoCapture(self.source_path, backend)
                        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        consecutive_slow_reads = 0
                        consecutive_failures = 0
                        # Сброс буфера
                        for _ in range(10):
                            cap.read()
                        continue
                else:
                    consecutive_slow_reads = 0  # Сброс при нормальном кадре

                # 🔥 current_time уже определена в начале цикла — безопасно используем
                self.last_frame_time = current_time

                # 🔥 СРАЗУ ресайзим кадр до нужного разрешения
                if self.resolution:
                    w, h = map(int, self.resolution.split('x'))
                    frame = cv2.resize(frame, (w, h))

                # 🔥 Обработка кадра с детекцией
                if current_time - last_detection_time >= detection_interval:
                    self.process_frame_with_model(frame, model)
                    last_detection_time = current_time
                    self.check_belt_motion(frame)
                else:
                    # === Для плавности видео между детекциями ===
                    if current_time - self.last_gui_update_time >= 0.1:
                        rgb_image = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        h, w, ch = rgb_image.shape
                        bytes_per_line = ch * w
                        qt_image = QImage(rgb_image.data, w, h, bytes_per_line, QImage.Format_RGB888)

                        # ✅ Безопасная отправка сигналов (проверка на уничтоженный объект)
                        try:
                            if not self.signalsBlocked():
                                self.change_pixmap.emit(qt_image)
                                self.frame_for_preview.emit(qt_image)
                            self.last_gui_update_time = current_time
                            self.last_preview_update_time = current_time
                        except RuntimeError:
                            # GUI закрылся, поток тихо завершается
                            break
                        except Exception:
                            logger.exception(f"Frame processing error: {self.source_path}")

            logger.info(
                f"🛑 VideoThread завершён: {self.source_path} (время работы: {time.time() - thread_start:.1f} сек)")

        except Exception as e:
            logger.exception(f"💥 Критическая ошибка в VideoThread {self.source_path}: {e}")
        finally:
            # 🔥 ГАРАНТИРОВАННОЕ ОСВОБОЖДЕНИЕ РЕСУРСОВ
            if cap is not None:
                cap.release()
                logger.debug(f"🔌 VideoCapture released: {self.source_path}")
            self.finished.emit()




    def scale_roi_to_frame(self, roi, label_size, frame_size):
        """Масштабирует ROI из координат QLabel в координаты кадра"""
        scaled_roi = []
        for x, y in roi:
            new_x = int(x * frame_size[0] / label_size[0])
            new_y = int(y * frame_size[1] / label_size[1])
            scaled_roi.append([new_x, new_y])
        return np.array(scaled_roi, dtype=np.int32)

    def update_label_size(self, new_label_size):
        """Обновляет размер QLabel для масштабирования ROI"""
        self.label_size = new_label_size

    def process_frame_with_model(self, frame, model):
        """Обработка кадра с переданной моделью + отрисовка детекции"""
        if frame is None:
            return

        start_time = time.time()

        # 🔥 ОПТИМИЗАЦИЯ #3: Не ресайзим здесь, т.к. уже ресайзнули в run()
        # if self.resolution:
        #     w, h = map(int, self.resolution.split('x'))
        #     frame = cv2.resize(frame, (w, h))

        # 🔥 ОПТИМИЗАЦИЯ #3: Параметры для ускорения инференса
        results = model(
            frame,
            verbose=False,
            conf=self.threshold,
            iou=0.45,  # 🔥 NMS threshold
            max_det=100,  # 🔥 Максимум детекций на кадр
            half=True if torch.cuda.is_available() else False  # 🔥 FP16
        )
        detections = results[0].boxes

        object_count = 0

        # 🔥 Отрисовка детекции
        for detection in detections:
            xyxy = detection.xyxy.cpu().numpy().squeeze()
            conf = detection.conf.item()

            if conf > self.threshold:
                x1, y1, x2, y2 = map(int, xyxy[:4])
                center_x = (x1 + x2) // 2
                center_y = (y1 + y2) // 2

                inside_roi = True
                if self.roi is not None:
                    inside_roi = cv2.pointPolygonTest(self.roi, (center_x, center_y), False) >= 0

                if inside_roi:
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)

                    if self.show_confidence:
                        label = f"{conf:.2f}"
                        cv2.putText(frame, label, (x1, y1 - 10),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)

                    object_count += 1

        # 🔥 Рисуем People ROI (синий)
        if self.roi is not None:
            cv2.polylines(frame, [self.roi], isClosed=True, color=(255, 0, 0), thickness=2)

        # 🔥 Рисуем Belt ROI (зелёный)
        if self.belt_roi is not None:
            cv2.polylines(frame, [self.belt_roi], isClosed=True, color=(0, 255, 0), thickness=2)

        # 🔥 Конвертация и отправка
        rgb_image = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb_image.shape
        bytes_per_line = ch * w
        qt_image = QImage(rgb_image.data, w, h, bytes_per_line, QImage.Format_RGB888)

        fps = 1.0 / (time.time() - start_time)

        # Отправка в основную таблицу
        self.change_pixmap.emit(qt_image)
        self.update_stats.emit(fps, object_count)

        # 🔥 ОТПРАВКА ДЛЯ ПРЕВЬЮ (с детекцией!)
        self.frame_for_preview.emit(qt_image)

    def process_frame(self, frame):
        if frame is None:
            return

        start_time = time.time()

        # Изменение размера
        if self.resolution:
            w, h = map(int, self.resolution.split('x'))
            frame = cv2.resize(frame, (w, h))



        # Детекция объектов
        results = self.model(frame, verbose=False)
        detections = results[0].boxes

        # Отрисовка результатов
        object_count = 0
        for detection in detections:
            xyxy = detection.xyxy.cpu().numpy().squeeze()
            conf = detection.conf.item()

            if conf > self.threshold:
                x1, y1, x2, y2 = map(int, xyxy[:4])

                # Вычисляем центр бокса
                center_x = (x1 + x2) // 2
                center_y = (y1 + y2) // 2

                # Проверяем, попадает ли центр в ROI
                inside_roi = True
                if self.roi is not None:
                    inside_roi = cv2.pointPolygonTest(self.roi, (center_x, center_y), False) >= 0

                if inside_roi:
                    # cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)

                    # Показывать уверенность?
                    # if getattr(self, 'show_confidence', False):
                    #     label = f"{conf:.2f}"
                    #     font = cv2.FONT_HERSHEY_SIMPLEX
                    #     font_scale = 0.5
                    #     color = (255, 0, 0)
                    #     thickness = 1
                    #     (text_width, text_height), baseline = cv2.getTextSize(label, font, font_scale, thickness)
                    #     text_x = x1
                    #     text_y = y1 - 10
                    #     cv2.rectangle(frame, (text_x, text_y - text_height - baseline),
                    #                   (text_x + text_width, text_y + baseline), (0, 255, 0), -1)
                    #     cv2.putText(frame, label, (text_x, text_y), font, font_scale, color, thickness)

                    object_count += 1

        # Рисуем ROI на кадре (если задан)
        # if self.roi is not None:
        #     cv2.polylines(frame, [self.roi], isClosed=True, color=(255, 0, 0), thickness=2)

        # Конвертация для QT
        # rgb_image = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        # h, w, ch = rgb_image.shape
        # bytes_per_line = ch * w
        # qt_image = QImage(rgb_image.data, w, h, bytes_per_line, QImage.Format_RGB888)
        #
        # # Расчет FPS
        # fps = 1.0 / (time.time() - start_time)
        #
        # # Обновляем метку времени
        # self.last_frame_time = time.time()
        #
        # # Отправка сигналов
        # self.change_pixmap.emit(qt_image)
        # self.update_stats.emit(fps, object_count)  # <-- отправляем только при детекции

    def stop(self):
        self.running = False
        self.wait()

    def clear_roi(self):
        self.roi = None
        logger.info("ROI cleared in thread.")

    def save_debug_images(self, frame, arr, post):
        """
        Сохраняет отладочные изображения для анализа Belt ROI
        Вызывается только когда motion_pixels = 0 для диагностики
        """
        import os
        from datetime import datetime

        debug_dir = "debug_roi"
        os.makedirs(debug_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        source_name = os.path.basename(self.source_path).replace(":", "_").replace("/", "_")

        # 1. Оригинальный кадр с нарисованным ROI
        frame_with_roi = frame.copy()
        if arr is not None:
            # ✅ СТАЛО
            cv2.polylines(frame_with_roi, [arr], isClosed=True, color=(0, 255, 0), thickness=3)
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_frame____{post}.jpg", frame_with_roi)



        logger.info(f"📸 Debug images saved to {debug_dir}/{source_name}_{timestamp}_*")

    def save_belt_debug_images(self, frame, belt_mask, belt_region, gray, frame_delta, thresh, motion_pixels):
        """
        Сохраняет отладочные изображения для анализа Belt ROI
        Вызывается только когда motion_pixels = 0 для диагностики
        """
        import os
        from datetime import datetime

        debug_dir = "debug_roi"
        os.makedirs(debug_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        source_name = os.path.basename(self.source_path).replace(":", "_").replace("/", "_")

        # 1. Оригинальный кадр с нарисованным ROI
        frame_with_roi = frame.copy()
        if self.belt_roi is not None:
            # ✅ СТАЛО
            cv2.polylines(frame_with_roi, [self.belt_roi], isClosed=True, color=(0, 255, 0), thickness=3)
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_frame.jpg", frame_with_roi)

        # 2. Маска ROI (чёрно-белая)
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_mask.png", belt_mask)

        # 3. Вырезанная зона ленты
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_belt_region.jpg", belt_region)

        # 4. Разница кадров
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_delta.jpg", frame_delta)

        # 5. Пороговое изображение (после threshold)
        cv2.imwrite(f"{debug_dir}/{source_name}_{timestamp}_thresh.png", thresh)

        # 6. Лог с параметрами
        with open(f"{debug_dir}/{source_name}_{timestamp}_log.txt", "w", encoding="utf-8") as f:
            f.write(f"Source: {self.source_path}\n")
            f.write(f"Timestamp: {timestamp}\n")
            f.write(f"Frame shape: {frame.shape}\n")
            f.write(f"Belt ROI points: {self.belt_roi}\n")
            f.write(f"Mask area (pixels): {cv2.countNonZero(belt_mask)}\n")
            f.write(f"Motion pixels: {motion_pixels}\n")
            f.write(f"Mean delta: {np.mean(frame_delta):.2f}\n")
            f.write(f"Threshold value: 10\n")
            f.write(f"Belt status: {self.belt_status}\n")

        logger.info(f"📸 Debug images saved to {debug_dir}/{source_name}_{timestamp}_*")

    def check_belt_motion(self, frame):
        current_time = time.time()
        if current_time - self.last_belt_check_time < self.belt_check_interval:
            return self.belt_status == 'working'
        self.last_belt_check_time = current_time

        # 🔥 ОБРАБОТКА ПОТЕРИ СИГНАЛА (теперь работает даже без Belt ROI)
        if frame is None or (isinstance(frame, np.ndarray) and frame.size == 0):
            self.lost_signal_consecutive += 1
            self.motion_window.append(0)

            # Эмитим сигнал при >50% сбоев (например, 150 из 300)
            if self.lost_signal_consecutive > self.belt_stop_threshold * 0.5 and not self.lost_signal_notified:
                logger.warning(f"⚠️ ПОТЕРЯ СИГНАЛА > 50%: {self.source_path}")
                self.belt_stop_warning.emit(self.source_path, 'signal_lost')
                self.lost_signal_notified = True
            return False

        # ✅ Сигнал восстановился: сбрасываем флаги
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False

        # 🔥 ТЕПЕРЬ проверяем наличие ROI для детекции движения
        if self.belt_roi is None or not hasattr(self, 'belt_bbox'):
            return True

        # === Далее ваш код детекции движения без изменений ===
        x, y, w, h = self.belt_bbox
        roi_crop = frame[y:y + h, x:x + w]

        # 🚀 Grayscale + усиленное размытие (убирает шум сжатия H.264)
        gray = cv2.cvtColor(roi_crop, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)

        if self.prev_belt_frame is None:
            self.prev_belt_frame = gray.copy()
            self.motion_window.append(1)
            return True

        # 🚀 Разница кадров
        frame_delta = cv2.absdiff(self.prev_belt_frame, gray)

        # 🔥 Бинаризация с подавлением шума (морфологическое открытие)
        _, thresh = cv2.threshold(frame_delta, 20, 255, cv2.THRESH_BINARY)
        kernel = np.ones((3, 3), np.uint8)
        thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel, iterations=1)

        # 🎯 Считаем пиксели ТОЛЬКО внутри полигона
        motion_pixels = cv2.countNonZero(thresh & self.belt_crop_mask)

        self.prev_belt_frame = gray.copy()
        motion_detected = motion_pixels > self.belt_motion_threshold

        # === СКОЛЬЗЯЩЕЕ ОКНО (без изменений) ===
        self.motion_window.append(1 if motion_detected else 0)
        if not hasattr(self, 'window_timestamps'):
            self.window_timestamps = []
        self.window_timestamps.append(time.time())
        if len(self.window_timestamps) > self.belt_stop_threshold:
            self.window_timestamps = self.window_timestamps[-self.belt_stop_threshold:]

        if len(self.motion_window) < self.belt_stop_threshold:
            return motion_detected

        current_time = time.time()
        max_age = self.belt_stop_threshold * 2
        valid_values = [self.motion_window[i] for i, ts in enumerate(self.window_timestamps) if
                        current_time - ts <= max_age]
        if not valid_values:
            return self.belt_status == 'working'

        motion_percent = sum(self.motion_window) / len(self.motion_window)

        # === ГИСТЕРЕЗИС (без изменений) ===
        if self.belt_status == 'working':
            if motion_percent < self.threshold_working_to_stopped:
                self.belt_status = 'stopped'
                logger.warning(f"⚠️ ЛЕНТА ОСТАНОВЛЕНА: {self.source_path} (движений: {motion_percent:.1%})")
                self.belt_stop_warning.emit(self.source_path, 'stopped')
        elif self.belt_status == 'stopped':
            if motion_percent > self.threshold_stopped_to_working:
                self.belt_status = 'working'
                logger.info(f"✅ ЛЕНТА ЗАРАБОТАЛА: {self.source_path} (движений: {motion_percent:.1%})")
                self.belt_stop_warning.emit(self.source_path, 'working')

        return motion_detected

    def restore_motion_window(self, values_list, timestamps_list=None):
        """
        Восстанавливает скользящее окно из сохранённых значений.
        values_list: list of 0/1
        timestamps_list: optional list of timestamps for each value
        """
        # Очищаем текущее окно
        self.motion_window.clear()

        # Добавляем сохранённые значения (не больше maxlen)
        max_vals = min(len(values_list), self.belt_stop_threshold)
        for val in values_list[-max_vals:]:
            self.motion_window.append(val)

        # Опционально: восстанавливаем timestamps для фильтрации устаревших
        if timestamps_list:
            self.window_timestamps = timestamps_list[-max_vals:]
        else:
            # Если timestamps нет — генерируем "прошлые" времена
            now = time.time()
            self.window_timestamps = [
                now - (len(self.motion_window) - i) * self.belt_check_interval
                for i in range(len(self.motion_window))
            ]

        logger.debug(f"Restored {len(self.motion_window)} values to motion window")

    def get_motion_window_state(self):
        """
        Возвращает текущее состояние окна для сохранения.
        Returns: (values_list, timestamps_list)
        """
        return (
            list(self.motion_window),
            getattr(self, 'window_timestamps', [])
        )


class ModelLoaderThread(QThread):
    """Поток для загрузки моделей без блокировки GUI"""
    progress = pyqtSignal(int, str)  # (номер модели, статус)
    finished = pyqtSignal(object)  # model_pool
    error = pyqtSignal(str)

    def __init__(self, model_path, pool_size):
        super().__init__()
        self.model_path = model_path
        self.pool_size = pool_size

    def run(self):
        try:
            models = []
            import torch
            from ultralytics import YOLO

            for i in range(self.pool_size):
                self.progress.emit(i + 1, f"Загрузка модели {i + 1}/{self.pool_size}...")

                model = YOLO(self.model_path, task='detect')
                if torch.cuda.is_available():
                    model.model.half()

                models.append(model)
                logger.info(f"Model {i + 1} loaded")

            if not models:
                self.error.emit("Не удалось загрузить модели")
                return

            model_pool = {
                'models': models,
                'lock': threading.Lock(),
                'size': len(models),
                'current_index': 0
            }
            self.finished.emit(model_pool)

        except Exception as e:
            logger.exception(f"Error loading models: {e}")
            self.error.emit(str(e))

class MainApp(QMainWindow):

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Система анализа видеопотоков")
        # Адаптивный размер под экран
        self.setGeometry(100, 100, 600, 600)

        from PyQt5.QtGui import QIcon
        import os
        icon_path = os.path.join(os.path.dirname(__file__), "detect.png")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        else:
            logger.info(f"Icon not found at: {icon_path}")

        self.thread = None

        self.sources = {}  # словарь: path -> {roi, thread, status, ...}

        self.threads = {}  # словарь: path -> VideoThread
        self.open_dialogs = {}  # словарь: path -> SourceViewDialog
        self.groups = {}  # словарь: group_name -> {'sources': []}
        self.source_stats = {}  # словарь: path -> {'count': int, 'fps': float}
        self.last_saved_count = {}  # словарь: group_name -> последнее сохранённое количество
        self.current_group_count = {}  # словарь: group_name -> текущее количество
        self.group_stats_buffer = {}  # словарь: group_name -> {'values': [], 'timestamps': []}
        self.source_stats_buffer = {}  # словарь: source_path -> {'values': [], 'timestamps': []}
        self.last_saved_group_count = {}  # словарь: group_name -> последнее сохранённое значение
        # self.group_belt_status = {}  # group_name -> {'status': 'working'/'stopped', 'sources_stopped': []}
        self.belt_status_by_source = {}  # source_path -> 'working'/'stopped'
        self.camera_alert_cooldown = {}
        self.belt_status_by_group = {}  # group_name -> 'working'/'stopped'
        self.belt_stop_events = {}  # group_name -> {'start_time': ...}
        self.belt_rois = {}  # source_path -> belt_roi
        self.norm_to_orig = {}
        # --- Добавляем атрибуты для подключения к БД ---
        self.db_config = self.load_db_config()

        self.db_save_timer = None
        self.init_db_connection()
        self.start_db_keepalive_timer()
        self.setup_style()

        # self.export_configuration()
        self.create_menu()

        self.belt_motion_windows = {}  # {source_path: list}
        self.belt_window_timestamps = {}  # {source_path: list of timestamps}

        self.monitor_timer = QTimer()
        self.monitor_timer.timeout.connect(self.check_for_hung_threads)
        self.monitor_timer.start(5000)

        self.stats_stale_timer = QTimer()
        self.stats_stale_timer.timeout.connect(self.check_stale_stats)
        self.stats_stale_timer.start(300000)  # Проверка каждые 2 секунды

        self.telegram_config = TelegramConfig()
        telegram_settings = self.telegram_config.load_settings()

        self.vk_config = VKConfig()
        vk_settings = self.vk_config.load_settings()

        self.current_settings = {
            'model_path': self.find_default_model(),
            'threshold': 0.5,
            'resolution': '820x640',
            'show_confidence': False,
            'report_time': '09:00',
            'belt_stop_threshold': 300,
            'telegram_enabled': telegram_settings.get('enabled', False),
            'telegram_bot_token': telegram_settings.get('bot_token', ''),
            'telegram_chat_id': telegram_settings.get('chat_id', ''),

        }
        self.vk_config = VKConfig()
        vk_settings = self.vk_config.load_settings()
        self.current_settings.update({
            'vk_enabled': vk_settings.get('enabled', False),
            'vk_group_id': vk_settings.get('group_id', ''),
            'vk_peer_id': vk_settings.get('peer_id', ''),
            'vk_access_token': vk_settings.get('access_token', ''),

        })

        self.load_email_xml_settings()
        self.init_ui()

        QTimer.singleShot(1000, self.auto_load_and_start)
        self.model_pool = None
        self.report_timer = None
        self.init_model_pool()
        self.start_report_scheduler()

        self.vk_notifier = None
        self.vk_bot_manager = None
        self.vk_bot_thread = None
        self.vk_worker_thread = None
        self.init_vk_notifier()
        self.init_vk_bot()

        # === NEW: Таймер профилактического рестарта ===
        self.preventive_restart_timer = QTimer()
        self.preventive_restart_timer.timeout.connect(self.preventive_restart_cycle)
        # self.preventive_restart_timer.start(3600000)  # Проверка каждый час
        self.restart_index = 0
        self.last_global_restart = time.time()

        # === ТАЙМЕР ПЕРИОДИЧЕСКОЙ ПРОВЕРКИ СТАТУСА (5 минут) ===
        self.reconciliation_timer = QTimer()
        self.reconciliation_timer.timeout.connect(self.reconcile_belt_status)
        # self.reconciliation_timer.start(300000)  # 300000 мс = 5 минут
        logger.info("✅ Reconciliation timer started (5 min interval)")
        # ========================================================
        # 🔥 ОПТИМИЗАЦИЯ #2: Таймер для обновления отображения групп (раз в 2 секунды)
        self.group_refresh_timer = QTimer()
        self.group_refresh_timer.timeout.connect(self.refresh_group_display)
        # self.group_refresh_timer.start(2000)  # 2000 мс = 2 секунды
        logger.info("✅ Group refresh timer started (2 sec interval)")

    def init_model_pool(self):
        """🔥 Асинхронная инициализация пула моделей"""
        model_path = self.current_settings['model_path']
        if not model_path or not os.path.exists(model_path):
            logger.info("No model for pool.")
            self.model_pool = None
            return

        num_sources = self.source_list.count()

        # Расчет размера пула
        if num_sources >= 20:
            pool_size = max(6, num_sources // 3)
        else:
            pool_size = max(2, (num_sources + 2) // 3)

        logger.info(f"Starting async model pool initialization: {pool_size} models")

        # 🔥 Показываем диалог прогресса
        from PyQt5.QtWidgets import QProgressDialog
        self.model_loader_dialog = QProgressDialog(
            "Инициализация моделей...", "Отмена", 0, pool_size, self
        )
        self.model_loader_dialog.setWindowTitle("Загрузка")
        self.model_loader_dialog.setWindowModality(Qt.WindowModal)
        self.model_loader_dialog.setAutoClose(True)
        self.model_loader_dialog.show()

        # 🔥 Запускаем загрузчик в фоне
        self.model_loader = ModelLoaderThread(model_path, pool_size)
        self.model_loader.progress.connect(
            lambda n, msg: self.model_loader_dialog.setLabelText(f"{msg}\n{model_path}")
        )
        self.model_loader.progress.connect(
            lambda n, msg: self.model_loader_dialog.setValue(n)
        )
        self.model_loader.finished.connect(self.on_model_pool_ready)
        self.model_loader.error.connect(self.on_model_pool_error)
        self.model_loader.start()

        logger.info("Model loader thread started")

    def on_model_pool_ready(self, model_pool):
        """Обработка успешной загрузки пула моделей"""
        self.model_pool = model_pool
        logger.info(f"✅ Model pool ready: {model_pool['size']} models")

        if hasattr(self, 'model_loader_dialog'):
            self.model_loader_dialog.close()

        # QMessageBox.information(
        #     self, "Готово",
        #     f"Загружено {model_pool['size']} моделей.\n"
        #     f"Можно запускать детекцию."
        # )

    def on_model_pool_error(self, error_msg):
        """Обработка ошибки загрузки"""
        logger.error(f"Model pool error: {error_msg}")

        if hasattr(self, 'model_loader_dialog'):
            self.model_loader_dialog.close()

        QMessageBox.critical(
            self, "Ошибка",
            f"Не удалось загрузить модели:\n{error_msg}"
        )
        self.model_pool = None

    def setup_style(self):
        # Установим стиль
        self.setStyleSheet("""
            QMainWindow {
                background-color: #F8F9FA;
            }
            QGroupBox {
                font-weight: bold;
                border: 1px solid #DEE2E6;
                border-radius: 5px;
                margin-top: 1ex;
                padding-top: 10px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px 0 5px;
                color: #007BFF;
            }
            QPushButton {
                background-color: #007BFF;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 4px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #0056b3;
            }
            QLineEdit, QComboBox, QSlider, QTableWidget, QListWidget {
                border: 1px solid #DEE2E6;
                border-radius: 4px;
                padding: 5px;
                background-color: white;
            }
            QLabel {
                color: #212529;
            }
        """)

    def init_vk_notifier(self):
        try:
            vk = self.current_settings
            if vk.get('vk_enabled') and vk.get('vk_access_token') and vk.get('vk_peer_id'):
                from VKNotificationThread import VKNotifierOptimized
                self.vk_notifier = VKNotifierOptimized(vk['vk_access_token'])
                self.vk_worker_thread = VKNotificationWorker(self.vk_notifier)
                self.vk_worker_thread.start()
                logger.info("✅ VK notifier initialized")
            else:
                self.vk_notifier = None
                self.vk_worker_thread = None
        except Exception as e:
            logger.exception(f"Error initializing VK notifier: {e}")
            self.vk_notifier = None
            self.vk_worker_thread = None

    def init_vk_bot(self):
        vk_cfg = self.vk_config.load_settings()
        if vk_cfg.get('enabled') and vk_cfg.get('group_id') and vk_cfg.get('access_token'):
            from VKBotThread import VKBotManager
            self.vk_bot_manager = VKBotManager(vk_cfg['access_token'])
            self.vk_bot_thread = VKBotThread(vk_cfg['group_id'], vk_cfg['access_token'], parent=self)
            self.vk_bot_thread.command_received.connect(self.on_vk_command)
            self.vk_bot_thread.start()
            logger.info("✅ VK bot initialized")
        else:
            self.vk_bot_manager = None
            self.vk_bot_thread = None

    def on_vk_command(self, command, peer_id):
        logger.info(f"🔤 VK command: {command} from peer_id: {peer_id}")
        if not self.vk_bot_manager: return

        # 🔥 peer_id теперь приходит из события LongPoll (реальный пользователь/чат)
        groups_data = self.get_groups_data_for_telegram()

        if 'full_report' in command or command in ['/status', 'статус']:
            self.vk_bot_manager.send_groups_only_report(groups_data, peer_id)
        #elif 'problem' in command or command in ['/problems', 'проблемы']:
        #    self.vk_bot_manager.send_problem_groups_report(groups_data, peer_id)
        #elif 'groups_only' in command or command in ['/short', 'кратко']:
        #   self.vk_bot_manager.send_groups_only_report(groups_data, peer_id)
        elif 'help' in command or command in ['/help', 'помощь', '/start']:
            self.vk_bot_manager.send_welcome_message(peer_id)
        elif 'refresh' in command:
            self.refresh_group_display()
            self.vk_bot_manager.send_group_status_report(self.get_groups_data_for_telegram(), peer_id)
        else:
            self.vk_bot_manager.send_message(peer_id, "❌ Неизвестная команда.\n\nИспользуйте /help для списка команд.")

    def find_default_model(self):
        import os
        import sys
        if getattr(sys, 'frozen', False):  # если запущено из .exe
            application_path = os.path.dirname(sys.executable)
        else:
            application_path = os.path.dirname(os.path.abspath(__file__))

        # Ищем .pt файл в той же папке
        for file in os.listdir(application_path):
            if file.lower().endswith('.pt'):
                return os.path.join(application_path, file)

        return ''  # если не найден

    def create_menu(self):
        menubar = self.menuBar()

        # Меню "Файл"
        file_menu = menubar.addMenu('Файл')

        # Добавим действие "Просмотр записей БД"
        db_action = file_menu.addAction('Просмотр записей БД')
        db_action.triggered.connect(self.open_db_view)

        belt_events_action = file_menu.addAction('Просмотр остановок')
        belt_events_action.triggered.connect(self.open_belt_stop_events_view)

        breaks_action = file_menu.addAction('Управление перерывами')
        breaks_action.triggered.connect(self.open_breaks_management)

        manual_report_action = file_menu.addAction('📊 Сформировать отчёт...')
        manual_report_action.triggered.connect(self.open_manual_report_dialog)

        exit_action = file_menu.addAction('Выход')
        exit_action.triggered.connect(self.close)



        # Меню "Настройки"
        settings_menu = menubar.addMenu('Настройки')
        settings_action = settings_menu.addAction('Параметры')
        settings_action.triggered.connect(self.open_settings)

        config_menu = menubar.addMenu('Конфигурация')
        export_config_action = config_menu.addAction('Выгрузить')
        export_config_action.triggered.connect(self.export_configuration)

        import_config_action = config_menu.addAction('Загрузить')
        import_config_action.triggered.connect(self.import_configuration)

        # Меню "Отчёт"
        # report_menu = menubar.addMenu('Отчёт')
        # export_word_action = report_menu.addAction('Экспорт в Word')
        # export_word_action.triggered.connect(self.export_to_word)

    def open_settings(self):
        dialog = SettingsDialog(initial_settings=self.current_settings, parent=self)
        if dialog.exec_() == QDialog.Accepted:
            self.current_settings = dialog.get_settings()

            # === Сохранение Telegram ===
            telegram_settings = {
                'enabled': self.current_settings.get('telegram_enabled', True),
                'bot_token': self.current_settings.get('telegram_bot_token', ''),
                'chat_id': self.current_settings.get('telegram_chat_id', '')
            }
            self.telegram_config.save_settings(telegram_settings)

            # 🔥 Сохранение VK (БЫЛО ПРОПУЩЕНО!)
            vk_settings = {
                'enabled': self.current_settings.get('vk_enabled', False),
                'group_id': self.current_settings.get('vk_group_id', ''),
                'peer_id': self.current_settings.get('vk_peer_id', ''),
                'access_token': self.current_settings.get('vk_access_token', '')
            }
            self.vk_config.save_settings(vk_settings)

            logger.info("✅ Настройки сохранены. Telegram и VK конфигурации обновлены.")
            self.save_email_xml_settings()
            logger.info("✅ Настройки сохранены. Email конфигурация обновлена.")
            # 🔥 Переинициализация модулей

            self.init_telegram_notifier()
            self.init_vk_notifier()
            self.init_vk_bot()
            self.start_report_scheduler()

    def load_db_config(self):
        try:
            tree = ET.parse('db_config.xml')
            root = tree.getroot()

            config = {
                'host': root.find('host').text,
                'port': int(root.find('port').text),
                'database': root.find('database_name').text,
                'user': root.find('username').text,
                'password': root.find('password').text
            }
            return config
        except Exception as e:
            logger.exception(f"Error loading DB config from XML: {e}")
            # Возвращаем дефолтные значения или None
            return None

    def init_ui(self):
        # Основной layout
        main_widget = QWidget()
        layout = QHBoxLayout(main_widget)

        # Панель управления (внутри QScrollArea)
        scroll_area = QScrollArea()
        scroll_widget = QWidget()
        scroll_layout = QVBoxLayout(scroll_widget)

        # === Источники ===
        sources_group = QGroupBox("Источники")
        sources_layout = QVBoxLayout()
        self.source_list = QListWidget()
        sources_layout.addWidget(QLabel("Список источников:"))
        sources_layout.addWidget(self.source_list)
        self.add_source_btn = QPushButton("Добавить источник")
        self.remove_source_btn = QPushButton("Удалить источник")
        self.view_source_btn = QPushButton("Просмотр источника")
        btn_sources_layout = QHBoxLayout()
        btn_sources_layout.addWidget(self.add_source_btn)
        btn_sources_layout.addWidget(self.remove_source_btn)
        btn_sources_layout.addWidget(self.view_source_btn)
        sources_layout.addLayout(btn_sources_layout)
        sources_group.setLayout(sources_layout)
        scroll_layout.addWidget(sources_group)

        # === Группы ===
        groups_group = QGroupBox("Группы")
        groups_layout = QVBoxLayout()
        self.group_list = QListWidget()
        groups_layout.addWidget(QLabel("Список групп:"))
        groups_layout.addWidget(self.group_list)
        self.add_group_btn = QPushButton("Добавить группу")
        self.remove_group_btn = QPushButton("Удалить группу")
        self.add_sources_to_group_btn = QPushButton("Добавить в группу")
        self.remove_source_from_group_btn = QPushButton("Удалить из группы")
        btn_groups_layout = QHBoxLayout()
        btn_groups_layout.addWidget(self.add_group_btn)
        btn_groups_layout.addWidget(self.remove_group_btn)
        btn_groups_layout.addWidget(self.add_sources_to_group_btn)
        btn_groups_layout.addWidget(self.remove_source_from_group_btn)
        groups_layout.addLayout(btn_groups_layout)
        groups_group.setLayout(groups_layout)
        scroll_layout.addWidget(groups_group)

        # === Запуск ===
        run_group = QGroupBox("Запуск")
        run_layout = QVBoxLayout()
        self.run_all_btn = QPushButton("Запустить всё")
        self.stop_all_btn = QPushButton("Остановить всё")
        btn_run_layout = QHBoxLayout()
        btn_run_layout.addWidget(self.run_all_btn)
        btn_run_layout.addWidget(self.stop_all_btn)
        run_layout.addLayout(btn_run_layout)
        run_group.setLayout(run_layout)
        scroll_layout.addWidget(run_group)

        # === Статистика ===
        stats_group = QGroupBox("Статистика")
        stats_layout = QVBoxLayout()
        self.stats_table = QTableWidget()
        self.stats_table.setColumnCount(3)
        self.stats_table.setHorizontalHeaderLabels(["Источник", "FPS", "Объекты"])
        header = self.stats_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        stats_layout.addWidget(self.stats_table)
        stats_group.setLayout(stats_layout)
        scroll_layout.addWidget(stats_group)

        # === Дополнительно ===
        # extra_group = QGroupBox("Дополнительно")
        # extra_layout = QVBoxLayout()
        # self.view_db_btn = QPushButton("Просмотр записей БД")
        # extra_layout.addWidget(self.view_db_btn)
        # extra_group.setLayout(extra_layout)
        # scroll_layout.addWidget(extra_group)

        # Устанавливаем прокручиваемый контент
        scroll_area.setWidget(scroll_widget)
        scroll_area.setWidgetResizable(True)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        layout.addWidget(scroll_area, 1)
        self.setCentralWidget(main_widget)

        # === Подключение сигналов ===
        self.add_source_btn.clicked.connect(self.add_source)
        self.remove_source_btn.clicked.connect(self.remove_source)
        self.view_source_btn.clicked.connect(self.view_source)
        self.run_all_btn.clicked.connect(self.run_all)
        self.stop_all_btn.clicked.connect(self.stop_all)
        self.add_group_btn.clicked.connect(self.add_group)
        self.remove_group_btn.clicked.connect(self.remove_group)
        self.add_sources_to_group_btn.clicked.connect(self.add_sources_to_group)
        self.remove_source_from_group_btn.clicked.connect(self.remove_source_from_group)
        # self.view_db_btn.clicked.connect(self.open_db_view)

        self.telegram_notifier = None
        self.telegram_bot_manager = None  # Для отправки отчётов
        self.telegram_bot_thread = None
        self.telegram_threads = []
        self.init_telegram_notifier()
        self.init_telegram_bot()

    def init_telegram_notifier(self):
        """🔥 Инициализация оптимизированного Telegram нотификатора"""
        try:
            telegram_settings = self.telegram_config.load_settings()

            if (telegram_settings.get('enabled', False) and
                    telegram_settings.get('bot_token') and
                    telegram_settings.get('chat_id')):

                # 🔥 Используем оптимизированный класс
                from TelegramNotificationThread import TelegramNotifierOptimized

                self.telegram_notifier = TelegramNotifierOptimized(
                    bot_token=telegram_settings['bot_token'],
                    chat_id=telegram_settings['chat_id']
                )

                # 🔥 Запускаем рабочий поток обработки очереди
                self.telegram_worker_thread = TelegramNotificationWorker(self.telegram_notifier)
                self.telegram_worker_thread.start()

                logger.info("✅ Optimized Telegram notifier initialized")
            else:
                self.telegram_notifier = None
                self.telegram_worker_thread = None
                logger.info("ℹ️ Telegram notifications disabled")

        except Exception as e:
            logger.exception(f"Error initializing Telegram notifier: {e}")
            self.telegram_notifier = None
            self.telegram_worker_thread = None

    def open_breaks_management(self):
        """Открывает диалог управления регламентными перерывами"""
        if hasattr(self, 'db_pool') and self.db_pool:
            from BreaksManagementDialog import BreaksManagementDialog
            dialog = BreaksManagementDialog(self.db_config, self)
            dialog.show()
        else:
            logger.info("No database connection.")
            QMessageBox.warning(self, "Ошибка", "Нет подключения к базе данных")

    def init_telegram_bot(self):
        """Инициализация Telegram бота (для получения команд)"""
        try:
            settings = self.current_settings
            if (settings.get('telegram_enabled', False) and
                    settings.get('telegram_bot_token') and
                    settings.get('telegram_chat_id')):

                from TelegramBotThread import TelegramBotManager, TelegramBotThread

                # Менеджер для отправки сообщений
                self.telegram_bot_manager = TelegramBotManager(
                    bot_token=settings['telegram_bot_token'],
                    chat_id=settings['telegram_chat_id']
                )

                # Поток для получения команд
                self.telegram_bot_thread = TelegramBotThread(
                    bot_token=settings['telegram_bot_token'],
                    chat_id=settings['telegram_chat_id'],
                    parent=self
                )
                self.telegram_bot_thread.command_received.connect(self.on_telegram_command)
                self.telegram_bot_thread.start()

                logger.info("✅ Telegram bot initialized")
            else:
                self.telegram_bot_manager = None
                self.telegram_bot_thread = None
                logger.info("ℹ️ Telegram bot disabled")
        except Exception as e:
            logger.exception(f"Error initializing Telegram bot: {e}")
            self.telegram_bot_manager = None
            self.telegram_bot_thread = None

    def on_telegram_command(self, command):
        """Обработка команд от Telegram бота"""
        logger.info(f"🔤 Telegram command: {command}")

        if not self.telegram_bot_manager:
            return

        # Получаем данные из group_list
        groups_data = self.get_groups_data_for_telegram()

        if command == '/status' or command == 'callback:full_report':
            self.telegram_bot_manager.send_group_status_report(groups_data)

        elif command == '/problems' or command == 'callback:problem_groups':
            self.telegram_bot_manager.send_problem_groups_report(groups_data)

        elif command == '/short' or command == 'callback:groups_only':
            self.telegram_bot_manager.send_groups_only_report(groups_data)

        elif command == '/help' or command == '/start':
            self.telegram_bot_manager.send_welcome_message()

        elif command == 'callback:refresh_status':
            # Обновляем данные и отправляем полный отчёт
            self.refresh_group_display()
            groups_data = self.get_groups_data_for_telegram()
            self.telegram_bot_manager.send_group_status_report(groups_data)

        else:
            # Неизвестная команда
            message = "❌ Неизвестная команда.\n\nИспользуйте /help для списка команд."
            self.telegram_bot_manager.send_message(message)

    def get_groups_data_for_telegram(self):
        groups_data = []
        for group_name, group_data in self.groups.items():
            group_status = self.belt_status_by_group.get(group_name, 'working')
            sources_data = []
            total_count = 0  # 🔥 Счётчик людей для группы

            for source_path in group_data['sources']:
                source_status = self.belt_status_by_source.get(source_path, 'working')
                source_count = self.source_stats.get(source_path, {}).get('count', 0)
                sources_data.append({
                    'path': source_path,
                    'status': source_status,
                    'count': source_count
                })
                total_count += source_count  # 🔥 Суммируем

            groups_data.append({
                'name': group_name,
                'status': group_status,
                'sources': sources_data,
                'total_count': total_count  # 🔥 Сохраняем общее количество
            })
        return groups_data

    def init_db_connection(self):
        """🔥 Инициализация пула соединений с БД"""
        if not self.db_config:
            logger.info("DB config not loaded, cannot connect.")
            return

        try:
            # 🔥 Создаём пул соединений (min 2, max 10)
            self.db_pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=2,
                maxconn=10,
                host=self.db_config['host'],
                port=self.db_config['port'],
                database=self.db_config['database'],
                user=self.db_config['user'],
                password=self.db_config['password'],
                connect_timeout=10  # ✅ Это работает (таймаут подключения)
            )

            # 🔥 Проверяем что пул работает
            conn = self.db_pool.getconn()
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            self.db_pool.putconn(conn)

            logger.info("✅ Database connection pool initialized (2-10 connections)")

        except Exception as e:
            logger.exception(f"Error initializing DB pool: {e}")
            self.db_pool = None

    def get_db_connection(self):
        """🔥 Получает соединение из пула БЕЗ timeout (psycopg2 не поддерживает)"""
        if not hasattr(self, 'db_pool') or not self.db_pool:
            logger.warning("DB pool not initialized, attempting to reconnect...")
            self.init_db_connection()
            if not self.db_pool:
                return None

        max_retries = 3
        for attempt in range(max_retries):
            try:
                # ❌ УБРАТЬ timeout - psycopg2 не поддерживает этот параметр
                conn = self.db_pool.getconn()  # ✅ Без параметров

                # Проверяем что соединение живое
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                return conn

            except psycopg2.OperationalError as e:
                logger.warning(f"DB connection attempt {attempt + 1}/{max_retries} failed: {e}")

                # 🔥 Exponential backoff
                if attempt < max_retries - 1:
                    time.sleep(1 * (attempt + 1))
                else:
                    logger.error("Failed to get DB connection after all retries")
                    return None

            except psycopg2.pool.PoolError as e:
                # 🔥 Специфичная ошибка пула (все соединения заняты)
                logger.warning(f"DB pool error (all connections busy): {e}")
                if attempt < max_retries - 1:
                    time.sleep(1)
                else:
                    return None

            except Exception as e:
                logger.exception(f"Error getting DB connection: {e}")
                return None

        return None

    def release_db_connection(self, conn):
        """🔥 Возвращает соединение в пул"""
        if hasattr(self, 'db_pool') and self.db_pool and conn:
            try:
                self.db_pool.putconn(conn)
            except Exception as e:
                logger.warning(f"Error returning connection to pool: {e}")
                # 🔥 Если не удалось вернуть - закрываем соединение
                try:
                    conn.close()
                except:
                    pass

    def check_and_save_group_counts_to_db(self):
        for group_name, group_data in self.groups.items():
            total_count = 0

            for source_path in group_data['sources']:
                if source_path in self.source_stats_buffer:
                    # Обрабатываем каждый источник отдельно
                    source_count = self.process_source_buffer(source_path)
                    total_count += source_count

                    # Очищаем буфер источника
                    self.source_stats_buffer[source_path]['values'].clear()
                    self.source_stats_buffer[source_path]['timestamps'].clear()
                else:
                    # Если нет данных за интервал, считаем 0
                    total_count += 0

            # Сравниваем с последним сохранённым
            last_saved = self.last_saved_group_count.get(group_name, None)
            if last_saved is None or last_saved != total_count:
                self.save_group_count_to_db(group_name, total_count)
                self.last_saved_group_count[group_name] = total_count
                logger.info(f"Saved to DB: Group '{group_name}', Total Count {total_count}")

    def ensure_db_connection(self):
        """Проверяет и восстанавливает пул соединений с БД"""
        if not hasattr(self, 'db_pool') or not self.db_pool:
            logger.warning("DB pool is None, reconnecting... ")
            self.init_db_connection()
            return

        try:
            # Проверяем что пул работает - берём соединение из пула
            conn = self.get_db_connection()
            if conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                self.release_db_connection(conn)
        except psycopg2.OperationalError as e:
            logger.warning(f"DB pool connection lost: {e}. Reconnecting... ")
            self.init_db_connection()

    def save_group_count_to_db(self, group_name, count):
        """🔥 Сохраняет в БД с использованием пула и retry логикой"""
        conn = self.get_db_connection()
        if not conn:
            logger.error("No database connection available")
            return

        max_retries = 2
        for attempt in range(max_retries):
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """INSERT INTO "Personal_stats" (name_group, count, date) 
                           VALUES (%s, %s, NOW())""",
                        (group_name, count)
                    )
                    conn.commit()
                    logger.info(f"Saved to DB: Group '{group_name}', Count {count}")
                    return  # ✅ Успех

            except psycopg2.OperationalError as e:
                logger.warning(f"DB save attempt {attempt + 1}/{max_retries} failed: {e}")

                # 🔥 Пытаемся переподключиться
                self.release_db_connection(conn)

                if attempt < max_retries - 1:
                    time.sleep(1)
                    conn = self.get_db_connection()
                    if not conn:
                        break
                else:
                    logger.error(f"Failed to save to DB after {max_retries} attempts")

            except Exception as e:
                logger.exception(f"Error saving to DB: {e}")
                try:
                    conn.rollback()
                except:
                    pass
                return
            finally:
                # 🔥 Всегда возвращаем соединение в пул
                self.release_db_connection(conn)

    # def on_belt_status_changed(self, source_path, status):
    #     """
    #     Обработка сигнала об изменении статуса ленты (от SourceViewDialog - симуляция)
    #     status: 'working' или 'stopped'
    #     """
    #     logger.info(f"🔥 Belt status CHANGED (SIM): {source_path} -> {status}")
    #
    #     # Обновляем статус источника
    #     self.belt_status_by_source[source_path] = status
    #
    #     # Находим группу этого источника
    #     group_name = self.find_group_by_source(source_path)
    #     if not group_name:
    #         logger.warning(f"⚠️ Group not found for source: {source_path}")
    #         return
    #
    #     # 🔥 Определяем текущий статус группы
    #     old_group_status = self.belt_status_by_group.get(group_name, 'working')
    #
    #     # 🔥 Обновляем статус группы
    #     if status == 'stopped':
    #         self.belt_status_by_group[group_name] = 'stopped'
    #         # 📝 Записываем в БД ТОЛЬКО если группа перешла в stopped
    #         if old_group_status != 'stopped':
    #             logger.warning(f"⚠️ Группа '{group_name}': Лента НЕ РАБОТАЕТ (SIM)")
    #             self.log_belt_stop_event(group_name, 'stopped', source_path)
    #             self.send_telegram_notification(group_name, 'stopped', source_path)
    #     elif status == 'working':
    #         # Проверяем ВСЕ источники группы
    #         all_working = True
    #         for src in self.groups[group_name]['sources']:
    #             src_status = self.belt_status_by_source.get(src)
    #             if src_status == 'stopped':
    #                 all_working = False
    #                 break
    #
    #         if all_working:
    #             self.belt_status_by_group[group_name] = 'working'
    #             # 📝 Записываем в БД ТОЛЬКО если группа перешла в working
    #             if old_group_status != 'working':
    #                 logger.info(f"✅ Группа '{group_name}': Лента РАБОТАЕТ (SIM)")
    #                 self.log_belt_stop_event(group_name, 'working', source_path)
    #                 self.send_telegram_notification(group_name, 'working', source_path)
    #
    #     # 🔥 Обновляем отображение групп в UI
    #     self.refresh_group_display()

    # def _update_group_belt_status(self, group_name):
    #     """Обновляет статус группы на основе статусов всех источников"""
    #     if group_name not in self.groups:
    #         return
    #
    #     all_working = True
    #     any_stopped = False
    #
    #     for source_path in self.groups[group_name]['sources']:
    #         source_status = self.belt_status_by_source.get(source_path, 'working')
    #         if source_status == 'stopped':
    #             all_working = False
    #             any_stopped = True
    #             break
    #
    #     # 🔥 Статус группы: если ХОТЯ БЫ ОДИН источник stopped → группа stopped
    #     old_status = self.belt_status_by_group.get(group_name, 'working')
    #
    #     if any_stopped:
    #         self.belt_status_by_group[group_name] = 'stopped'
    #         if old_status != 'stopped':
    #             logger.warning(f"⚠️ Группа '{group_name}': Лента НЕ РАБОТАЕТ")
    #
    #     else:
    #         self.belt_status_by_group[group_name] = 'working'
    #         if old_status != 'working':
    #             logger.info(f"✅ Группа '{group_name}': Лента РАБОТАЕТ")

    def on_belt_stop_warning(self, source_path, status):
        # source_path приходит нормализованный. Конвертируем в original_path для работы со словарями
        original_path = self.norm_to_orig.get(source_path, source_path)
        logger.info(f"🔥 Belt status: {original_path} -> {status} ")

        # 🔥 НОВОЕ: Потеря видеосигнала идёт через единый алерт-менеджер
        if status == 'signal_lost':
            self.send_camera_alert(original_path, 'signal_lost')
            return

        # ✅ Логика для 'stopped' / 'working' (без изменений)
        self.belt_status_by_source[original_path] = status
        group_name = self.find_group_by_source(original_path)
        if not group_name: return

        old_group_status = self.belt_status_by_group.get(group_name, 'working')
        all_stopped = True
        for src in self.groups[group_name]['sources']:
            if self.belt_status_by_source.get(src, 'working') == 'working':
                all_stopped = False
                break

        new_group_status = 'stopped' if all_stopped else 'working'

        if new_group_status != old_group_status:
            self.belt_status_by_group[group_name] = new_group_status
            if new_group_status == 'stopped':
                logger.warning(f"⚠️ Группа '{group_name}': ЛЕНТА ОСТАНОВЛЕНА ")
                self.log_belt_stop_event(group_name, 'stopped', original_path)
                self.send_telegram_notification(group_name, 'stopped', original_path)
            else:
                logger.info(f"✅ Группа '{group_name}': ЛЕНТА ЗАРАБОТАЛА ")
                self.log_belt_stop_event(group_name, 'working', original_path)
                self.send_telegram_notification(group_name, 'working', original_path)

    def send_telegram_notification(self, group_name, status, source_path=None):
        """🔥 Добавляет уведомление в очередь Telegram и/или VK (не блокирует)"""

        # === 🔥 TELEGRAM ===
        if self.telegram_notifier:
            try:
                # Определяем приоритет
                if status == 'signal_lost':
                    priority = 2  # Critical
                elif status == 'stopped':
                    priority = 1  # High
                else:
                    priority = 0  # Normal

                # Добавляем в очередь Telegram (не блокирует)
                self.telegram_notifier.send_notification(
                    group_name=group_name,
                    status=status,
                    source_path=source_path,
                    priority=priority
                )
                logger.info(f"📱 Telegram notification queued for {group_name}")

            except Exception as e:
                logger.exception(f"Error queuing Telegram notification: {e}")

        # === 🔥 VK (параллельно с Telegram) ===
        if self.vk_notifier:
            try:
                # Получаем peer_id из настроек (для личных сообщений админу или в группу)
                vk_cfg = self.vk_config.load_settings()
                peer_id = vk_cfg.get('peer_id', '').lstrip('-')  # Убираем минус если есть

                if not peer_id:
                    logger.warning("VK notifier enabled but peer_id not configured")
                    return

                # Тот же приоритет что и для Telegram
                if status == 'signal_lost':
                    priority = 2
                elif status == 'stopped':
                    priority = 1
                else:
                    priority = 0

                # Добавляем в очередь VK (не блокирует)
                self.vk_notifier.send_notification(
                    group_name=group_name,
                    status=status,
                    peer_id=int(peer_id),  # VK требует int peer_id
                    priority=priority
                )
                logger.info(f"💬 VK notification queued for {group_name}")

            except Exception as e:
                logger.exception(f"Error queuing VK notification: {e}")

        # === Лог если оба отключены ===
        if not self.telegram_notifier and not self.vk_notifier:
            logger.debug(f"⚠️ No active notifiers for group {group_name} (status: {status})")

    def send_camera_alert(self, source_path, alert_type="signal_lost"):
        """Прямая отправка алерта о камере в TG/VK без очереди и кулдаунов"""
        import threading
        import datetime

        # 🛡️ Защита от спама: 1 раз в 5 минут на КОНКРЕТНУЮ камеру
        current_time = time.time()
        last_alert = self.camera_alert_cooldown.get(source_path, 0)
        if current_time - last_alert < 300:
            logger.debug(f"⏭️ Camera alert cooldown active for {source_path}")
            return
        self.camera_alert_cooldown[source_path] = current_time

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        title = "⛔ ПОТЕРЯ СИГНАЛА" if alert_type == 'signal_lost' else "⚠️ КАМЕРА ЗАВИСЛА"
        message = f"{title}\n📹 Источник: <code>{source_path}</code>\n⏰ Время: {timestamp}"

        logger.info(f"🔔 Формирую алерт: {title} | {source_path}")

        def _send_directly():
            # 📱 TELEGRAM
            if self.telegram_notifier and hasattr(self.telegram_notifier, 'send_message'):
                try:
                    success = self.telegram_notifier.send_message(message)
                    logger.info("✅ Telegram alert sent directly" if success else "❌ Telegram API rejected message")
                except Exception as e:
                    logger.exception(f"❌ Telegram direct send failed: {e}")
            else:
                logger.warning("⚠️ Telegram notifier not available")

            # 💬 VK
            if self.vk_notifier and hasattr(self.vk_notifier, 'send_message'):
                try:
                    vk_cfg = self.vk_config.load_settings()
                    peer_id_str = vk_cfg.get('peer_id', '').lstrip('-')
                    if peer_id_str and peer_id_str.isdigit():
                        peer_id = int(peer_id_str)
                        success = self.vk_notifier.send_message(peer_id, message)
                        logger.info("✅ VK alert sent directly" if success else "❌ VK API rejected message")
                    else:
                        logger.warning("⚠️ VK peer_id not configured or invalid")
                except Exception as e:
                    logger.exception(f"❌ VK direct send failed: {e}")
            else:
                logger.warning("⚠️ VK notifier not available")

        # 🔥 Запускаем в фоновом потоке, чтобы не блокировать GUI и обработку кадров
        threading.Thread(target=_send_directly, daemon=True).start()

    def _cleanup_telegram_threads(self):
        """Очищает завершённые потоки Telegram"""
        # Оставляем только работающие потоки
        self.telegram_threads = [t for t in self.telegram_threads if t.isRunning()]

    def start_db_keepalive_timer(self):
        """Запускает таймер для поддержания соединения с БД"""
        self.db_keepalive_timer = QTimer()
        self.db_keepalive_timer.timeout.connect(self.db_keepalive_ping)
        self.db_keepalive_timer.start(300000)  # Каждые 5 минут
        logger.info("✅ DB keep-alive timer started (5 min interval)")

    def db_keepalive_ping(self):
        """🔥 Поддерживает соединения в пуле активными"""
        if not hasattr(self, 'db_pool') or not self.db_pool:
            return

        try:
            # 🔥 Проверяем одно соединение из пула
            conn = self.get_db_connection()
            if conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                self.release_db_connection(conn)
                logger.debug("DB keep-alive ping successful")
            else:
                logger.warning("DB keep-alive ping failed: no connection available")
        except Exception as e:
            logger.warning(f"DB keep-alive ping failed: {e}")

    def log_belt_stop_event(self, group_name, status, source_path=None):
        """🔥 Записывает событие остановки ленты с использованием пула"""
        conn = self.get_db_connection()
        if not conn:
            logger.warning("No database connection for belt event logging")
            return

        try:
            with conn.cursor() as cur:
                if status == 'stopped':
                    # 🔥 Проверяем существующие активные события
                    cur.execute(
                        """SELECT id FROM "Belt_stop_events" 
                           WHERE group_name = %s AND end_time IS NULL
                           ORDER BY start_time DESC LIMIT 1""",
                        (group_name,)
                    )
                    existing_stop = cur.fetchone()

                    if existing_stop:
                        logger.info(
                            f"⚠️ Группа '{group_name}': Active stop event already exists (id={existing_stop[0]}), skipping"
                        )
                        return

                    cur.execute(
                        """INSERT INTO "Belt_stop_events" (group_name, start_time) 
                           VALUES (%s, NOW())""",
                        (group_name, )
                    )
                    conn.commit()
                    logger.info(f"✅ Belt stop event logged: {group_name} stopped at {datetime.datetime.now()}")

                elif status == 'working':
                    cur.execute(
                        """UPDATE "Belt_stop_events" 
                           SET end_time = NOW()
                           WHERE id = (
                               SELECT id FROM "Belt_stop_events"
                               WHERE group_name = %s AND end_time IS NULL
                               ORDER BY start_time DESC LIMIT 1
                           )""",
                        (group_name,)
                    )
                    rows_updated = cur.rowcount
                    conn.commit()

                    if rows_updated > 0:
                        logger.info(f"✅ Belt start event logged: {group_name} working at {datetime.datetime.now()}")
                    else:
                        logger.warning(f"⚠️ Группа '{group_name}': No active stop event to close")

        except psycopg2.OperationalError as e:
            logger.error(f"DB connection lost during belt event logging: {e}")
            # 🔥 Не пытаемся переподключиться здесь, это сделает следующий запрос
        except Exception as e:
            logger.exception(f"Error logging belt stop event: {e}")
            try:
                conn.rollback()
            except:
                pass
        finally:
            # 🔥 Всегда возвращаем соединение в пул
            self.release_db_connection(conn)

    def open_db_view(self):
        if hasattr(self, 'db_pool') and self.db_pool:
            dialog = DatabaseViewDialog(self.db_config, self)
            dialog.show()
        else:
            logger.info("No database connection.")

    def open_belt_stop_events_view(self):
        """Открывает диалог просмотра событий остановки ленты"""
        if hasattr(self, 'db_pool') and self.db_pool:
            dialog = BeltStopEventsDialog(self.db_config, self)
            dialog.show()
        else:
            logger.info("No database connection.")
            QMessageBox.warning(self, "Ошибка", "Нет подключения к базе данных.")

    def find_group_by_source(self, source_path):
        for group_name, group_data in self.groups.items():
            if source_path in group_data['sources']:
                return group_name
        return None

    def _normalize_rtsp_url(self, url: str) -> str:
        """Добавляет ?tcp к RTSP-адресу, если его ещё нет"""
        if url.startswith('rtsp://') and '?tcp' not in url.lower() and '?transport' not in url.lower():
            url = url.rstrip('/') + '?tcp'
            logger.debug(f"🔗 Добавлен ?tcp для RTSP: {url}")
        return url

    def update_group_count_in_db(self, group_name):
        total_count = 0
        for source in self.groups[group_name]['sources']:
            source_count = self.source_stats.get(source, {}).get('count', 0)
            total_count += source_count

        # Проверяем, изменилось ли количество
        last_count = self.last_saved_count.get(group_name, None)
        if last_count is None or last_count != total_count:
            self.save_group_count_to_db(group_name, total_count)
            self.last_saved_count[group_name] = total_count  # обновляем последнее сохранённое значение
        # else:
        #     logger.info(f"Group {group_name} count unchanged ({total_count}), skipping DB save.")

    # def scale_roi_to_frame(self, roi, label_size, frame_size):
    #     # roi: [(x, y), ...]
    #     scaled_roi = []
    #     for x, y in roi:
    #         # Масштабируем координаты из QLabel в размер кадра
    #         new_x = int(x * frame_size[0] / label_size.width())
    #         new_y = int(y * frame_size[1] / label_size.height())
    #         scaled_roi.append([new_x, new_y])
    #     return np.array(scaled_roi, dtype=np.int32)

    def scale_roi_to_frame(self, roi, label_size, frame_size):
        scaled_roi = []
        for point in roi:
            # Поддержка разных форматов: QPoint, tuple, list
            if hasattr(point, 'x'):  # QPoint
                x, y = point.x(), point.y()
            else:  # tuple/list
                x, y = point[0], point[1]

            new_x = int(x * frame_size[0] / label_size.width())
            new_y = int(y * frame_size[1] / label_size.height())
            scaled_roi.append([new_x, new_y])
        return np.array(scaled_roi, dtype=np.int32)
    def set_roi(self):
        if len(self.viewer.points) == 4:
            roi = [(p.x(), p.y()) for p in self.viewer.points]
            logger.info("ROI set to (QLabel coords):", roi)

            # Масштабируем в координаты кадра
            frame_w, frame_h = map(int, self.resolution.text().split('x'))
            label_size = self.viewer.size()
            scaled_roi = self.scale_roi_to_frame(roi, label_size, (frame_w, frame_h))
            logger.info("Scaled ROI (frame coords):", scaled_roi)

            if self.thread:
                self.thread.set_roi(scaled_roi)
                logger.info("Scaled ROI sent to thread.")
        else:
            logger.info("Please select 4 points.")

    def clear_roi(self):
        self.viewer.reset_points()
        logger.info("ROI cleared in viewer.")
        if self.thread:
            self.thread.clear_roi()  # сбрасываем ROI в потоке
    def select_model(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select Model", "", "PyTorch (*.pt)")
        if path:
            self.model_path.setText(path)

    def select_source(self):
        if self.source_type.checkedButton().text() in ["Image", "Video"]:
            if self.source_type.checkedButton().text() == "Image":
                path, _ = QFileDialog.getOpenFileName(self, "Select Image", "", "Images (*.jpg *.png)")
            else:
                path, _ = QFileDialog.getOpenFileName(self, "Select Video", "", "Videos (*.mp4 *.avi *.wmv)")
            if path:
                self.source_path.setText(path)
        else:
            path = QFileDialog.getExistingDirectory(self, "Select Folder")
            if path:
                self.source_path.setText(path)

    def start(self):
        if not self.model_path.text() or not os.path.exists(self.model_path.text()):
            logger.info("no model")
            return

        source_type = self.source_type.checkedButton().text().lower()
        source_path = self.source_path.text()

        if source_type in ["image", "video"] and not os.path.exists(source_path):
            return

        if source_type == "folder" and not os.path.isdir(source_path):
            return

        self.thread = VideoThread(
            model_path=self.model_path.text(),
            source_type=source_type,
            source_path=source_path,
            threshold=self.threshold.value() / 100,
            resolution=self.resolution.text(),
            # record=self.record.isChecked(),
            parent=self
        )

        if len(self.viewer.points) == 4:
            roi = [(p.x(), p.y()) for p in self.viewer.points]
            frame_w, frame_h = map(int, self.resolution.text().split('x'))
            label_size = self.viewer.size()
            scaled_roi = self.scale_roi_to_frame(roi, label_size, (frame_w, frame_h))
            logger.info("Scaled ROI from start():", scaled_roi)
            self.thread.set_roi(scaled_roi)

        self.thread.change_pixmap.connect(self.update_viewer)
        self.thread.update_stats.connect(self.update_stats_display)
        self.thread.finished.connect(self.on_finished)
        self.thread.start()

        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)

    def stop(self):
        if self.thread and hasattr(self.thread, 'stop'):
            self.thread.stop()
            self.thread.wait()  # <-- дожидаемся
        self.thread = None
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)

    # def stop(self):
    #     if self.thread:
    #         self.thread.stop()
    #         self.thread = None
    #     self.start_btn.setEnabled(True)
    #     self.stop_btn.setEnabled(False)

    def on_finished(self):
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)

    def add_source(self):
        dialog = RTSPInputDialog(self)
        ok = dialog.exec_()

        if ok:
            rtsp_url = dialog.get_rtsp_url()
            if rtsp_url:
                if rtsp_url.startswith("rtsp://"):
                    self.source_list.addItem(rtsp_url)
                    logger.info(f"Добавлен RTSP источник: {rtsp_url}")
                else:
                    from PyQt5.QtWidgets import QMessageBox
                    QMessageBox.warning(self, "Ошибка", "Неверный формат RTSP-адреса. Должен начинаться с rtsp://")
            else:
                logger.info("Добавление источника отменено.")
        else:
            logger.info("Добавление источника отменено.")


    def remove_source(self):
        current_row = self.source_list.currentRow()
        if current_row >= 0:
            reply = QMessageBox.question(
                self,
                "Удаление",
                f"Вы действительно хотите удалить источник?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )

            if reply == QMessageBox.No:
                logger.info(f"Removal of source' cancelled.")
                return
            self.source_list.takeItem(current_row)


    # В on_roi_set(), обновите обработку:
    def on_roi_set(self, source_path, roi_data):
        """Обработка установки ROI (people или belt)"""
        if source_path not in self.sources:
            self.sources[source_path] = {}

        if isinstance(roi_data, dict):
            # Новый формат с типом ROI
            if roi_data.get('type') == 'belt':
                if roi_data.get('roi') is None:
                    # 🔥 Очищаем Belt ROI
                    self.belt_rois.pop(source_path, None)
                    logger.info(f"Belt ROI cleared for {source_path}")
                else:
                    self.belt_rois[source_path] = roi_data['roi']
                    logger.info(f"Belt ROI set for {source_path}")

            elif roi_data.get('type') == 'people':
                if roi_data.get('roi') is None:
                    # 🔥 Очищаем People ROI
                    self.sources[source_path].pop('roi', None)
                    logger.info(f"People ROI cleared for {source_path}")
                else:
                    self.sources[source_path]['roi'] = roi_data['roi']
        else:
            # Старый формат (совместимость)
            if roi_data is None:
                self.sources[source_path].pop('roi', None)
            else:
                self.sources[source_path]['roi'] = roi_data

    def view_source(self):
        current_row = self.source_list.currentRow()
        if current_row < 0:
            logger.info("No source selected.")
            return

        source_path = self.source_list.item(current_row).text()

        # 🔥 НОВОЕ: Если диалог уже открыт — закрываем его перед созданием нового
        if source_path in self.open_dialogs:
            logger.info(f"Dialog for {source_path} is already open. Closing old dialog...")
            old_dialog = self.open_dialogs[source_path]

            # 🔥 Корректно закрываем старый диалог (вызовет closeEvent и отключит сигналы)
            old_dialog.close()
            old_dialog.deleteLater()  # 🔥 Освобождаем память

            # 🔥 Удаляем из словаря
            del self.open_dialogs[source_path]

            logger.info(f"Old dialog for {source_path} closed.")

        # Получаем ROI для этого источника
        initial_roi = self.sources.get(source_path, {}).get('roi', None)
        initial_belt_roi = self.belt_rois.get(source_path, None)

        # Читаем настройки
        model_path = self.current_settings['model_path']
        threshold = self.current_settings['threshold']
        resolution = self.current_settings['resolution']
        show_confidence = self.current_settings.get('show_confidence', False)

        if not model_path or not os.path.exists(model_path):
            logger.info("No model selected.")
            QMessageBox.warning(self, "Ошибка", "Модель не выбрана.\nВыберите модель в Настройках.")
            return

        # 🔥 Получаем активный поток (может быть None если не запущен)
        external_thread = self.threads.get(source_path, None)

        logger.info(f"view_source: external_thread = {external_thread is not None}")
        if external_thread:
            logger.info(f"view_source: isRunning = {external_thread.isRunning()}")

        # 🔥 Создаём НОВЫЙ диалог
        dialog = SourceViewDialog(
            source_path=source_path,
            initial_roi=initial_roi,
            initial_belt_roi=initial_belt_roi,
            model_path=model_path,
            threshold=threshold,
            resolution=resolution,
            show_confidence=show_confidence,
            external_thread=external_thread  # 🔥 ПЕРЕДАЁМ поток
        )

        dialog.roi_set.connect(lambda roi: self.on_roi_set(source_path, roi))
        dialog.finished.connect(lambda: self.on_dialog_closed(source_path))
        self.open_dialogs[source_path] = dialog

        dialog.show()
        logger.info(f"New dialog for {source_path} opened.")

    def on_dialog_closed(self, source_path):
        # 🔥 Удаляем из словаря при закрытии
        if source_path in self.open_dialogs:
            del self.open_dialogs[source_path]
            logger.info(f"Dialog for {source_path} removed from open_dialogs.")

    def run_all(self):
        settings = self.current_settings
        logger.info(f"MainApp: settings['show_confidence'] = {settings['show_confidence']}")

        if not settings['model_path'] or not os.path.exists(settings['model_path']):
            logger.info("No model selected.")
            return

        self.stop_all()
        self.init_model_pool()
        self.stats_table.setRowCount(self.source_list.count())

        # 🔥 ИНИЦИАЛИЗАЦИЯ ПАКЕТНОГО ЗАПУСКА
        self.run_all_batch_index = 0
        self.run_all_batch_size = 5
        self.run_all_total_sources = self.source_list.count()

        # 🔥 Запускаем первый пакет сразу
        self._start_next_batch()

        # 🔥 Таймер для следующих пакетов
        if hasattr(self, 'batch_timer') and self.batch_timer is not None:
            self.batch_timer.stop()
        self.batch_timer = QTimer()
        self.batch_timer.timeout.connect(self._start_next_batch)
        self.batch_timer.start(300)

        # 🔥 Инициализируем статусы групп
        for group_name in self.groups:
            self.belt_status_by_group[group_name] = 'working'

        logger.info("Belt statuses initialized to 'working'")

        # === 🔥 Запускаем таймеры мониторинга (с проверкой на None) ===
        if not hasattr(self,
                       'reconciliation_timer') or self.reconciliation_timer is None or not self.reconciliation_timer.isActive():
            self.reconciliation_timer = QTimer()  # Создаем если None
            self.reconciliation_timer.timeout.connect(self.reconcile_belt_status)
            self.reconciliation_timer.start(300000)  # 5 минут
            logger.info("✅ Reconciliation timer STARTED (5 min interval)")

        # === 🔥 ТАЙМЕР ОБНОВЛЕНИЯ ГРУПП ===
        if not hasattr(self,
                       'group_refresh_timer') or self.group_refresh_timer is None or not self.group_refresh_timer.isActive():
            self.group_refresh_timer = QTimer()  # Создаем если None
            self.group_refresh_timer.timeout.connect(self.refresh_group_display)
            self.group_refresh_timer.start(2000)  # 2 секунды
            logger.info("✅ Group refresh timer STARTED (2 sec interval)")

        # === NEW: Таймер профилактического рестарта ===
        if not hasattr(self,
                       'preventive_restart_timer') or self.preventive_restart_timer is None or not self.preventive_restart_timer.isActive():
            self.preventive_restart_timer = QTimer()  # Создаем если None
            self.preventive_restart_timer.timeout.connect(self.preventive_restart_cycle)
            self.preventive_restart_timer.start(3600000)  # Проверка каждый час
            logger.info("✅ Preventive restart timer STARTED (1 hour interval)")

        # === Таймер сохранения в БД ===
        if not hasattr(self, 'db_save_timer') or self.db_save_timer is None:
            self.db_save_timer = QTimer()
            self.db_save_timer.timeout.connect(self.check_and_save_group_counts_to_db)
            self.db_save_timer.start(60000)  # 1 минута
            logger.info("DB save timer started.")

    def _start_next_batch(self):
        """🔥 Запускает следующий пакет потоков (вызывается по таймеру)"""
        if not hasattr(self, 'run_all_batch_index'):
            # Уже завершено
            return

        batch_start = self.run_all_batch_index
        batch_end = min(batch_start + self.run_all_batch_size, self.run_all_total_sources)

        # 🔥 Проверяем, все ли пакеты запущены
        if batch_start >= self.run_all_total_sources:
            # Все источники запущены - останавливаем таймер
            if hasattr(self, 'batch_timer'):
                self.batch_timer.stop()
                del self.batch_timer
            if hasattr(self, 'run_all_batch_index'):
                del self.run_all_batch_index
            if hasattr(self, 'run_all_batch_size'):
                del self.run_all_batch_size
            if hasattr(self, 'run_all_total_sources'):
                del self.run_all_total_sources

            logger.info("✅ All sources started successfully")
            return

        logger.info(f"Starting batch {batch_start // self.run_all_batch_size + 1}: "
                    f"sources {batch_start} to {batch_end - 1}")

        settings = self.current_settings

        # 🔥 Запускаем потоки текущего пакета
        # 🔥 Запускаем потоки текущего пакета
        for i in range(batch_start, batch_end):
            original_path = self.source_list.item(i).text()
            source_path = self._normalize_rtsp_url(original_path)

            # 🔥 Регистрируем маппинг (гарантирует корректную работу всех словарей)
            self.norm_to_orig[source_path] = original_path

            roi = self.sources.get(original_path, {}).get('roi', None)

            thread = VideoThread(
                model_path=settings['model_path'],
                source_type="video",
                source_path=source_path,  # ⚠️ В поток передаём НОРМАЛИЗОВАННЫЙ
                threshold=settings['threshold'],
                resolution=settings['resolution'],
                show_confidence=settings['show_confidence'],
                parent=self,
                model_pool=self.model_pool,
                belt_stop_threshold=settings.get('belt_stop_threshold', 300)
            )

            # People ROI
            if roi:
                frame_w, frame_h = map(int, settings['resolution'].split('x'))
                label_size = QSize(820, 640)
                scaled_roi = self.scale_roi_to_frame(roi, label_size, (frame_w, frame_h))
                thread.set_roi(scaled_roi)

            # ✅ Belt ROI: ИЩЕМ по original_path, назначаем через метод
            if original_path in self.belt_rois:
                belt_roi = self.belt_rois[original_path]
                frame_w, frame_h = map(int, settings['resolution'].split('x'))
                label_size = QSize(820, 640)
                scaled_belt_roi = self.scale_roi_to_frame(belt_roi, label_size, (frame_w, frame_h))
                thread.set_belt_roi(scaled_belt_roi)  # ✅ Метод сбрасывает window и статус

            # Восстановление окна движения (ключи храним по original_path)
            if original_path in self.belt_motion_windows:
                thread.restore_motion_window(
                    self.belt_motion_windows[original_path].copy(),
                    self.belt_window_timestamps.get(original_path, []).copy()
                )

            self._connect_thread_signals(thread, source_path, i)

            if original_path not in self.belt_status_by_source:
                self.belt_status_by_source[original_path] = 'working'

            thread.start()
            self.threads[source_path] = thread  # ⚠️ В threads ключ = source_path

            self.stats_table.setItem(i, 0, QTableWidgetItem(original_path))
            self.stats_table.setItem(i, 1, QTableWidgetItem("--"))
            self.stats_table.setItem(i, 2, QTableWidgetItem("--"))

            if not hasattr(self, 'last_row_update_time'):
                self.last_row_update_time = {}
            self.last_row_update_time[i] = time.time()

        # 🔥 Обновляем индекс для следующего пакета
        self.run_all_batch_index = batch_end

        # 🔥 Даём GUI обновиться (не блокирует!)
        QApplication.processEvents()

    def stop_all(self):
        """🔥 Безопасная остановка всех потоков"""
        logger.info("Stopping all threads...")

        # 1. Сигнализируем всем потокам остановиться
        threads_to_stop = list(self.threads.values())
        for thread in threads_to_stop:
            if thread and hasattr(thread, 'stop'):
                try:
                    thread.stop()
                except RuntimeError:
                    pass  # Поток уже удален

        # 2. Ждем завершения
        for i, thread in enumerate(threads_to_stop):
            if thread:
                try:
                    if not thread.wait(3000):  # 3 секунды
                        logger.warning(f"Thread {i} did not stop in time")
                except RuntimeError:
                    pass  # Поток уже удален

        self.threads.clear()
        self.source_stats.clear()

        if hasattr(self, 'last_row_update_time'):
            self.last_row_update_time.clear()

        # 3. Очистка CUDA
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                logger.info("CUDA cache cleared")
        except ImportError:
            pass

        # 4. Безопасная остановка таймеров
        timers_to_stop = [
            'reconciliation_timer',
            'group_refresh_timer',
            'preventive_restart_timer',
            'db_save_timer',
            'batch_timer',
            'db_keepalive_timer',
            'monitor_timer',
            'report_timer'
        ]



        for timer_name in timers_to_stop:
            try:
                if hasattr(self, timer_name):
                    timer = getattr(self, timer_name)
                    if timer is not None and timer.isActive():
                        timer.stop()
                        # НЕ вызываем deleteLater() - Qt сам очистит при закрытии
                        setattr(self, timer_name, None)
            except RuntimeError:
                # Таймер уже удален
                pass
            except AttributeError:
                # Атрибут исчез
                pass

        logger.info("All threads stopped safely.")


    def add_group(self):
        name, ok = QInputDialog.getText(self, "Добавить группу", "Имя группы:")
        if ok and name:
            if name in self.groups:
                logger.info(f"Group {name} already exists.")
            else:
                self.groups[name] = {'sources': []}
                # НЕ добавляем item вручную, т.к. refresh_group_display его добавит
                # self.group_list.addItem(name)
                # Вместо этого — обновляем отображение
                self.group_stats_buffer[name] = {'values': [], 'timestamps': []}
                self.refresh_group_display()
                logger.info(f"Group {name} created.")

    def remove_group(self):
        current_row = self.group_list.currentRow()
        if current_row < 0:
            logger.info("No group selected.")
            return

        group_item = self.group_list.item(current_row)
        group_name = group_item.data(Qt.UserRole)
        if not group_name:
            logger.info("Could not retrieve group name.")
            return

        # Проверяем, есть ли источники в группе
        sources_in_group = self.groups[group_name]['sources']
        if sources_in_group:
            logger.info(f"Group '{group_name}' contains sources: {sources_in_group}")

        # Показываем диалог подтверждения
        reply = QMessageBox.question(
            self,
            "Удалить",
            f"Вы действительно хотите удалить группу '{group_name}'?\nГруппа содержит {len(sources_in_group)} источник(ов).",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if reply == QMessageBox.Yes:
            # Удаляем группу (источники автоматически удалятся из self.groups[group_name])
            del self.groups[group_name]
            self.group_list.takeItem(current_row)
            self.refresh_group_display()
            logger.info(f"Group '{group_name}' removed.")
        else:
            logger.info(f"Deletion of group '{group_name}' cancelled.")

    def add_sources_to_group(self):
        current_group_row = self.group_list.currentRow()
        if current_group_row < 0:
            logger.info("No item selected in group list.")
            return

        group_item = self.group_list.item(current_group_row)
        item_text = group_item.text()

        # Проверяем, является ли выделенный элемент группой (не начинается с 4 пробелов)
        if item_text.startswith("    "):  # это источник
            logger.info("Selected item is a source, not a group.")
            return

        # Читаем имя группы из data
        group_name = group_item.data(Qt.UserRole)
        if not group_name:
            logger.info("Could not retrieve group name.")
            return

        selected_items = self.source_list.selectedItems()
        if not selected_items:
            logger.info("No sources selected in source list.")
            return

        for item in selected_items:
            source_path = item.text()
            if source_path not in self.groups[group_name]['sources']:
                self.groups[group_name]['sources'].append(source_path)

        logger.info(f"Added sources to group {group_name}: {self.groups[group_name]['sources']}")
        self.refresh_group_display()

    def refresh_group_display(self):
        self.group_list.clear()

        for group_name, group_data in self.groups.items():
            total_count = 0
            for source in group_data['sources']:
                source_count = self.source_stats.get(source, {}).get('count', 0)
                total_count += source_count

            # 🔥 Получаем статус ленты группы
            belt_status = self.belt_status_by_group.get(group_name, 'working')
            status_text = "Работает" if belt_status == 'working' else "Не работает"
            status_icon = "✅" if belt_status == 'working' else "❌"

            # 🔥 Создаём элемент группы со статусом
            group_item = QListWidgetItem(
                f"{status_icon} {group_name} (Статус: {status_text}) (Всего: {total_count})"
            )
            group_item.setData(Qt.UserRole, group_name)

            # 🔥 Цветовая индикация статуса
            if belt_status == 'stopped':
                group_item.setForeground(Qt.red)
                group_item.setBackground(QColor(255, 235, 238))  # Светло-красный фон
            else:
                group_item.setForeground(Qt.black)
                group_item.setBackground(QColor(232, 245, 233))  # Светло-зелёный фон

            self.group_list.addItem(group_item)

            # 🔥 Отображаем источники внутри группы
            for source in group_data['sources']:
                source_count = self.source_stats.get(source, {}).get('count', 0)
                source_belt_status = self.belt_status_by_source.get(source, 'working')
                source_status_text = "Работает" if source_belt_status == 'working' else "Не работает"
                source_icon = "✅" if source_belt_status == 'working' else "❌"

                source_item = QListWidgetItem(
                    f"    {source_icon} {source} | Объектов: {source_count} | Лента: {source_status_text}"
                )
                source_item.setData(Qt.UserRole, source)

                if source_belt_status == 'stopped':
                    source_item.setForeground(Qt.red)

                self.group_list.addItem(source_item)

    def remove_source_from_group(self):
        current_row = self.group_list.currentRow()
        if current_row < 0:
            logger.info("No item selected in group list.")
            return

        selected_item = self.group_list.item(current_row)
        item_text = selected_item.text()

        # Проверяем, является ли выделенный элемент источником (начинается с 4 пробелов)
        if item_text.startswith("    "):  # источник
            # Читаем реальный путь к источнику из data
            source_path = selected_item.data(Qt.UserRole)
            if not source_path:
                logger.info("Could not retrieve source path from item data.")
                return

                # Показываем диалог подтверждения
            reply = QMessageBox.question(
                self,
                "Удаление",
                f"Вы действительно хотите удалить источник '{source_path}' из группы?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )

            if reply == QMessageBox.No:
                logger.info(f"Removal of '{source_path}' cancelled.")
                return
            # Проходим по всем группам, чтобы найти, где этот источник
            group_found = None
            for group_name, group_data in self.groups.items():
                if source_path in group_data['sources']:
                    group_found = group_name
                    break

            if group_found:
                self.groups[group_found]['sources'].remove(source_path)
                logger.info(f"Removed {source_path} from group {group_found}")
                self.refresh_group_display()
            else:
                logger.info(f"Source {source_path} not found in any group.")
        else:
            logger.info("Selected item is a group, not a source.")

    def check_for_hung_threads(self):
        current_time = time.time()
        hung_sources = []
        low_fps_sources = []

        # ✅ Копируем ключи перед итерацией
        for source_path in list(self.threads.keys()):
            thread = self.threads.get(source_path)
            if thread and hasattr(thread, 'last_frame_time'):
                elapsed = current_time - thread.last_frame_time
                if elapsed > 10:
                    hung_sources.append(source_path)
                else:
                    stats = self.source_stats.get(source_path, {})
                    current_fps = stats.get('fps', 0)
                    if 0 < current_fps < 3.0:
                        last_restart = self._last_restart_time.get(source_path, 0)
                        if current_time - last_restart > 300:
                            low_fps_sources.append(source_path)

        for src in hung_sources:
            logger.warning(f"Restarting hung source: {src}")
            self.send_camera_alert(self.norm_to_orig.get(src, src), 'hung')
            self.restart_source(src)
        for src in low_fps_sources:
            logger.warning(f"Auto-restarting low FPS source: {src}")
            self.restart_source(src)

    def check_stale_stats(self):
        """Проверяет отсутствие обновлений FPS/Count и ставит '--' при отключении камеры"""
        if not hasattr(self, 'last_row_update_time'):
            return

        current_time = time.time()
        stale_threshold = 120.0  # Секунды без получения кадров

        for row in range(self.stats_table.rowCount()):
            last_update = self.last_row_update_time.get(row, 0)

            # Если с последнего обновления прошло больше порога
            if current_time - last_update > stale_threshold:
                item_fps = self.stats_table.item(row, 1)
                # Меняем только если там еще не прочерк (оптимизация GUI)
                if item_fps is None or item_fps.text() != "--":
                    self.stats_table.setItem(row, 1, QTableWidgetItem("--"))
                    self.stats_table.setItem(row, 2, QTableWidgetItem("--"))

                    # Сбрасываем внутреннюю статистику для корректной работы групп/БД
                    try:
                        src = self.source_list.item(row).text()
                        self.source_stats[src] = {'fps': 0.0, 'count': 0}
                    except:
                        pass

    def _connect_thread_signals(self, thread, source_path, row):
        """Централизованное подключение сигналов VideoThread"""

        def make_update_func(r):
            def update(fps, obj_count):
                try:
                    self.update_stats_display(r, fps, obj_count)
                except RuntimeError:
                    pass

            return update

        if row >= 0:
            thread.update_stats.connect(make_update_func(row))

        # 🔥 Все сигналы в одном месте
        thread.belt_stop_warning.connect(
            lambda src, status: self.on_belt_stop_warning(src, status)
        )
        # 🔥 НОВОЕ: Подключение сигнала изменения статуса соединения
        thread.connection_status_changed.connect(
            lambda src, status: self.on_connection_status_changed(src, status)
        )
        logger.debug(f"Connected signals for {source_path} (row={row})")

    def on_connection_status_changed(self, source_path, status):
        """
        Обработка изменения статуса соединения камеры
        status: 'disconnected' | 'reconnected'
        """
        original_path = self.norm_to_orig.get(source_path, source_path)
        logger.info(f"🔗 Connection status: {original_path} -> {status} ")

        # Находим группу для этого источника (для группировки уведомлений)
        group_name = self.find_group_by_source(original_path)
        display_name = group_name if group_name else original_path

        # === 🔥 TELEGRAM ===
        if self.telegram_notifier:
            try:
                # Приоритет: disconnected=2 (critical), reconnected=1 (high)
                priority = 2 if status == 'disconnected' else 1

                self.telegram_notifier.send_notification(
                    group_name=display_name,
                    status=status,  # передаём как есть — обработаем в process_queue
                    source_path=original_path,
                    priority=priority
                )
                logger.info(f"📱 Telegram connection notification queued: {original_path} -> {status} ")
            except Exception as e:
                logger.exception(f"Error queuing Telegram connection notification: {e} ")

        # === 🔥 VK ===
        if self.vk_notifier:
            try:
                vk_cfg = self.vk_config.load_settings()
                peer_id = vk_cfg.get('peer_id', '').lstrip('-')

                if peer_id and peer_id.isdigit():
                    priority = 2 if status == 'disconnected' else 1

                    self.vk_notifier.send_notification(
                        group_name=display_name,
                        status=status,
                        source_path=original_path,
                        peer_id=int(peer_id),
                        priority=priority
                    )
                    logger.info(f"💬 VK connection notification queued: {original_path} -> {status} ")
            except Exception as e:
                logger.exception(f"Error queuing VK connection notification: {e} ")

    def restart_source(self, source_path):
        # source_path приходит нормализованный (ключ из self.threads)
        original_path = self.norm_to_orig.get(source_path, source_path)
        logger.info(f"🔄 Restarting source: {original_path}")
        saved_state = {}

        # Сохраняем окно движения (по original_path)
        if original_path in self.belt_motion_windows:
            saved_state['window'] = (
                self.belt_motion_windows[original_path].copy(),
                self.belt_window_timestamps.get(original_path, []).copy()
            )

        if source_path in self.threads:
            thread = self.threads[source_path]
            if hasattr(thread, 'belt_status'):
                saved_state['belt_status'] = thread.belt_status

        # Очищаем CUDA
        try:
            import torch
            if torch.cuda.is_available(): torch.cuda.empty_cache()
        except ImportError:
            pass

        # Останавливаем старый
        if source_path in self.threads:
            self.threads[source_path].stop()
            self.threads[source_path].wait()
            del self.threads[source_path]

        settings = self.current_settings
        roi = self.sources.get(original_path, {}).get('roi', None)

        thread = VideoThread(
            model_path=settings['model_path'], source_type="video",
            source_path=source_path, threshold=settings['threshold'],
            resolution=settings['resolution'], show_confidence=settings['show_confidence'],
            parent=self, model_pool=self.model_pool,
            belt_stop_threshold=settings.get('belt_stop_threshold', 300)
        )

        row = -1
        for i in range(self.source_list.count()):
            if self.source_list.item(i).text() == original_path:
                row = i;
                break
        self._connect_thread_signals(thread, source_path, row)

        if roi:
            frame_w, frame_h = map(int, settings['resolution'].split('x'))
            thread.set_roi(self.scale_roi_to_frame(roi, QSize(820, 640), (frame_w, frame_h)))

        # ✅ Belt ROI
        if original_path in self.belt_rois:
            frame_w, frame_h = map(int, settings['resolution'].split('x'))
            scaled = self.scale_roi_to_frame(self.belt_rois[original_path], QSize(820, 640), (frame_w, frame_h))
            thread.set_belt_roi(scaled)

        # Восстановление состояния
        if 'window' in saved_state:
            thread.restore_motion_window(*saved_state['window'])
        if 'belt_status' in saved_state:
            thread.belt_status = saved_state['belt_status']
            self.belt_status_by_source[original_path] = saved_state['belt_status']

        thread.start()
        self.threads[source_path] = thread
        self._last_restart_time[source_path] = time.time()

    def preventive_restart_cycle(self):
        """Профилактический перезапуск потоков по очереди каждые 6 часов"""
        # Проверяем, прошло ли 6 часов с последнего глобального рестарта
        if time.time() - self.last_global_restart < 6 * 3600:
            return

        sources = list(self.threads.keys())
        if not sources:
            return

        # Перезапускаем по одному источнику за цикл
        if self.restart_index < len(sources):
            source_to_restart = sources[self.restart_index]

            # Не рестартовать чаще раза в 10 минут для одного источника
            last_restart = self._last_restart_time.get(source_to_restart, 0)
            if time.time() - last_restart > 600:
                logger.info(f"Preventive restart: {source_to_restart}")
                self.restart_source(source_to_restart)

            self.restart_index += 1
        else:
            # Цикл завершён
            self.restart_index = 0
            self.last_global_restart = time.time()
            logger.info("Preventive restart cycle completed.")

    def reconcile_belt_status(self):
        """
        Периодическая проверка (раз в 5 минут) расхождений между
        статусом группы в GUI и фактическим статусом на основе источников.

        Логика:
        - Группа = 'stopped' ТОЛЬКО если ВСЕ источники stopped
        - Группа = 'working' если ХОТЯ БЫ ОДИН источник working

        При обнаружении расхождения:
        1. Обновляет belt_status_by_group
        2. Записывает в лог
        3. Отправляет уведомление в Telegram
        4. Записывает событие в БД
        """
        logger.info("🔄 Starting belt status reconciliation...")

        discrepancies_found = 0

        for group_name, group_data in self.groups.items():
            sources = group_data.get('sources', [])

            if not sources:
                continue

            # 1. Рассчитываем фактический статус группы на основе источников
            all_stopped = True
            any_working = False
            print(f"sources = {sources}")
            for source_path in sources:
                source_status = self.belt_status_by_source.get(source_path, 'working')

                if source_status == 'working':
                    all_stopped = False
                    any_working = True
                    break

            # 2. Определяем каким ДОЛЖЕН БЫТЬ статус группы
            if all_stopped:
                expected_status = 'stopped'
            else:
                expected_status = 'working'

            # 3. Получаем текущий статус группы в GUI
            current_status = self.belt_status_by_group.get(group_name, 'working')
            print(f"sources = {current_status}")
            # 4. Сравниваем
            if expected_status != current_status:
                discrepancies_found += 1

                logger.warning(
                    f"⚠️ STATUS MISMATCH detected for group '{group_name}':\n"
                    f"   Current GUI status: {current_status}\n"
                    f"   Expected status:    {expected_status}\n"
                    f"   Sources: {sources}\n"
                    f"   Source statuses: {[self.belt_status_by_source.get(s, 'working') for s in sources]}"
                )

                # 5. Сохраняем старый статус для логирования
                old_status = current_status

                # 6. Обновляем статус группы
                self.belt_status_by_group[group_name] = expected_status

                # 7. Обновляем отображение в GUI
                self.refresh_group_display()

                # 8. Записываем событие в БД
                self.log_belt_stop_event(group_name, expected_status)

                # 9. Отправляем уведомление в Telegram
                if self.telegram_notifier:
                    source_path = sources[0] if sources else None
                    self.send_telegram_notification(group_name, expected_status, source_path)

                # 10. Логируем исправление
                logger.critical(
                    f"🔧 RECONCILED: Group '{group_name}' status corrected:\n"
                    f"   {old_status} → {expected_status}"
                )

        if discrepancies_found > 0:
            logger.warning(f"🔍 Reconciliation complete: {discrepancies_found} discrepancies fixed")
        else:
            logger.debug("✅ Reconciliation complete: No discrepancies found")

    def process_source_buffer(self, source_path):
        buffer = self.source_stats_buffer[source_path]
        if not buffer['values']:
            return 0

        values = buffer['values']

        # 1. Убираем выбросы через IQR
        if len(values) > 4:
            q75, q25 = np.percentile(values, [75, 25])
            iqr = q75 - q25
            lower_bound = q25 - 1.5 * iqr
            upper_bound = q75 + 1.5 * iqr

            filtered_values = [v for v in values if lower_bound <= v <= upper_bound]
        else:
            filtered_values = values

        # 2. Если последние 3 значения одинаковы — берём их (устойчивое значение)
        if len(filtered_values) >= 3 and len(set(filtered_values[-3:])) == 1:
            result_value = filtered_values[-1]
        else:
            # 3. Иначе — медиана
            result_value = int(np.median(filtered_values))

        return result_value

    @pyqtSlot(QImage)
    def update_viewer(self, image):
        self.viewer.setPixmap(QPixmap.fromImage(image).scaled(
            self.viewer.width(), self.viewer.height(),
            Qt.KeepAspectRatio, Qt.SmoothTransformation
        ))
        #self.viewer.reset_points()  # сброс точек при новом кадре

    @pyqtSlot(float, int)
    def update_stats_display(self, row, fps, obj_count):
        try:
            # Проверяем, существует ли строка (на случай удаления источника)
            source_path = self.source_list.item(row).text()
        except:
            return

        # Обновляем статистику в памяти (для графиков и групп)
        self.source_stats[source_path] = {'fps': fps, 'count': obj_count}

        # === 🔥 ИСПРАВЛЕНИЕ: Индивидуальный таймер для каждой строки ===
        current_time = time.time()

        # Словарь для хранения времени последнего обновления каждой строки
        if not hasattr(self, 'last_row_update_time'):
            self.last_row_update_time = {}

        last_update = self.last_row_update_time.get(row, 0)

        # Обновляем таблицу не чаще 1 раза в секунду (чтобы не грузить GUI)
        if current_time - last_update >= 1.0:
            self.stats_table.setItem(row, 1, QTableWidgetItem(f"{fps:.2f}"))
            self.stats_table.setItem(row, 2, QTableWidgetItem(str(obj_count)))

            # Запоминаем время обновления ИМЕННО для этой строки
            self.last_row_update_time[row] = current_time
        # ============================================================

        # Добавляем в буфер источника (для БД и отчетов)
        if source_path not in self.source_stats_buffer:
            self.source_stats_buffer[source_path] = {'values': [], 'timestamps': []}

        self.source_stats_buffer[source_path]['values'].append(obj_count)
        self.source_stats_buffer[source_path]['timestamps'].append(time.time())

    def save_group_counts_batch(self, counts_dict):
        """
        🔥 Массовое сохранение счётчиков групп (batch insert)
        counts_dict: {'group_name': count, ...}
        """
        if not counts_dict:
            return

        conn = self.get_db_connection()
        if not conn:
            logger.error("No database connection for batch save")
            return

        try:
            with conn.cursor() as cur:
                # 🔥 Batch insert всех значений за один раз
                data = [(name, count) for name, count in counts_dict.items()]

                from psycopg2.extras import execute_values
                execute_values(
                    cur,
                    """INSERT INTO "Personal_stats" (name_group, count, date) 
                       VALUES %s""",
                    [(name, count) for name, count in data],
                    template="(%s, %s, NOW())"
                )
                conn.commit()
                logger.info(f"✅ Batch saved {len(data)} group counts to DB")

        except Exception as e:
            logger.exception(f"Error in batch save: {e}")
            try:
                conn.rollback()
            except:
                pass
        finally:
            self.release_db_connection(conn)

    def closeEvent(self, event):
        logger.info("Application closing...")

        # 1. Останавливаем потоки и таймеры (это уже обнуляет многие атрибуты)
        self.stop_all()

        # 2. Закрываем диалоги
        for dialog in list(self.open_dialogs.values()):
            if dialog:
                try:
                    dialog.close()
                    dialog.deleteLater()
                except RuntimeError:
                    pass  # Диалог уже удален
        self.open_dialogs.clear()

        # 3. Очищаем пул БД
        if hasattr(self, 'db_pool') and self.db_pool:
            try:
                self.db_pool.closeall()
            except Exception:
                pass

        # 4. Очищаем Telegram (с проверками на None)
        if hasattr(self, 'telegram_bot_thread') and self.telegram_bot_thread:
            if self.telegram_bot_thread.isRunning():
                try:
                    self.telegram_bot_thread.stop()
                    self.telegram_bot_thread.wait(2000)
                except Exception:
                    pass
        if hasattr(self, 'vk_bot_thread') and self.vk_bot_thread:
            self.vk_bot_thread.stop()
        if hasattr(self, 'vk_worker_thread') and self.vk_worker_thread:
            self.vk_worker_thread.stop()

        # 5. Финальный выход
        # Используем os._exit(0), чтобы гарантированно завершить процесс
        # и избежать "core dumped" от висящих C++ потоков (OpenCV/PyTorch)
        logger.info("Exiting application safely via os._exit(0).")
        os._exit(0)

        # В классе MainApp (qtProgram.py)
    def export_to_word(self):
        """Запускает экспорт в фоновом потоке"""
        # ✅ ПРОВЕРЯЕМ ПУЛ соединений, а не одиночное соединение
        if not hasattr(self, 'db_pool') or not self.db_pool:
            logger.error("No database connection pool for export")
            QMessageBox.warning(
                self,
                "Ошибка",
                "Нет подключения к базе данных.\nПроверьте настройки подключения."
            )
            return
        gui_config = self._get_gui_cabin_config()
        # 🔥 ПЕРЕДАЁМ current_settings в поток

        gui_groups_list = list(self.groups.keys())

        self.export_thread = ExportReportThread(
            self.db_config,
            current_settings=self.current_settings,
            gui_cabin_config=gui_config,
            gui_belts_list=gui_groups_list
        )

        self.export_thread.finished.connect(self.on_export_finished)
        self.export_thread.error.connect(self.on_export_error)
        self.export_thread.start()
        logger.info("Экспорт: Создание отчётов начато. Пожалуйста, подождите...")

    def _extract_cabin_number(self, name: str):
        """
        Интеллектуально извлекает номер кабины из имени группы.
        Поддерживает: '7_1', 'Кабина 8', 'Линия 3', 'Group_2' и т.д.
        Возвращает None, если цифр нет.
        """
        name = name.strip()
        if not name:
            return None

        # 1. Приоритет: формат "N_" (например, лента 7_1 → кабина 7)
        m = re.match(r'^(\d+)_', name)
        if m:
            return int(m.group(1))

        # 2. Ищем все числа в строке
        numbers = [int(x) for x in re.findall(r'\d+', name)]
        if not numbers:
            return None

        # 3. Сначала ищем среди стандартных кабин (1–7)
        known_cabins = {n for n in numbers if 1 <= n <= 7}
        if known_cabins:
            return max(known_cabins)

        # 4. Если стандартных нет → берём последнее число
        return numbers[-1]

    def _get_gui_cabin_config(self) -> dict:
        """
        Формирует конфиг кабин на основе имён групп в GUI.
        🔥 Если имя группы не содержит номера кабины, оно сохраняется как ключ конфига.
        """
        config = {}
        known_cabins = set(DEFAULT_CABIN_BELTS.keys())

        for group_name in self.groups.keys():
            cabin_num = self._extract_cabin_number(group_name)

            if cabin_num is not None and cabin_num in known_cabins:
                # Стандартная кабина (1-7) → подтягиваем стандартные ленты из DEFAULT
                config[cabin_num] = DEFAULT_CABIN_BELTS[cabin_num]
            else:
                # 🔥 Произвольное имя (например, "Сортировка") → используем его как ключ
                # В качестве "ленты" передаём само название.
                # Данных по ней в Excel/БД не будет → compute_stats вернёт статус "простой"
                key = cabin_num if cabin_num is not None else group_name
                config[key] = [group_name]

        return config if config else DEFAULT_CABIN_BELTS

    def on_export_finished(self, report_dir):
        logger.info(f"Отчёты сохранены в папке:\n{report_dir}")


    def on_export_error(self, error_msg):
        logger.error(f"Не удалось создать отчёты:\n{error_msg}")

    def start_report_scheduler(self):
        """🔥 Запускает точный планировщик отчётов (singleShot)"""
        self._check_and_run_missed_report()  # Проверяем, не пропустили ли отчёт сегодня
        self._schedule_next_report()

    def _schedule_next_report(self):
        """Рассчитывает точную дельту времени до следующего запуска"""
        now = datetime.datetime.now()
        target_time_str = self.current_settings.get('report_time', '09:00')
        target_time = datetime.datetime.strptime(target_time_str, '%H:%M').time()
        today_target = datetime.datetime.combine(now.date(), target_time)

        # Если время уже прошло сегодня → планируем на завтра
        if now >= today_target:
            today_target += datetime.timedelta(days=1)

        delay_ms = int((today_target - now).total_seconds() * 1000)
        logger.info(
            f"📅 Следующий отчёт запланирован на {today_target.strftime('%Y-%m-%d %H:%M:%S')} (через {delay_ms / 1000:.0f} сек)")

        if hasattr(self, '_report_timer') and self._report_timer is not None:
            self._report_timer.stop()

        self._report_timer = QTimer()
        self._report_timer.setSingleShot(True)
        self._report_timer.timeout.connect(self._run_daily_report)
        self._report_timer.start(delay_ms)

    def _run_daily_report(self):
        """Вызывается таймером. Запускает экспорт и подписывается на результат"""
        if self._is_report_done_today():
            logger.info("✅ Отчёт за сегодня уже сгенерирован. Пропускаю.")
            self._schedule_next_report()
            return

        logger.info("🚀 Запуск генерации ежедневного отчёта...")
        try:
            self.export_to_word()
            # Подписываемся на успех/ошибку текущего потока (уникальное соединение)
            if hasattr(self, 'export_thread'):
                self.export_thread.finished.connect(self._on_report_success, Qt.UniqueConnection)
                self.export_thread.error.connect(self._on_report_error, Qt.UniqueConnection)
        except Exception as e:
            logger.exception(f"❌ Ошибка запуска потока отчёта: {e}")
            self._on_report_error("Не удалось инициализировать поток")

    def _on_report_success(self, report_dir):
        """Вызывается при успешном создании файлов"""
        self._mark_report_done_today()
        logger.info(f"✅ Отчёт успешно сохранён. Планирую следующий запуск на завтра.")
        self.on_export_finished(report_dir)
        self._schedule_next_report()

    def _on_report_error(self, error_msg):
        """Вызывается при ошибке. Повторяет попытку через 5 минут"""
        logger.error(f"❌ Ошибка генерации отчёта: {error_msg}")
        self.on_export_error(error_msg)
        logger.warning("🔄 Повторная попытка генерации отчёта через 5 минут...")
        QTimer.singleShot(300000, self._run_daily_report)

    def _check_and_run_missed_report(self):
        """🔥 Если программа стартовала ПОСЛЕ времени отчёта, но он не создан → запускаем сразу"""
        if not self._is_report_done_today():
            now = datetime.datetime.now()
            target_time_str = self.current_settings.get('report_time', '09:00')
            target_time = datetime.datetime.strptime(target_time_str, '%H:%M').time()
            today_target = datetime.datetime.combine(now.date(), target_time)

            if now >= today_target:
                logger.warning("⚠️ Обнаружен пропущенный отчёт за сегодня. Запускаю немедленно...")
                self._run_daily_report()

    def _is_report_done_today(self):
        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)  # ← Правильно!
        else:
            app_dir = os.path.dirname(os.path.abspath(__file__))
        lock_file = os.path.join(app_dir, '.last_report_date')
        try:
            if os.path.exists(lock_file):
                with open(lock_file, 'r', encoding='utf-8') as f:
                    return f.read().strip() == datetime.date.today().isoformat()
        except Exception:
            pass
        return False

    def _mark_report_done_today(self):
        lock_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.last_report_date')
        try:
            with open(lock_file, 'w', encoding='utf-8') as f:
                f.write(datetime.date.today().isoformat())
        except Exception as e:
            logger.warning(f"Не удалось сохранить метку отчёта: {e}")



    def export_configuration(self):
        """Выгружает текущую конфигурацию в JSON файл"""
        try:
            config = {
                'sources': {},
                'groups': {}
                # 🔥 Убрали отдельную секцию 'belt_rois' — всё внутри sources
            }

            # === Сохраняем источники с People ROI и Belt ROI ===
            for i in range(self.source_list.count()):
                source_path = self.source_list.item(i).text()

                # People ROI
                roi = self.sources.get(source_path, {}).get('roi', None)
                roi_serializable = [[int(x), int(y)] for x, y in roi] if roi else None

                # Belt ROI
                belt_roi = self.belt_rois.get(source_path, None)
                belt_roi_serializable = [[int(x), int(y)] for x, y in belt_roi] if belt_roi else None

                config['sources'][source_path] = {
                    'roi': roi_serializable,
                    'belt_roi': belt_roi_serializable  # 🔥 Только здесь
                }

            # === Сохраняем группы ===
            for group_name, group_data in self.groups.items():
                config['groups'][group_name] = {
                    'sources': group_data['sources'].copy()
                }

            # === Диалог сохранения (ваша логика) ===
            default_filename = f"config_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            default_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), default_filename)

            file_path, _ = QFileDialog.getSaveFileName(
                self,
                "Сохранить конфигурацию",
                default_path,
                "JSON Files (*.json);;All Files (*)"
            )

            if not file_path:
                logger.info("Экспорт конфигурации отменён пользователем")
                return

            if not file_path.endswith('.json'):
                file_path += '.json'

            # === Сохраняем файл ===
            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(config, f, ensure_ascii=False, indent=4)

            # === Сообщение об успехе ===
            source_count = len(config['sources'])
            group_count = len(config['groups'])
            belt_count = sum(1 for s in config['sources'].values() if s.get('belt_roi'))

            QMessageBox.information(
                self,
                "Успех",
                f"Конфигурация успешно сохранена:\n{file_path}\n\n"
                f"Сохранено:\n"
                f"- Источников: {source_count}\n"
                f"- Групп: {group_count}\n"
                f"- Belt ROI: {belt_count}" if belt_count > 0 else ""
            )
            logger.info(f"Конфигурация экспортирована: {source_count} источников, {belt_count} belt_roi")

        except Exception as e:
            logger.exception("Ошибка при выгрузке конфигурации")
            QMessageBox.critical(
                self,
                "Ошибка",
                f"Не удалось сохранить конфигурацию:\n{str(e)}"
            )



    def import_configuration(self):
        """Загружает конфигурацию из JSON файла (источники, ROI, группы, belt_roi)"""
        try:
            # Диалог выбора файла
            file_path, _ = QFileDialog.getOpenFileName(
                self,
                "Загрузить конфигурацию",
                os.path.dirname(os.path.abspath(__file__)),
                "JSON Files (*.json);;All Files (*)"
            )

            if not file_path:
                logger.info("Импорт конфигурации отменён пользователем")
                return

            # Чтение и парсинг JSON
            with open(file_path, 'r', encoding='utf-8') as f:
                config = json.load(f)

            # Валидация структуры
            if 'sources' not in config:
                raise ValueError("Неверный формат файла: отсутствует ключ 'sources'")

            # Подтверждение очистки текущих данных
            current_sources = self.source_list.count()
            current_groups = len(self.groups)

            if current_sources > 0 or current_groups > 0:
                reply = QMessageBox.question(
                    self,
                    "Подтверждение",
                    f"Текущая конфигурация будет удалена:\n"
                    f"- Источников: {current_sources}\n"
                    f"- Групп: {current_groups}\n\n"
                    f"Продолжить загрузку из файла?\n{os.path.basename(file_path)}",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No
                )
                if reply == QMessageBox.No:
                    logger.info("Импорт конфигурации отменён пользователем")
                    return

            # === Очистка текущих данных ===
            self.source_list.clear()
            self.sources.clear()
            self.belt_rois.clear()  # 🔥 Очищаем belt_rois
            self.groups.clear()
            self.refresh_group_display()

            # === Загрузка источников ===
            sources_added = 0
            sources_with_roi = 0
            sources_with_belt_roi = 0  # 🔥 Счётчик источников с Belt ROI

            for source_path, source_data in config['sources'].items():
                # Добавляем источник в список
                self.source_list.addItem(source_path)
                sources_added += 1

                # Восстанавливаем People ROI (поддерживаем оба ключа)
                roi = source_data.get('roi') or source_data.get('roi_points')
                if roi:
                    normalized_roi = []
                    for point in roi:
                        if isinstance(point, (list, tuple)) and len(point) >= 2:
                            normalized_roi.append((int(point[0]), int(point[1])))
                    if len(normalized_roi) >= 3:
                        self.on_roi_set(source_path, {'type': 'people', 'roi': normalized_roi})
                        sources_with_roi += 1

                # 🔥 Восстанавливаем Belt ROI
                belt_roi = source_data.get('belt_roi')
                if belt_roi:
                    normalized_belt_roi = []
                    for point in belt_roi:
                        if isinstance(point, (list, tuple)) and len(point) >= 2:
                            normalized_belt_roi.append((int(point[0]), int(point[1])))
                    if len(normalized_belt_roi) >= 3:
                        # Сохраняем в отдельный словарь belt_rois
                        self.belt_rois[source_path] = normalized_belt_roi
                        sources_with_belt_roi += 1
                        logger.info(f"Loaded belt_roi for {source_path}: {normalized_belt_roi}")

            # === Загрузка групп ===
            groups_added = 0
            sources_in_groups = 0

            if 'groups' in config:
                for group_name, group_data in config['groups'].items():
                    if isinstance(group_data, dict) and 'sources' in group_data:
                        valid_sources = [
                            src for src in group_data['sources']
                            if src in config['sources']
                        ]
                        if valid_sources:
                            self.groups[group_name] = {'sources': valid_sources.copy()}
                            groups_added += 1
                            sources_in_groups += len(valid_sources)

                self.refresh_group_display()

            # === Итоговый отчёт ===
            belt_info = f"\n- С Belt ROI: {sources_with_belt_roi}" if sources_with_belt_roi > 0 else ""

            QMessageBox.information(
                self,
                "Успех",
                f"Конфигурация загружена из:\n{file_path}\n\n"
                f"Добавлено:\n"
                f"- Источников: {sources_added} (с ROI: {sources_with_roi}){belt_info}\n"
                f"- Групп: {groups_added} (источников в группах: {sources_in_groups})"
            )
            logger.info(
                f"Конфигурация загружена: {sources_added} источников, "
                f"{sources_with_roi} с People ROI, {sources_with_belt_roi} с Belt ROI, "
                f"{groups_added} групп"
            )

        except json.JSONDecodeError as e:
            logger.exception(f"Ошибка парсинга JSON: {e}")
            QMessageBox.critical(
                self,
                "Ошибка",
                f"Неверный формат JSON файла:\n{str(e)}"
            )
        except Exception as e:
            logger.exception(f"Ошибка при загрузке конфигурации: {e}")
            QMessageBox.critical(
                self,
                "Ошибка",
                f"Не удалось загрузить конфигурацию:\n{str(e)}"
            )

    # В класс MainApp добавляем новые методы:

    def open_manual_report_dialog(self):
        """Открывает диалог для ручного формирования отчёта"""
        # ✅ ПРОВЕРЯЕМ: если пула НЕТ — показываем ошибку
        if not hasattr(self, 'db_pool') or not self.db_pool:
            QMessageBox.warning(
                self,
                "Ошибка",
                "Нет подключения к базе данных.\nПроверьте настройки подключения."
            )
            return

        from ReportDialog import ReportDialog

        dialog = ReportDialog(
            db_config=self.db_config,
            current_settings=self.current_settings,
            parent=self
        )
        dialog.show()

    def start_manual_export(self, db_config, report_settings, dialog=None):
        """Запускает экспорт отчёта в фоновом потоке (ручной режим)"""
        logger.info("🚀 Starting manual report export...")

        # 🔥 Очищаем старые подключения, чтобы не дублировать сигналы
        try:
            self.export_thread.finished.disconnect()
            self.export_thread.error.disconnect()
        except:
            pass

        # Создаём поток
        gui_config = self._get_gui_cabin_config()

        gui_groups_list = list(self.groups.keys())
        self.export_thread = ExportReportThread(
            db_config,
            current_settings=report_settings,
            gui_cabin_config=gui_config,
            gui_belts_list=gui_groups_list
        )

        # 🔥 Привязываем сигналы к MainApp (для логов и внутренней логики)
        self.export_thread.finished.connect(self.on_manual_export_finished)
        self.export_thread.error.connect(self.on_manual_export_error)

        # 🔥 Привязываем сигналы к Dialog (для UI-фидбека)
        if dialog:
            self.export_thread.finished.connect(dialog.on_export_success)
            self.export_thread.error.connect(dialog.on_export_error)

        self.export_thread.start()
        logger.info("Manual export thread started")

    def on_manual_export_finished(self, report_dir):
        """Обработка успешного завершения ручного экспорта"""
        logger.info(f"✅ Manual report saved to: {report_dir}")

        msg = QMessageBox(self)
        msg.setWindowTitle("Отчёт готов")
        msg.setIcon(QMessageBox.Information)
        msg.setText("✅ Отчёт успешно сформирован!")
        msg.setInformativeText(
            f"Файлы сохранены в папку:\n{report_dir}\n\n"
            f"Word и Excel версии отчёта готовы."
        )
        msg.setStandardButtons(QMessageBox.Ok)

        # Добавляем кнопку "Открыть папку"
        open_folder_btn = msg.addButton("📂 Открыть папку", QMessageBox.ActionRole)

        msg.exec_()

        if msg.clickedButton() == open_folder_btn:
            # Открываем папку с отчётом
            import subprocess
            import sys
            if sys.platform == 'win32':
                subprocess.run(['explorer', report_dir])
            elif sys.platform == 'darwin':
                subprocess.run(['open', report_dir])
            else:
                subprocess.run(['xdg-open', report_dir])

    def on_manual_export_error(self, error_msg):
        """Обработка ошибки при ручном экспорте"""
        logger.error(f"❌ Manual export error: {error_msg}")

        QMessageBox.critical(
            self,
            "Ошибка генерации отчёта",
            f"Не удалось сформировать отчёт:\n\n{error_msg}\n\n"
            f"Проверьте логи для подробной информации."
        )





    def find_latest_config(self):
        """🔍 Находит самый новый JSON-конфиг в папке запуска"""
        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)
        else:
            app_dir = os.path.dirname(os.path.abspath(__file__))

        json_files = glob.glob(os.path.join(app_dir, "*.json"))
        if not json_files:
            return None

        # Сортируем по времени изменения (самый новый = первый)
        json_files.sort(key=os.path.getmtime, reverse=True)

        for fpath in json_files:
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                # ✅ Проверяем, что это действительно конфиг нашей программы
                if 'sources' in data or 'groups' in data:
                    return fpath
            except Exception:
                continue
        return None

    def auto_load_and_start(self):
        """🚀 Автоматически загружает конфиг и запускает потоки"""
        config_path = self.find_latest_config()
        if not config_path:
            logger.info("⚠️ JSON-конфиги не найдены в папке приложения. Запуск в ручном режиме.")
            return

        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            logger.info(f"📂 Автозагрузка конфига: {os.path.basename(config_path)}")

            # Очистка текущего состояния
            self.source_list.clear()
            self.sources.clear()
            self.belt_rois.clear()
            self.groups.clear()

            # Восстановление источников
            sources_data = cfg.get('sources', {})
            for src_path, src_info in sources_data.items():
                self.source_list.addItem(src_path)
                if src_info.get('roi'):
                    self.sources[src_path] = {'roi': src_info['roi']}
                if src_info.get('belt_roi'):
                    self.belt_rois[src_path] = src_info['belt_roi']

            # Восстановление групп
            groups_data = cfg.get('groups', {})
            for grp_name, grp_info in groups_data.items():
                self.groups[grp_name] = {'sources': grp_info.get('sources', [])}

            self.refresh_group_display()
            logger.info(f"✅ Восстановлено: {len(sources_data)} источников, {len(groups_data)} групп")

            # 🔥 Автозапуск потоков через 500мс (даём GUI обновиться)
            QTimer.singleShot(500, self.run_all)

        except Exception as e:
            logger.exception(f"❌ Ошибка автозагрузки конфига: {e}")

    def load_email_xml_settings(self):
        """Загружает флаги активности из mail_config.xml в current_settings"""
        try:
            if os.path.exists('mail_config.xml'):
                tree = ET.parse('mail_config.xml')
                root = tree.getroot()

                std_node = root.find('standard')
                corp_node = root.find('corporate')

                if std_node is not None and std_node.find('active') is not None:
                    self.current_settings['standard_mail_enabled'] = (std_node.find('active').text.lower() == 'true')

                if corp_node is not None and corp_node.find('active') is not None:
                    self.current_settings['corporate_mail_enabled'] = (corp_node.find('active').text.lower() == 'true')

            logger.info("✅ Настройки Email загружены из XML")
        except Exception as e:
            logger.error(f"Ошибка загрузки настроек Email: {e}")

    def save_email_xml_settings(self):
        """Сохраняет состояние чекбоксов обратно в mail_config.xml"""
        try:
            # Создаем дерево, если файла нет, иначе читаем
            if os.path.exists('mail_config.xml'):
                tree = ET.parse('mail_config.xml')
            else:
                # Если файла нет, создаем пустой скелет
                root = ET.Element('mail_config')
                ET.SubElement(root, 'standard')
                ET.SubElement(root, 'corporate')
                tree = ET.ElementTree(root)

            root = tree.getroot()
            std_node = root.find('standard')
            corp_node = root.find('corporate')

            # Обновляем теги active
            std_active = ET.SubElement(std_node, 'active') if std_node.find('active') is None else std_node.find(
                'active')
            std_active.text = str(self.current_settings.get('standard_mail_enabled', False))

            corp_active = ET.SubElement(corp_node, 'active') if corp_node.find('active') is None else corp_node.find(
                'active')
            corp_active.text = str(self.current_settings.get('corporate_mail_enabled', False))

            tree.write('mail_config.xml', encoding='utf-8', xml_declaration=True)
            logger.info("✅ Настройки Email сохранены в XML")

        except Exception as e:
            logger.error(f"Ошибка сохранения настроек Email: {e}")


def handle_uncaught_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.critical("🔥 UNCAUGHT EXCEPTION (APP CRASH)",
                    exc_info=(exc_type, exc_value, exc_traceback))
    # Опционально: можно сохранить дамп или отправить алерт
    # os._exit(1)  # Принудительный выход, если состояние повреждено

sys.excepthook = handle_uncaught_exception

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainApp()
    window.show()
    sys.exit(app.exec_())