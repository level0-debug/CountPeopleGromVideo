from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtGui import QImage
import cv2
import numpy as np
from ultralytics import YOLO
from logger import logger
import time


class DetectionViewThread(QThread):
    change_pixmap = pyqtSignal(QImage)

    # ❌ НЕ НУЖЕН: belt_stop_warning = pyqtSignal(str, str)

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

        # ✅ Belt ROI (только для визуализации)
        self.belt_roi = None
        # ❌ УДАЛИТЬ: Все атрибуты детекции движения (motion_window, belt_status, и т.д.)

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

            # ❌ УДАЛИТЬ: self.check_belt_motion(frame)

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

    # ❌ УДАЛИТЬ: Весь метод check_belt_motion()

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
        for point in roi:
            if hasattr(point, 'x'):  # QPoint
                x, y = point.x(), point.y()
            else:  # tuple/list
                x, y = point[0], point[1]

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

    # ✅ Методы для Belt ROI (только установка/очистка, БЕЗ детекции)
    def set_belt_roi(self, belt_roi):
        """Устанавливает ROI для конвейерной ленты"""
        self.belt_roi = np.array(belt_roi, dtype=np.int32)
        logger.info(f"Belt ROI set: {self.belt_roi}")
        # ❌ УДАЛИТЬ: self.motion_window.clear()
        # ❌ УДАЛИТЬ: self.prev_belt_frame = None
        # ❌ УДАЛИТЬ: self.belt_status = 'working'

    def clear_belt_roi(self):
        """Очищает ROI для конвейерной ленты"""
        self.belt_roi = None
        logger.info("Belt ROI cleared")


    def stop(self):
        self.running = False
        self.wait()