import asyncio
import collections
import queue
import struct
import sys
import threading
import time
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from bleak import BleakClient, BleakScanner
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# --- Configuración BLE y protocolo (idéntico al Arduino de 10 clases) ---
TARGET_DEVICE_NAME = "GYMtector"
SERVICE_UUID       = "19b20000-e8f2-537e-4f6c-d104768a1214"
INFER_CHAR_UUID    = "19b20001-e8f2-537e-4f6c-d104768a1214"
THRESH_CHAR_UUID   = "19b20002-e8f2-537e-4f6c-d104768a1214"
N_ENTER_CHAR_UUID  = "19b20003-e8f2-537e-4f6c-d104768a1214"
N_EXIT_CHAR_UUID   = "19b20004-e8f2-537e-4f6c-d104768a1214"

PACKET_FORMAT = "<II10fBBHH"  # seq, ms, probs[10], rawCls, predCls, dspMs, classMs
PACKET_SIZE   = struct.calcsize(PACKET_FORMAT)  # 54 bytes
CLASS_UNKNOWN = 255

# Orden alfabético exacto exportado por Edge Impulse
CLASS_NAMES = [
    "biceps-curl",
    "biceps-hammer",
    "biceps-incline-curl",
    "chest-flat-press",
    "chest-incline-press",
    "idle",
    "shoulder-lateral-raise",
    "shoulder-press",
    "triceps-french-press",
    "triceps-pushdown",
]

# Etiquetas compactas en dos líneas para el eje X del diagrama de barras
BAR_TICK_NAMES = [
    "biceps\ncurl",
    "biceps\nhammer",
    "biceps\nincline",
    "chest\nflat",
    "chest\nincline",
    "idle",
    "shoulder\nlat-raise",
    "shoulder\npress",
    "triceps\nfrench",
    "triceps\npushdown",
]

# Colores principales por grupo muscular (coinciden con el LED RGB del Arduino)
GROUP_COLORS = {
    "biceps":   "#ff3b30",  # Rojo
    "chest":    "#00e676",  # Verde
    "shoulder": "#ffd60a",  # Amarillo
    "triceps":  "#2979ff",  # Azul
    "idle":     "#ffffff",  # Blanco
}
UNKNOWN_COLOR = "#95a5a6"   # Gris (LED apagado)

# Matices por subclase dentro de cada grupo para distinguir curvas en las gráficas
SUBCLASS_COLORS = [
    "#ff3b30",  # 0: biceps-curl (Rojo base)
    "#ff7b72",  # 1: biceps-hammer (Rojo claro)
    "#d63031",  # 2: biceps-incline-curl (Rojo oscuro)
    "#00e676",  # 3: chest-flat-press (Verde base)
    "#69f0ae",  # 4: chest-incline-press (Verde claro)
    "#ffffff",  # 5: idle (Blanco)
    "#ffd60a",  # 6: shoulder-lateral-raise (Amarillo base)
    "#ffab00",  # 7: shoulder-press (Ámbar)
    "#2979ff",  # 8: triceps-french-press (Azul base)
    "#82b1ff",  # 9: triceps-pushdown (Azul claro)
]

DEFAULT_THRESHOLD = 0.60
DEFAULT_N_ENTER   = 3
DEFAULT_N_EXIT    = 2
UI_REFRESH_MS     = 50


def get_group_color(cls_idx: int) -> str:
    """Devuelve el color hexadecimal del grupo muscular al que pertenece la clase."""
    if cls_idx == CLASS_UNKNOWN or not (0 <= cls_idx < len(CLASS_NAMES)):
        return UNKNOWN_COLOR
    name = CLASS_NAMES[cls_idx]
    if name.startswith("biceps"):
        return GROUP_COLORS["biceps"]
    if name.startswith("chest"):
        return GROUP_COLORS["chest"]
    if name.startswith("shoulder"):
        return GROUP_COLORS["shoulder"]
    if name.startswith("triceps"):
        return GROUP_COLORS["triceps"]
    if name == "idle":
        return GROUP_COLORS["idle"]
    return UNKNOWN_COLOR


class BleInferenceBridge(QObject):
    """Hilo asyncio dedicado para BLE con bleak, desacoplado de la interfaz Qt."""
    scan_finished = Signal(list)
    connected     = Signal(str, str)
    disconnected  = Signal()
    status_error  = Signal(str)

    def __init__(self, data_queue: queue.Queue):
        super().__init__()
        self.data_queue = data_queue
        self.loop = asyncio.new_event_loop()
        self.client: BleakClient | None = None
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def shutdown(self):
        if self.client and self.client.is_connected:
            fut = asyncio.run_coroutine_threadsafe(self._disconnect_coro(), self.loop)
            try:
                fut.result(timeout=2.0)
            except Exception:
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=2.0)

    def scan(self):
        asyncio.run_coroutine_threadsafe(self._scan_coro(), self.loop)

    def connect_device(self, name: str, address: str):
        asyncio.run_coroutine_threadsafe(self._connect_coro(name, address), self.loop)

    def disconnect_device(self):
        asyncio.run_coroutine_threadsafe(self._disconnect_coro(), self.loop)

    def send_threshold(self, threshold_0_1: float):
        pct = max(1, min(99, int(round(threshold_0_1 * 100))))
        asyncio.run_coroutine_threadsafe(
            self._write_u8_coro(THRESH_CHAR_UUID, pct, f"umbral ({pct}%)"), self.loop
        )

    def send_n_enter(self, n_enter: int):
        val = max(1, min(20, int(n_enter)))
        asyncio.run_coroutine_threadsafe(
            self._write_u8_coro(N_ENTER_CHAR_UUID, val, f"N_entrada ({val})"), self.loop
        )

    def send_n_exit(self, n_exit: int):
        val = max(1, min(20, int(n_exit)))
        asyncio.run_coroutine_threadsafe(
            self._write_u8_coro(N_EXIT_CHAR_UUID, val, f"N_salida ({val})"), self.loop
        )

    async def _scan_coro(self):
        try:
            devices = await BleakScanner.discover(timeout=4.0)
            results = [(d.name or "(Sin nombre)", d.address) for d in devices]
            results.sort(key=lambda item: (item[0] != TARGET_DEVICE_NAME, item[0] == "(Sin nombre)", item[0]))
            self.scan_finished.emit(results)
        except Exception as exc:
            self.status_error.emit(f"Error escaneando BLE: {exc}")
            self.scan_finished.emit([])

    def _on_ble_disconnect(self, _client):
        self.client = None
        self.disconnected.emit()

    def _notification_handler(self, _sender, data: bytearray):
        if len(data) != PACKET_SIZE:
            return
        unpacked = struct.unpack(PACKET_FORMAT, data)
        seq = unpacked[0]
        ts_ms = unpacked[1]
        probs_pct = [p * 100.0 for p in unpacked[2:12]]
        raw_cls = unpacked[12]
        pred_cls = unpacked[13]
        dsp_ms = unpacked[14]
        class_ms = unpacked[15]

        self.data_queue.put((
            time.monotonic(),
            seq,
            ts_ms,
            probs_pct,
            raw_cls,
            pred_cls,
            dsp_ms,
            class_ms,
        ))

    async def _connect_coro(self, name: str, address: str):
        try:
            if self.client and self.client.is_connected:
                await self.client.disconnect()

            client = BleakClient(address, disconnected_callback=self._on_ble_disconnect)
            await client.connect(timeout=10.0)
            await client.start_notify(INFER_CHAR_UUID, self._notification_handler)

            self.client = client
            self.connected.emit(name, address)
        except Exception as exc:
            self.client = None
            self.status_error.emit(f"No se pudo conectar a {address}: {exc}")
            self.disconnected.emit()

    async def _disconnect_coro(self):
        try:
            if self.client and self.client.is_connected:
                try:
                    await self.client.stop_notify(INFER_CHAR_UUID)
                except Exception:
                    pass
                await self.client.disconnect()
        except Exception as exc:
            self.status_error.emit(f"Error al desconectar: {exc}")
        finally:
            self.client = None
            self.disconnected.emit()

    async def _write_u8_coro(self, char_uuid: str, value: int, label: str):
        if not self.client or not self.client.is_connected:
            return
        try:
            await self.client.write_gatt_char(char_uuid, bytes([value]), response=True)
        except Exception as exc:
            self.status_error.emit(f"Error enviando {label}: {exc}")


class InferenceWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GYMtector — Inferencia en tiempo real (10 clases | BLE)")
        self.resize(1320, 860)

        self.data_queue: queue.Queue = queue.Queue()
        self.ble = BleInferenceBridge(self.data_queue)

        self.is_connected = False
        self.threshold = DEFAULT_THRESHOLD
        self.n_enter = DEFAULT_N_ENTER
        self.n_exit = DEFAULT_N_EXIT
        self.history_seconds = 30

        self.last_predicted_label = None
        self.latest_probs = [0.0] * len(CLASS_NAMES)
        self.latest_raw_cls = CLASS_UNKNOWN
        self.latest_pred_cls = CLASS_UNKNOWN

        # Historial de inferencias: (monotonic_t, [p0..p9])
        self.history: collections.deque = collections.deque(maxlen=600)
        self.rate_timestamps: collections.deque = collections.deque(maxlen=20)

        self._build_ui()
        self._connect_signals()

        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(UI_REFRESH_MS)
        self.ui_timer.timeout.connect(self._process_incoming)
        self.ui_timer.start()

    def _build_ui(self):
        pg.setConfigOptions(antialias=True, background="#202225", foreground="#e0e0e0")

        self.setStyleSheet("""
            QMainWindow, QWidget { background-color: #181a1c; color: #e6e6e6; font-family: Segoe UI, sans-serif; }
            QGroupBox {
                border: 1px solid #35393f; border-radius: 6px; margin-top: 10px; padding-top: 8px;
                font-weight: bold; color: #cfd8dc;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
            QPushButton {
                background-color: #2c3138; border: 1px solid #454c56; border-radius: 4px;
                padding: 6px 10px; color: #ffffff;
            }
            QPushButton:hover { background-color: #3a404a; }
            QPushButton:disabled { color: #6c757d; background-color: #202327; }
            QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit {
                background-color: #24282e; border: 1px solid #3e444d; border-radius: 4px;
                padding: 4px; color: #ffffff;
            }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setSpacing(12)
        main_layout.setContentsMargins(12, 12, 12, 12)

        # ==================== PANEL IZQUIERDO ====================
        left_widget = QWidget()
        left_widget.setFixedWidth(340)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)
        main_layout.addWidget(left_widget)

        # 1. Conexión BLE
        ble_group = QGroupBox("1. Conexión BLE")
        ble_layout = QVBoxLayout(ble_group)

        self.device_combo = QComboBox()
        self.device_combo.setPlaceholderText("Pulsa 'Buscar' para escanear...")
        ble_layout.addWidget(self.device_combo)

        btn_row = QHBoxLayout()
        self.btn_scan = QPushButton("Buscar")
        self.btn_connect = QPushButton("Conectar")
        self.btn_connect.setEnabled(False)
        btn_row.addWidget(self.btn_scan)
        btn_row.addWidget(self.btn_connect)
        ble_layout.addLayout(btn_row)

        self.lbl_conn_status = QLabel("Estado: Desconectado")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #ff6b6b;")
        ble_layout.addWidget(self.lbl_conn_status)
        left_layout.addWidget(ble_group)

        # 2. Parámetros de umbral, histéresis y ventana
        cfg_group = QGroupBox("2. Configuración")
        cfg_layout = QVBoxLayout(cfg_group)

        th_row = QHBoxLayout()
        th_row.addWidget(QLabel("Umbral confianza:"))
        self.spin_threshold = QDoubleSpinBox()
        self.spin_threshold.setRange(0.10, 0.99)
        self.spin_threshold.setSingleStep(0.05)
        self.spin_threshold.setDecimals(2)
        self.spin_threshold.setValue(DEFAULT_THRESHOLD)
        th_row.addWidget(self.spin_threshold)
        cfg_layout.addLayout(th_row)

        nin_row = QHBoxLayout()
        nin_row.addWidget(QLabel("N entrada (confirmar):"))
        self.spin_n_enter = QSpinBox()
        self.spin_n_enter.setRange(1, 20)
        self.spin_n_enter.setValue(DEFAULT_N_ENTER)
        nin_row.addWidget(self.spin_n_enter)
        cfg_layout.addLayout(nin_row)

        nout_row = QHBoxLayout()
        nout_row.addWidget(QLabel("N salida (apagar):"))
        self.spin_n_exit = QSpinBox()
        self.spin_n_exit.setRange(1, 20)
        self.spin_n_exit.setValue(DEFAULT_N_EXIT)
        nout_row.addWidget(self.spin_n_exit)
        cfg_layout.addLayout(nout_row)

        win_row = QHBoxLayout()
        win_row.addWidget(QLabel("Ventana temporal (s):"))
        self.spin_window = QSpinBox()
        self.spin_window.setRange(10, 120)
        self.spin_window.setSingleStep(5)
        self.spin_window.setValue(self.history_seconds)
        win_row.addWidget(self.spin_window)
        cfg_layout.addLayout(win_row)

        self.btn_clear = QPushButton("Limpiar gráfica")
        cfg_layout.addWidget(self.btn_clear)
        left_layout.addWidget(cfg_group)

        # 3. Métricas en vivo
        metrics_group = QGroupBox("3. Telemetría del modelo")
        metrics_layout = QVBoxLayout(metrics_group)
        self.lbl_rate = QLabel("Tasa de inferencia: 0.0 Hz")
        self.lbl_timing = QLabel("Tiempo Arduino: DSP -- ms | NN -- ms")
        self.lbl_conf = QLabel("Confianza máxima: -- %")
        metrics_layout.addWidget(self.lbl_rate)
        metrics_layout.addWidget(self.lbl_timing)
        metrics_layout.addWidget(self.lbl_conf)
        left_layout.addWidget(metrics_group)

        # 4. Leyenda de colores por grupo muscular (LED / pantalla)
        legend_group = QGroupBox("4. Código de colores por grupo")
        legend_grid = QGridLayout(legend_group)
        legend_items = [
            ("● BICEPS (3)", GROUP_COLORS["biceps"], True),
            ("● CHEST (2)", GROUP_COLORS["chest"], True),
            ("● SHOULDER (2)", GROUP_COLORS["shoulder"], True),
            ("● TRICEPS (2)", GROUP_COLORS["triceps"], True),
            ("● IDLE (1)", GROUP_COLORS["idle"], True),
            ("○ UNKNOWN (LED off)", UNKNOWN_COLOR, False),
        ]
        for idx, (text, color, bold) in enumerate(legend_items):
            lbl = QLabel(text)
            weight = "bold" if bold else "normal"
            lbl.setStyleSheet(f"color: {color}; font-weight: {weight};")
            legend_grid.addWidget(lbl, idx // 2, idx % 2)
        left_layout.addWidget(legend_group)

        # 5. Registro de eventos
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Eventos de conexión y cambios de ejercicio...")
        left_layout.addWidget(self.log_box, 1)

        # ==================== PANEL DERECHO ====================
        right_layout = QVBoxLayout()
        right_layout.setSpacing(10)
        main_layout.addLayout(right_layout, 1)

        # --- Bloque superior: Texto gigante (predictedClass) + pequeño (rawClass) ---
        banner_frame = QFrame()
        banner_frame.setStyleSheet(
            "QFrame { background-color: #202225; border: 1px solid #35393f; border-radius: 8px; }"
        )
        banner_layout = QVBoxLayout(banner_frame)
        banner_layout.setContentsMargins(16, 12, 16, 12)
        banner_layout.setSpacing(6)

        self.lbl_prediction = QLabel("ESPERANDO DATOS...")
        self.lbl_prediction.setAlignment(Qt.AlignCenter)
        pred_font = QFont("Segoe UI", 40, QFont.Bold)
        self.lbl_prediction.setFont(pred_font)
        self.lbl_prediction.setStyleSheet(f"color: {UNKNOWN_COLOR}; border: none;")

        self.lbl_pred_sub = QLabel("Conecta el dispositivo GYMtector por BLE")
        self.lbl_pred_sub.setAlignment(Qt.AlignCenter)
        self.lbl_pred_sub.setTextFormat(Qt.RichText)
        self.lbl_pred_sub.setStyleSheet("color: #adb5bd; font-size: 15px; border: none;")

        banner_layout.addWidget(self.lbl_prediction)
        banner_layout.addWidget(self.lbl_pred_sub)
        right_layout.addWidget(banner_frame, 2)

        # --- Bloque medio: Diagrama de barras con los 10 porcentajes ---
        num_classes = len(CLASS_NAMES)
        self.bar_plot = pg.PlotWidget(title="Probabilidades actuales por ejercicio (%)")
        self.bar_plot.setYRange(0, 110, padding=0)
        self.bar_plot.setXRange(-0.6, num_classes - 0.4, padding=0)
        self.bar_plot.setLabel("left", "Probabilidad", units="%")
        self.bar_plot.showGrid(x=False, y=True, alpha=0.25)
        self.bar_plot.setMouseEnabled(x=False, y=False)
        self.bar_plot.getAxis("bottom").setTicks([list(enumerate(BAR_TICK_NAMES))])
        self.bar_plot.getAxis("bottom").setHeight(36)

        self.bar_item = pg.BarGraphItem(
            x=np.arange(num_classes),
            height=np.zeros(num_classes),
            width=0.56,
            brushes=[pg.mkBrush(c) for c in SUBCLASS_COLORS],
            pen=pg.mkPen("#111111", width=1),
        )
        self.bar_plot.addItem(self.bar_item)

        self.bar_labels = []
        for idx, color in enumerate(SUBCLASS_COLORS):
            txt = pg.TextItem("0.0%", color=color, anchor=(0.5, 1.0))
            txt.setFont(QFont("Segoe UI", 9, QFont.Bold))
            txt.setPos(idx, 2.0)
            self.bar_plot.addItem(txt)
            self.bar_labels.append(txt)

        self.bar_thresh_line = pg.InfiniteLine(
            pos=self.threshold * 100.0,
            angle=0,
            pen=pg.mkPen("#f1c40f", width=1.5, style=Qt.DashLine),
        )
        self.bar_plot.addItem(self.bar_thresh_line)
        right_layout.addWidget(self.bar_plot, 4)

        # --- Bloque inferior: Gráfica temporal superpuesta ---
        self.time_plot = pg.PlotWidget(title="Evolución temporal de probabilidades (%)")
        self.time_plot.setYRange(0, 105, padding=0)
        self.time_plot.setXRange(-self.history_seconds, 0, padding=0.02)
        self.time_plot.setLabel("left", "Probabilidad", units="%")
        self.time_plot.setLabel("bottom", "Tiempo relativo", units="s")
        self.time_plot.showGrid(x=True, y=True, alpha=0.25)
        self.time_plot.setMouseEnabled(x=False, y=False)

        legend = self.time_plot.addLegend(offset=(10, 10))
        if hasattr(legend, "setColumnCount"):
            legend.setColumnCount(2)

        self.time_curves = []
        for name, color in zip(CLASS_NAMES, SUBCLASS_COLORS):
            pen = pg.mkPen(color, width=2.0)
            curve = self.time_plot.plot([], [], pen=pen, name=name)
            self.time_curves.append(curve)

        self.time_thresh_line = pg.InfiniteLine(
            pos=self.threshold * 100.0,
            angle=0,
            pen=pg.mkPen("#f1c40f", width=1.2, style=Qt.DashLine),
        )
        self.time_plot.addItem(self.time_thresh_line)
        right_layout.addWidget(self.time_plot, 4)

    def _connect_signals(self):
        self.btn_scan.clicked.connect(self._on_scan_clicked)
        self.btn_connect.clicked.connect(self._on_connect_clicked)
        self.btn_clear.clicked.connect(self._on_clear_clicked)
        self.spin_threshold.valueChanged.connect(self._on_threshold_changed)
        self.spin_n_enter.valueChanged.connect(self._on_n_enter_changed)
        self.spin_n_exit.valueChanged.connect(self._on_n_exit_changed)
        self.spin_window.valueChanged.connect(self._on_window_changed)

        self.ble.scan_finished.connect(self._on_scan_finished)
        self.ble.connected.connect(self._on_ble_connected)
        self.ble.disconnected.connect(self._on_ble_disconnected)
        self.ble.status_error.connect(self._log)

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.append(f"[{ts}] {msg}")

    # --- Eventos BLE y controles ---
    def _on_scan_clicked(self):
        self.btn_scan.setEnabled(False)
        self.btn_scan.setText("Buscando...")
        self.device_combo.clear()
        self._log("Escaneando dispositivos BLE (4 s)...")
        self.ble.scan()

    def _on_scan_finished(self, devices: list):
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("Buscar")
        self.device_combo.clear()
        for name, addr in devices:
            self.device_combo.addItem(f"{name}  [{addr}]", (name, addr))
        self.btn_connect.setEnabled(len(devices) > 0 or self.is_connected)
        self._log(f"Escaneo finalizado: {len(devices)} dispositivo(s) encontrado(s).")

    def _on_connect_clicked(self):
        if self.is_connected:
            self.ble.disconnect_device()
            return
        data = self.device_combo.currentData()
        if not data:
            return
        name, addr = data
        self.btn_connect.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.lbl_conn_status.setText(f"Estado: Conectando a {name}...")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #f39c12;")
        self.ble.connect_device(name, addr)

    def _on_ble_connected(self, name: str, addr: str):
        self.is_connected = True
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Desconectar")
        self.btn_scan.setEnabled(False)
        self.lbl_conn_status.setText(f"Estado: Conectado ({name} | {addr})")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #00e676;")
        self._log(f"Conectado a {name} ({addr}).")

        # Sincronizar umbral y parámetros de histéresis con el Arduino
        self.ble.send_threshold(self.threshold)
        self.ble.send_n_enter(self.n_enter)
        self.ble.send_n_exit(self.n_exit)

    def _on_ble_disconnected(self):
        self.is_connected = False
        self.latest_raw_cls = CLASS_UNKNOWN
        self.latest_pred_cls = CLASS_UNKNOWN
        self.last_predicted_label = None

        self.btn_connect.setText("Conectar")
        self.btn_connect.setEnabled(self.device_combo.count() > 0)
        self.btn_scan.setEnabled(True)
        self.lbl_conn_status.setText("Estado: Desconectado")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #ff6b6b;")
        self.lbl_prediction.setText("DESCONECTADO")
        self.lbl_prediction.setStyleSheet(f"color: {UNKNOWN_COLOR}; border: none;")
        self.lbl_pred_sub.setText("El Arduino sigue ejecutando inferencia autónoma en su LED")
        self._log("Dispositivo BLE desconectado.")

    def _on_threshold_changed(self, value: float):
        self.threshold = value
        pct = value * 100.0
        self.bar_thresh_line.setPos(pct)
        self.time_thresh_line.setPos(pct)
        if self.is_connected:
            self.ble.send_threshold(value)

    def _on_n_enter_changed(self, value: int):
        self.n_enter = value
        if self.is_connected:
            self.ble.send_n_enter(value)

    def _on_n_exit_changed(self, value: int):
        self.n_exit = value
        if self.is_connected:
            self.ble.send_n_exit(value)

    def _on_window_changed(self, seconds: int):
        self.history_seconds = seconds
        self.time_plot.setXRange(-self.history_seconds, 0, padding=0.02)
        self._refresh_time_plot()

    def _on_clear_clicked(self):
        self.history.clear()
        for curve in self.time_curves:
            curve.setData([], [])
        self._log("Gráfica temporal limpiada.")

    # --- Actualización en tiempo real ---
    def _update_banner(self, probs_pct: list[float], raw_cls: int, pred_cls: int):
        best_idx = int(np.argmax(probs_pct))
        best_val = probs_pct[best_idx]

        # 1. Clase estabilizada (predictedClass) en grande con color de su grupo
        if 0 <= pred_cls < len(CLASS_NAMES):
            pred_label = CLASS_NAMES[pred_cls].upper()
            pred_color = get_group_color(pred_cls)
        else:
            pred_label = "DESCONOCIDO"
            pred_color = UNKNOWN_COLOR

        self.lbl_prediction.setText(pred_label)
        self.lbl_prediction.setStyleSheet(f"color: {pred_color}; border: none;")

        # 2. Clase instantánea (rawClass) en pequeño con color de su grupo
        if 0 <= raw_cls < len(CLASS_NAMES):
            raw_label = f"{CLASS_NAMES[raw_cls].upper()} ({probs_pct[raw_cls]:.1f} %)"
            raw_color = get_group_color(raw_cls)
        else:
            raw_label = f"DESCONOCIDO (máx. {CLASS_NAMES[best_idx]} {best_val:.1f} %)"
            raw_color = UNKNOWN_COLOR

        sub_html = (
            f"Instantánea (raw): "
            f"<span style='color:{raw_color}; font-weight:bold;'>{raw_label}</span>"
            f"&nbsp;&nbsp;|&nbsp;&nbsp;"
            f"Histéresis: N<sub>in</sub>={self.n_enter}, N<sub>out</sub>={self.n_exit} "
            f"(umbral {self.threshold * 100:.0f} %)"
        )
        self.lbl_pred_sub.setText(sub_html)
        self.lbl_conf.setText(f"Confianza máxima: {best_val:.1f} % ({CLASS_NAMES[best_idx]})")

        if pred_label != self.last_predicted_label:
            self.last_predicted_label = pred_label
            self._log(f"Clase estable -> {pred_label}  [raw: {raw_label}]")

    def _refresh_bar_plot(self, probs_pct: list[float]):
        self.bar_item.setOpts(height=probs_pct)
        for idx, val in enumerate(probs_pct):
            self.bar_labels[idx].setText(f"{val:.1f}%")
            self.bar_labels[idx].setPos(idx, val + 2.0)

    def _refresh_time_plot(self):
        if not self.history:
            return
        now_t = self.history[-1][0]
        cutoff = now_t - self.history_seconds
        num_classes = len(CLASS_NAMES)
        xs = []
        ys = [[] for _ in range(num_classes)]
        for t, probs in self.history:
            if t >= cutoff:
                xs.append(t - now_t)
                for c in range(num_classes):
                    ys[c].append(probs[c])
        for c in range(num_classes):
            self.time_curves[c].setData(xs, ys[c])

    def _process_incoming(self):
        updated = False
        last_timing = None

        while True:
            try:
                (
                    arrival_t,
                    _seq,
                    _ts_ms,
                    probs_pct,
                    raw_cls,
                    pred_cls,
                    dsp_ms,
                    class_ms,
                ) = self.data_queue.get_nowait()
            except queue.Empty:
                break

            self.latest_probs = probs_pct
            self.latest_raw_cls = raw_cls
            self.latest_pred_cls = pred_cls
            self.history.append((arrival_t, probs_pct))
            self.rate_timestamps.append(arrival_t)
            last_timing = (dsp_ms, class_ms)
            updated = True

        if not updated:
            return

        self._update_banner(self.latest_probs, self.latest_raw_cls, self.latest_pred_cls)
        self._refresh_bar_plot(self.latest_probs)
        self._refresh_time_plot()

        if last_timing is not None:
            self.lbl_timing.setText(f"Tiempo Arduino: DSP {last_timing[0]} ms | NN {last_timing[1]} ms")

        if len(self.rate_timestamps) >= 2:
            dt = self.rate_timestamps[-1] - self.rate_timestamps[0]
            hz = (len(self.rate_timestamps) - 1) / dt if dt > 0 else 0.0
            self.lbl_rate.setText(f"Tasa de inferencia: {hz:.2f} Hz")

    def closeEvent(self, event):
        self.ui_timer.stop()
        self.ble.shutdown()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = InferenceWindow()
    window.show()
    sys.exit(app.exec())