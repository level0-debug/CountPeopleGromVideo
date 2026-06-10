from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtGui import QImage
import cv2
import numpy as np
from ultralytics import YOLO
from logger import logger
import time
from collections import deque  # 🔥 Добавляем

class DetectionViewThread(QThread):
    change_pixmap = pyqtSignal(QImage)
    # belt_stop_warning = pyqtSignal(str, str)  # 🔥 (source_path, status)

    def __init__(self, source_path, model_path, threshold, resolution,
                 initial_roi=None, label_size=(820, 640), show_confidence=False):
        super().__init__()
        self.source_path = source_path
        self.model_path = model_path
        self.threshold = threshold
        self.resolution = resolution
        self.initial_roi = np.array(initial_roi, dtype=np.int32) if initial_roi else None
        self.roi = self.initial_roi.copy() if self.initial_roi is not None else None
        self.label_size = label_size
        self.show_confidence = show_confidence
        self.running = False
        self.model = None

        self.belt_roi = None

        # 🔥 Для детекции остановки ленты (скользящее окно)
        # self.belt_stop_threshold = 300  # Будет перезаписано из MainApp
        # self.motion_window = deque(maxlen=300)
        # self.lost_signal_consecutive = 0
        self.lost_signal_notified = False
        # self.prev_belt_frame = None
        # self.belt_status = 'working'
        self.belt_motion_threshold = 500
        self.last_belt_check_time = time.time()
        self.belt_check_interval = 1.0  # 1 раз в секунду

        # Пороги (жестко в коде)
        self.threshold_working_to_stopped = 0.30
        self.threshold_stopped_to_working = 0.70

    def run(self):
        self.running = True
        model = YOLO(self.model_path, task='detect')
        cap = cv2.VideoCapture(self.source_path)

        if self.resolution:
            w, h = map(int, self.resolution.split('x'))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)

        last_gui_update_time = time.time()

        while self.running:
            ret, frame = cap.read()
            if not ret:
                if self.source_path.endswith(('.mp4', '.avi', '.mkv')):
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                else:
                    time.sleep(0.5)
                continue

            # 🔥 Обработка кадра с детекцией
            frame = self.process_frame(frame, model)

            # 🔥 Проверка движения ленты (если задан belt_roi)
            # self.check_belt_motion(frame)

            # Отправка в GUI (не чаще 10 FPS)
            current_time = time.time()
            if current_time - last_gui_update_time >= 0.1:
                rgb_image = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                h, w, ch = rgb_image.shape
                bytes_per_line = ch * w
                qt_image = QImage(rgb_image.data, w, h, bytes_per_line, QImage.Format_RGB888)
                self.change_pixmap.emit(qt_image)
                last_gui_update_time = current_time

        cap.release()

    def process_frame(self, frame, model):
        """Обработка кадра с детекцией объектов"""
        if frame is None:
            return frame

        if self.resolution:
            w, h = map(int, self.resolution.split('x'))
            frame = cv2.resize(frame, (w, h))

        results = model(frame, verbose=False)
        detections = results[0].boxes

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

        # 🔥 Рисуем People ROI (синий)
        if self.roi is not None:
            cv2.polylines(frame, [self.roi], isClosed=True, color=(255, 0, 0), thickness=2)

        # 🔥 Рисуем Belt ROI (зелёный)
        if self.belt_roi is not None:
            cv2.polylines(frame, [self.belt_roi], isClosed=True, color=(0, 255, 0), thickness=2)
            cv2.putText(frame, "BELT", (self.belt_roi[0][0], self.belt_roi[0][1] - 10),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)

        return frame

    # def check_belt_motion(self, frame):
    #     """Проверяет движение в зоне ленты с использованием скользящего окна"""
    #     if self.belt_roi is None:
    #         return True
    #
    #     current_time = time.time()
    #
    #     if current_time - self.last_belt_check_time < self.belt_check_interval:
    #         return self.belt_status == 'working'
    #
    #     self.last_belt_check_time = current_time
    #
    #     # === 1. Проверка валидности кадра ===
    #     if frame is None or frame.size == 0:
    #         self.lost_signal_consecutive += 1
    #         self.motion_window.append(0)
    #
    #         if (self.lost_signal_consecutive > self.belt_stop_threshold * 0.5 and
    #                 not self.lost_signal_notified):
    #             logger.warning(f"⚠️ ПОТЕРЯ СИГНАЛА > 50%: {self.source_path}")
    #             # self.belt_stop_warning.emit(self.source_path, 'signal_lost')
    #             self.lost_signal_notified = True
    #         return False
    #
    #     self.lost_signal_consecutive = 0
    #     self.lost_signal_notified = False
    #
    #     # === 2. Выделение зоны ленты ===
    #     belt_mask = np.zeros(frame.shape[:2], dtype=np.uint8)
    #     cv2.fillPoly(belt_mask, [self.belt_roi], 255)
    #     belt_region = cv2.bitwise_and(frame, frame, mask=belt_mask)
    #     gray = cv2.cvtColor(belt_region, cv2.COLOR_BGR2GRAY)
    #     gray = cv2.GaussianBlur(gray, (21, 21), 0)
    #
    #     # === 3. Сравнение с предыдущим кадром ===
    #     if self.prev_belt_frame is None:
    #         self.prev_belt_frame = gray
    #         self.motion_window.append(1)
    #         return True
    #
    #     frame_delta = cv2.absdiff(self.prev_belt_frame, gray)
    #     thresh = cv2.threshold(frame_delta, 25, 255, cv2.THRESH_BINARY)[1]
    #     thresh = cv2.dilate(thresh, None, iterations=2)
    #     motion_pixels = cv2.countNonZero(thresh)
    #
    #     self.prev_belt_frame = gray
    #     motion_detected = motion_pixels > self.belt_motion_threshold
    #
    #     # === 4. Добавляем в скользящее окно ===
    #     self.motion_window.append(1 if motion_detected else 0)
    #
    #     # === 5. Расчёт процента движений ===
    #     if len(self.motion_window) < self.belt_stop_threshold:
    #         return motion_detected
    #
    #     motion_percent = sum(self.motion_window) / len(self.motion_window)
    #
    #     # === 6. Принятие решения с гистерезисом ===
    #     if self.belt_status == 'working':
    #         if motion_percent < self.threshold_working_to_stopped:
    #             self.belt_status = 'stopped'
    #             logger.warning(f"⚠️ ЛЕНТА ОСТАНОВЛЕНА: {self.source_path} "
    #                            f"(движений: {motion_percent:.1%})")
    #             # self.belt_stop_warning.emit(self.source_path, 'stopped')
    #
    #     elif self.belt_status == 'stopped':
    #         if motion_percent > self.threshold_stopped_to_working:
    #             self.belt_status = 'working'
    #             logger.info(f"✅ ЛЕНТА ЗАРАБОТАЛА: {self.source_path} "
    #                         f"(движений: {motion_percent:.1%})")
    #             # self.belt_stop_warning.emit(self.source_path, 'working')
    #
    #     return motion_detected

    def update_label_size(self, new_label_size):
        """Обновляет label_size и перемасштабирует ROI"""
        old_label_size = self.label_size
        if old_label_size == new_label_size:
            return

        if self.initial_roi:
            w, h = map(int, self.resolution.split('x'))
            new_scaled_roi = self.scale_roi_to_frame(self.initial_roi, new_label_size, (w, h))
            self.roi = np.array(new_scaled_roi, dtype=np.int32)
            self.label_size = new_label_size

    def scale_roi_to_frame(self, roi, label_size, frame_size):
        """Масштабирует ROI из координат QLabel в координаты кадра"""
        scaled_roi = []
        for x, y in roi:
            new_x = int(x * frame_size[0] / label_size[0])
            new_y = int(y * frame_size[1] / label_size[1])
            scaled_roi.append([new_x, new_y])
        return np.array(scaled_roi, dtype=np.int32)

    def set_roi(self, roi):
        """Устанавливает People ROI"""
        self.roi = np.array(roi, dtype=np.int32)
        self.initial_roi = roi

    def clear_roi(self):
        """Очищает People ROI"""
        self.roi = None
        self.initial_roi = None

    #🔥 Методы для Belt ROI
    def set_belt_roi(self, belt_roi):
        """Устанавливает ROI для конвейерной ленты"""
        self.belt_roi = np.array(belt_roi, dtype=np.int32)
        # 🔥 Сбрасываем окно и статус
        self.motion_window.clear()
        self.prev_belt_frame = None
        self.belt_status = 'working'
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False
        logger.info(f"Belt ROI set: {self.belt_roi}")

    def clear_belt_roi(self):
        """Очищает ROI для конвейерной ленты"""
        self.belt_roi = None
        self.motion_window.clear()
        self.prev_belt_frame = None
        self.belt_status = 'working'
        self.lost_signal_consecutive = 0
        self.lost_signal_notified = False
        logger.info("Belt ROI cleared")

    def stop(self):
        self.running = False
        self.wait()