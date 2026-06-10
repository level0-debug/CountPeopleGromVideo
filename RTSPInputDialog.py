from PyQt5.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton

class RTSPInputDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Добавить источник")
        self.setGeometry(200, 200, 600, 150)  # <-- ширина 600

        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout()

        layout.addWidget(QLabel("Введите RTSP-адрес:"))

        self.rtsp_input = QLineEdit()
        self.rtsp_input.setPlaceholderText("rtsp://...")
        layout.addWidget(self.rtsp_input)

        btn_layout = QHBoxLayout()

        ok_btn = QPushButton("OK")
        cancel_btn = QPushButton("Отмена")

        ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(ok_btn)
        btn_layout.addWidget(cancel_btn)

        layout.addLayout(btn_layout)
        self.setLayout(layout)

    def get_rtsp_url(self):
        return self.rtsp_input.text()