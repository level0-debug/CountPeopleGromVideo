from PyQt5.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QRadioButton, QCheckBox
from PyQt5.QtCore import Qt, QPoint, pyqtSignal, QThread
from PyQt5.QtGui import QPainter, QPen, QPolygon, QImage, QPixmap
from DetectionViewThread import DetectionViewThread
from ImageLabel import ImageLabel
import cv2
import numpy as np
from logger import logger


class SourceViewDialog(QDialog):
    roi_set = pyqtSignal(object)

    def __init__(self, source_path, initial_roi=None, initial_belt_roi=None,
                 model_path=None, threshold=0.5, resolution="820x640",
                 show_confidence=False, parent=None, external_thread=None):
        super().__init__(parent)
        w, h = map(int, resolution.split('x'))
        self.setFixedSize(w + 20, h + 100)
        self.setWindowTitle("Просмотр источника видео")
        self.source_path = source_path
        self.roi = initial_roi
        self.belt_roi = initial_belt_roi
        self.model_path = model_path
        self.threshold = threshold
        self.resolution = resolution
        self.show_confidence = show_confidence
        self.view_thread = None
        self.external_thread = external_thread
        self.setWindowFlags(Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)

        self.roi_mode = 'people'

        self.roi_editing_mode = True  # 🔥 По умолчанию режим редактирования
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout()

        self.image_label = ImageLabel()
        w, h = map(int, self.resolution.split('x'))
        self.image_label.setMinimumSize(w, h)
        self.image_label.setMaximumSize(w, h)
        layout.addWidget(self.image_label)

        self.image_label.size_changed.connect(self.on_label_resized)

        # Легенда
        legend_layout = QHBoxLayout()
        self.people_legend = QLabel("🔵 Люди (ROI)")
        self.belt_legend = QLabel("🟢 Лента")
        self.people_legend.setStyleSheet(
            "color: blue; font-weight: bold; background-color: #E3F2FD; padding: 5px; border-radius: 3px;")
        self.belt_legend.setStyleSheet("color: gray; font-weight: normal;")
        legend_layout.addWidget(self.people_legend)
        legend_layout.addWidget(self.belt_legend)
        legend_layout.addStretch()
        layout.addLayout(legend_layout)

        # Переключатель режимов
        mode_layout = QHBoxLayout()
        mode_label = QLabel("Режим: ")
        self.people_radio = QRadioButton("Люди")
        self.belt_radio = QRadioButton("Лента")
        self.people_radio.setChecked(True)
        self.people_radio.toggled.connect(lambda checked: self.set_roi_mode('people') if checked else None)
        self.belt_radio.toggled.connect(lambda checked: self.set_roi_mode('belt') if checked else None)

        mode_layout.addWidget(mode_label)
        mode_layout.addWidget(self.people_radio)
        mode_layout.addWidget(self.belt_radio)
        mode_layout.addStretch()
        layout.addLayout(mode_layout)

        # Кнопки управления
        btn_layout = QHBoxLayout()
        self.set_roi_btn = QPushButton("Установить область")
        self.clear_roi_btn = QPushButton("Очистить область")
        self.cancel_btn = QPushButton("Отмена")

        btn_layout.addWidget(self.set_roi_btn)
        btn_layout.addWidget(self.clear_roi_btn)
        btn_layout.addWidget(self.cancel_btn)

        layout.addLayout(btn_layout)
        self.setLayout(layout)

        self.set_roi_btn.clicked.connect(self.set_roi)
        self.clear_roi_btn.clicked.connect(self.clear_roi)
        self.cancel_btn.clicked.connect(self.reject)

        self.start_detection_thread()

        # 🔥 Загружаем точки для текущего режима И устанавливаем roi_editing_mode
        if self.roi_mode == 'people' and self.roi:
            self.image_label.point_color = Qt.blue
            self.image_label.points = self._scale_roi_to_label(self.roi)
            self.image_label.roi_editing_mode = False  # 🔥 Подтверждённый режим
            self.roi_editing_mode = False
        elif self.roi_mode == 'belt' and self.belt_roi:
            self.image_label.point_color = Qt.green
            self.image_label.points = self._scale_roi_to_label(self.belt_roi)
            self.image_label.roi_editing_mode = False  # 🔥 Подтверждённый режим
            self.roi_editing_mode = False
        else:
            self.image_label.roi_editing_mode = True  # 🔥 Режим редактирования
            self.roi_editing_mode = True

        self.image_label.point_color = Qt.blue
        self.image_label.update()  # 🔥 Важно: обновить отображение

    def set_roi_mode(self, mode):
        if self.roi_mode == mode:
            return

        self.roi_mode = mode
        self.update_legend_display()

        if mode == 'people':
            self.image_label.point_color = Qt.blue
        elif mode == 'belt':
            self.image_label.point_color = Qt.green

        self.image_label.reset_points()

        # 🔥 ВАЖНО: Устанавливаем roi_editing_mode в зависимости от наличия ROI
        if mode == 'people' and self.roi:
            self.image_label.points = self._scale_roi_to_label(self.roi)
            self.roi_editing_mode = False
            self.image_label.roi_editing_mode = False
        elif mode == 'belt' and self.belt_roi:
            self.image_label.points = self._scale_roi_to_label(self.belt_roi)
            self.roi_editing_mode = False
            self.image_label.roi_editing_mode = False
        else:
            # 🔥 Нет сохранённого ROI → режим редактирования
            self.roi_editing_mode = True
            self.image_label.roi_editing_mode = True

        self.image_label.update()  # 🔥 Важно: обновить отображение
        logger.info(f"ROI mode switched to: {mode}, editing_mode={self.roi_editing_mode}")

    def update_legend_display(self):
        if self.roi_mode == 'people':
            self.people_legend.setStyleSheet(
                "color: blue; font-weight: bold; background-color: #E3F2FD; padding: 5px; border-radius: 3px;")
            self.belt_legend.setStyleSheet("color: gray; font-weight: normal;")
        else:
            self.people_legend.setStyleSheet("color: gray; font-weight: normal;")
            self.belt_legend.setStyleSheet(
                "color: green; font-weight: bold; background-color: #E8F5E9; padding: 5px; border-radius: 3px;")

    def on_label_resized(self):
        if self.external_thread:
            new_label_size = (self.image_label.width(), self.image_label.height())
            self.external_thread.update_label_size(new_label_size)
        if self.roi_mode == 'people' and self.roi:
            self.image_label.points = self._scale_roi_to_label(self.roi)
        elif self.roi_mode == 'belt' and self.belt_roi:
            self.image_label.points = self._scale_roi_to_label(self.belt_roi)

        self.image_label.update()

    def start_detection_thread(self):
        """🔥 Подключается к внешнему VideoThread ИЛИ создаёт локальный"""

        if self.external_thread and self.external_thread.isRunning():
            # ✅ РЕЖИМ 1: Подключаемся к внешнему потоку
            logger.info(f"🔗 Connecting to external VideoThread for {self.source_path}")

            try:
                self.external_thread.frame_for_preview.connect(
                    self.update_image,
                    Qt.QueuedConnection
                )
                logger.info(f"✅ Connected to external thread for {self.source_path}")

                if self.belt_roi:
                    label_size = (self.image_label.width(), self.image_label.height())
                    w, h = map(int, self.resolution.split('x'))
                    scaled_roi = self.external_thread.scale_roi_to_frame(self.belt_roi, label_size, (w, h))
                    # self.external_thread.set_belt_roi(scaled_roi)
                    self.external_thread.belt_roi = np.array(scaled_roi, dtype=np.int32)

            except Exception as e:
                logger.exception(f"❌ Error connecting to external thread: {e}")
                self._create_local_thread()
        else:
            # ✅ РЕЖИМ 2: Создаём локальный поток
            logger.info(f"🆕 Creating local DetectionViewThread for {self.source_path}")
            self._create_local_thread()

    def _create_local_thread(self):
        """Создаёт локальный DetectionViewThread"""
        label_size = (self.image_label.width(), self.image_label.height())
        self.view_thread = DetectionViewThread(
            source_path=self.source_path,
            model_path=self.model_path,
            threshold=self.threshold,
            resolution=self.resolution,
            initial_roi=self.roi,
            label_size=label_size,
            show_confidence=self.show_confidence
        )
        self.view_thread.change_pixmap.connect(self.update_image)

        if self.belt_roi:
            label_size = (self.image_label.width(), self.image_label.height())
            w, h = map(int, self.resolution.split('x'))
            scaled_roi = self.view_thread.scale_roi_to_frame(self.belt_roi, label_size, (w, h))
            self.view_thread.set_belt_roi(scaled_roi)

        self.view_thread.start()
        logger.info(f"✅ Local thread started for {self.source_path}")



    def update_image(self, image):
        self.image_label.setPixmap(QPixmap.fromImage(image).scaled(
            self.image_label.width(), self.image_label.height(),
            Qt.KeepAspectRatio, Qt.SmoothTransformation
        ))

    def load_roi_points(self, mode='people'):
        self.image_label.reset_points()

        if mode == 'people' and self.roi:
            self.image_label.point_color = Qt.blue
            for x, y in self.roi:
                point = QPoint(x, y)
                self.image_label.points.append(point)
            # 🔥 Загруженные точки считаем подтверждёнными
            self.roi_editing_mode = False
            self.image_label.roi_editing_mode = False
        elif mode == 'belt' and self.belt_roi:
            self.image_label.point_color = Qt.green
            for x, y in self.belt_roi:
                point = QPoint(x, y)
                self.image_label.points.append(point)
            # 🔥 Загруженные точки считаем подтверждёнными
            self.roi_editing_mode = False
            self.image_label.roi_editing_mode = False
        else:
            # 🔥 Нет сохранённых точек - режим редактирования
            self.roi_editing_mode = True
            self.image_label.roi_editing_mode = True

        self.image_label.update()  # 🔥 Важно: обновить отображение

    def set_roi(self):
        points = self.image_label.get_roi_points()
        if len(points) >= 3:
            if self.roi_mode == 'people':
                self.roi = points
                logger.info(f"People ROI set: {self.roi}")

                if self.external_thread:
                    label_size = (self.image_label.width(), self.image_label.height())
                    w, h = map(int, self.resolution.split('x'))
                    scaled_roi = self.external_thread.scale_roi_to_frame(self.roi, label_size, (w, h))
                    self.external_thread.roi = np.array(scaled_roi, dtype=np.int32)
                    self.external_thread.initial_roi = self.roi
                    self.external_thread.label_size = label_size

                # 🔥 Переключаем в режим "подтверждено"
                self.roi_editing_mode = False
                self.image_label.roi_editing_mode = False
                self.image_label.update()

                self.roi_set.emit({'type': 'people', 'roi': self.roi})

            elif self.roi_mode == 'belt':
                self.belt_roi = points
                logger.info(f"Belt ROI set: {self.belt_roi}")

                if self.external_thread:
                    label_size = (self.image_label.width(), self.image_label.height())
                    w, h = map(int, self.resolution.split('x'))
                    scaled_roi = self.external_thread.scale_roi_to_frame(self.belt_roi, label_size, (w, h))
                    self.external_thread.belt_roi = np.array(scaled_roi, dtype=np.int32)

                # 🔥 Переключаем в режим "подтверждено"
                self.roi_editing_mode = False
                self.image_label.roi_editing_mode = False
                self.image_label.update()

                self.roi_set.emit({'type': 'belt', 'roi': self.belt_roi})
        else:
            logger.info("Please select at least 3 points.")

    def clear_roi(self):
        self.image_label.reset_points()

        # 🔥 ВАЖНО: Включаем режим редактирования (штриховые линии)
        self.roi_editing_mode = True
        self.image_label.roi_editing_mode = True
        self.image_label.update()  # 🔥 Важно: обновить отображение

        if self.roi_mode == 'people':
            self.roi = None
            if self.external_thread:
                self.external_thread.roi = None
            self.roi_set.emit({'type': 'people', 'roi': None})
            logger.info("People ROI cleared")

        elif self.roi_mode == 'belt':
            self.belt_roi = None
            if self.external_thread:
                self.external_thread.clear_belt_roi()
            self.roi_set.emit({'type': 'belt', 'roi': None})
            logger.info("Belt ROI cleared")

    def closeEvent(self, event):
        logger.info(f"Closing SourceViewDialog for {self.source_path}")

        try:
            # Отключаем сигналы внешнего потока
            if self.external_thread and self.external_thread.isRunning():
                try:
                    self.external_thread.frame_for_preview.disconnect(self.update_image)
                    logger.info(f"🔌 Disconnected from VideoThread for {self.source_path}")
                except TypeError:
                    event.accept()


            # Останавливаем локальный поток если есть
            if self.view_thread and self.view_thread.isRunning():
                self.view_thread.stop()
                self.view_thread.wait()

            self.view_thread = None
        except Exception as e:
            logger.exception(f"Error closing dialog: {e}")
            event.accept()
        event.accept()

    def _scale_roi_to_label(self, roi):
        if not roi:
            return []

        label_w = self.image_label.width()
        label_h = self.image_label.height()

        if label_w == 0 or label_h == 0:
            return [QPoint(x, y) for x, y in roi]

        frame_w, frame_h = map(int, self.resolution.split('x'))

        scaled = []
        for x, y in roi:
            scaled_x = int(x * label_w / frame_w)
            scaled_y = int(y * label_h / frame_h)
            scaled.append(QPoint(scaled_x, scaled_y))

        return scaled

# Класс SimpleVideoThread можно удалить - он больше не используется