from PyQt5.QtWidgets import QLabel
from PyQt5.QtCore import Qt, QPoint, pyqtSignal
from PyQt5.QtGui import QPainter, QPen, QBrush, QColor, QPolygon


class ImageLabel(QLabel):
    size_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.points = []
        self.setMouseTracking(True)
        self.setStyleSheet("border: 1px solid black;")
        self.point_color = Qt.blue
        self.current_point_color = Qt.blue
        self.roi_editing_mode = True
        # 🔥 НОВОЕ: Флаг блокировки восстановления точек
        self.lock_points = False

    def reset_points(self):
        # 🔥 Блокируем восстановление точек во время сброса
        self.lock_points = True
        self.points = []
        self.update()
        # 🔥 Разблокируем после обновления
        self.lock_points = False

    def set_roi_editing_mode(self, mode):
        """Устанавливает режим редактирования ROI"""
        self.roi_editing_mode = mode
        self.update()

    def get_roi_points(self):
        return [(p.x(), p.y()) for p in self.points]

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            # 🔥 Не добавляем точки если заблокировано
            if not self.lock_points:
                self.points.append(event.pos())
                self.update()

    def mouseMoveEvent(self, event):
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)

        if not self.points:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        # 🔥 Настройка пера - стиль зависит от режима редактирования
        pen = QPen(self.point_color, 2,
                   Qt.DashLine if self.roi_editing_mode else Qt.SolidLine)
        painter.setPen(pen)

        # 🔥 Рисуем полигон ВСЕГДА замкнутым
        if len(self.points) >= 2:
            polygon = QPolygon(self.points)
            painter.drawPolyline(polygon)

            # 🔥 Замыкающая линия (от последней точки к первой)
            painter.drawLine(self.points[-1], self.points[0])

        # 🔥 Заполнение полигона только в подтверждённом режиме
        if len(self.points) >= 3 and not self.roi_editing_mode:
            painter.setBrush(QColor(self.point_color))
            painter.setOpacity(0.2)
            painter.drawPolygon(QPolygon(self.points))
            painter.setOpacity(1.0)

        # Рисуем точки
        painter.setBrush(self.point_color)
        for point in self.points:
            painter.drawEllipse(point, 5, 5)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 🔥 Не отправляем сигнал если заблокировано (во время очистки)
        if not self.lock_points:
            self.size_changed.emit()