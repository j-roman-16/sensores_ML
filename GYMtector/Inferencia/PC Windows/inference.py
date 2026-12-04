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

# --- Configuración BLE y protocolo (idéntico al Arduino) ---
TARGET_DEVICE_NAME = "GYMtector"
SERVICE_UUID       = "19b20000-e8f2-537e-4f6c-d104768a1214"
INFER_CHAR_UUID    = "19b20001-e8f2-537e-4f6c-d104768a1214"
THRESH_CHAR_UUID   = "19b20002-e8f2-537e-4f6c-d104768a1214"

PACKET_FORMAT = "<IIffffBHH"  # seq, ms, pB, pC, pT, pI, predCls, dspMs, classMs
PACKET_SIZE   = struct.calcsize(PACKET_FORMAT)  # 29 bytes

CLASS_NAMES = ["BICEPS", "CHEST", "TRICEPS", "IDLE"]
CLASS_COLORS = [
    "#ff3b30",  # BICEPS: Rojo
    "#00e676",  # CHEST: Verde
    "#2979ff",  # TRICEPS: Azul
    "#ffffff",  # IDLE: Blanco
]
UNKNOWN_COLOR = "#95a5a6"
DEFAULT_THRESHOLD = 0.60
UI_REFRESH_MS = 50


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
        asyncio.run_coroutine_threadsafe(self._send_threshold_coro(pct), self.loop)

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
        seq, ts_ms, p_b, p_c, p_t, p_i, pred_cls, dsp_ms, class_ms = struct.unpack(PACKET_FORMAT, data)
        self.data_queue.put((
            time.monotonic(),
            seq,
            ts_ms,
            [p_b * 100.0, p_c * 100.0, p_t * 100.0, p_i * 100.0],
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

    async def _send_threshold_coro(self, pct: int):
        if not self.client or not self.client.is_connected:
            return
        try:
            await self.client.write_gatt_char(THRESH_CHAR_UUID, bytes([pct]), response=True)
        except Exception as exc:
            self.status_error.emit(f"Error enviando umbral ({pct}%): {exc}")


class InferenceWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GYMtector — Inferencia en tiempo real (BLE)")
        self.resize(1240, 820)

        self.data_queue: queue.Queue = queue.Queue()
        self.ble = BleInferenceBridge(self.data_queue)

        self.is_connected = False
        self.threshold = DEFAULT_THRESHOLD
        self.history_seconds = 30
        self.last_predicted_label = None
        self.latest_probs = [0.0, 0.0, 0.0, 0.0]

        # Historial de inferencias: (monotonic_t, [pB, pC, pT, pI])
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
        left_widget.setFixedWidth(330)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)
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

        # 2. Parámetros de visualización y umbral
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

        # 4. Leyenda de colores LED / pantalla
        legend_group = QGroupBox("4. Código de colores")
        legend_layout = QVBoxLayout(legend_group)
        for name, color in zip(CLASS_NAMES, CLASS_COLORS):
            lbl = QLabel(f"●  {name}")
            lbl.setStyleSheet(f"color: {color}; font-weight: bold;")
            legend_layout.addWidget(lbl)
        lbl_unk = QLabel("○  DESCONOCIDO (LED apagado)")
        lbl_unk.setStyleSheet(f"color: {UNKNOWN_COLOR};")
        legend_layout.addWidget(lbl_unk)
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

        # --- Bloque superior: Texto gigante con la clase predicha ---
        banner_frame = QFrame()
        banner_frame.setStyleSheet(
            "QFrame { background-color: #202225; border: 1px solid #35393f; border-radius: 8px; }"
        )
        banner_layout = QVBoxLayout(banner_frame)
        banner_layout.setContentsMargins(16, 12, 16, 12)

        self.lbl_prediction = QLabel("ESPERANDO DATOS...")
        self.lbl_prediction.setAlignment(Qt.AlignCenter)
        pred_font = QFont("Segoe UI", 46, QFont.Bold)
        self.lbl_prediction.setFont(pred_font)
        self.lbl_prediction.setStyleSheet(f"color: {UNKNOWN_COLOR}; border: none;")

        self.lbl_pred_sub = QLabel("Conecta el dispositivo GYMtector por BLE")
        self.lbl_pred_sub.setAlignment(Qt.AlignCenter)
        self.lbl_pred_sub.setStyleSheet("color: #adb5bd; font-size: 14px; border: none;")

        banner_layout.addWidget(self.lbl_prediction)
        banner_layout.addWidget(self.lbl_pred_sub)
        right_layout.addWidget(banner_frame, 2)

        # --- Bloque medio: Diagrama de barras con los 4 porcentajes ---
        self.bar_plot = pg.PlotWidget(title="Probabilidades actuales (%)")
        self.bar_plot.setYRange(0, 108, padding=0)
        self.bar_plot.setXRange(-0.6, 3.6, padding=0)
        self.bar_plot.setLabel("left", "Probabilidad", units="%")
        self.bar_plot.showGrid(x=False, y=True, alpha=0.25)
        self.bar_plot.setMouseEnabled(x=False, y=False)
        self.bar_plot.getAxis("bottom").setTicks([list(enumerate(CLASS_NAMES))])

        self.bar_item = pg.BarGraphItem(
            x=np.arange(4),
            height=np.zeros(4),
            width=0.52,
            brushes=[pg.mkBrush(c) for c in CLASS_COLORS],
            pen=pg.mkPen("#111111", width=1),
        )
        self.bar_plot.addItem(self.bar_item)

        self.bar_labels = []
        for idx, color in enumerate(CLASS_COLORS):
            txt = pg.TextItem("0.0%", color=color, anchor=(0.5, 1.0))
            txt.setFont(QFont("Segoe UI", 11, QFont.Bold))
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
        self.time_plot.addLegend(offset=(10, 10))

        self.time_curves = []
        for name, color in zip(CLASS_NAMES, CLASS_COLORS):
            pen = pg.mkPen(color, width=2.2)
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
        # Sincronizar el umbral configurado en la app con el Arduino
        self.ble.send_threshold(self.threshold)

    def _on_ble_disconnected(self):
        self.is_connected = False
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
        if self.history:
            self._update_banner(self.latest_probs)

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
    def _update_banner(self, probs_pct: list[float]):
        best_idx = int(np.argmax(probs_pct))
        best_val = probs_pct[best_idx]
        if best_val >= self.threshold * 100.0:
            label = CLASS_NAMES[best_idx]
            color = CLASS_COLORS[best_idx]
            sub = f"Confianza: {best_val:.1f} %   (umbral: {self.threshold * 100:.0f} %)"
        else:
            label = "DESCONOCIDO"
            color = UNKNOWN_COLOR
            sub = f"Incertidumbre — máx. {CLASS_NAMES[best_idx]} ({best_val:.1f} % < {self.threshold * 100:.0f} %)"

        self.lbl_prediction.setText(label)
        self.lbl_prediction.setStyleSheet(f"color: {color}; border: none;")
        self.lbl_pred_sub.setText(sub)
        self.lbl_conf.setText(f"Confianza máxima: {best_val:.1f} % ({CLASS_NAMES[best_idx]})")

        if label != self.last_predicted_label:
            self.last_predicted_label = label
            self._log(f"Predicción -> {label} ({best_val:.1f} %)")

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
        xs = []
        ys = [[], [], [], []]
        for t, probs in self.history:
            if t >= cutoff:
                xs.append(t - now_t)
                for c in range(4):
                    ys[c].append(probs[c])
        for c in range(4):
            self.time_curves[c].setData(xs, ys[c])

    def _process_incoming(self):
        updated = False
        last_timing = None

        while True:
            try:
                arrival_t, _seq, _ts_ms, probs_pct, _pred_cls, dsp_ms, class_ms = self.data_queue.get_nowait()
            except queue.Empty:
                break

            self.latest_probs = probs_pct
            self.history.append((arrival_t, probs_pct))
            self.rate_timestamps.append(arrival_t)
            last_timing = (dsp_ms, class_ms)
            updated = True

        if not updated:
            return

        self._update_banner(self.latest_probs)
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