import asyncio
import json
import os
import queue
import re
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
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

# --- Configuración BLE y protocolo (idéntico al Arduino) ---
TARGET_DEVICE_NAME = "Nano33IMU"
SERVICE_UUID       = "19b10000-e8f2-537e-4f6c-d104768a1214"
DATA_CHAR_UUID     = "19b10001-e8f2-537e-4f6c-d104768a1214"
CTRL_CHAR_UUID     = "19b10002-e8f2-537e-4f6c-d104768a1214"

CMD_STREAM_ON    = 0x01
CMD_STREAM_PAUSE = 0x02
CMD_REC_START    = 0x03
CMD_REC_STOP     = 0x04

SAMPLES_PER_PACKET = 5
PACKET_FORMAT      = "<II45f"  # uint32 startSeq, uint32 startMillis, 5*9 floats
PACKET_SIZE        = struct.calcsize(PACKET_FORMAT)  # 188 bytes

SAMPLE_RATE_HZ     = 100
INTERVAL_MS        = 10
PLOT_WINDOW_SAMPLES = 500      # Últimos 5 segundos en gráfica
UI_REFRESH_MS      = 50        # 20 FPS para gráficas fluidas sin sobrecarga

INITIAL_LABELS = [
    "idle",
    "biceps-curl",
    "biceps-hammer",
    "biceps-incline-curl",
    "chest-flat-press",
    "chest-incline-press",
    "triceps-pushdown",
    "triceps-french-press",
    "shoulder-press",
    "shoulder-lateral-raise",
]


class BleBridge(QObject):
    """Puente seguro entre el hilo asyncio de bleak y la interfaz Qt."""
    scan_finished = Signal(list)       # Lista de tuplas (nombre, direccion)
    connected     = Signal(str, str)   # nombre, direccion MAC
    disconnected  = Signal()
    status_error  = Signal(str)

    def __init__(self, data_queue: queue.Queue):
        super().__init__()
        self.data_queue = data_queue
        self.loop = asyncio.new_event_loop()
        self.client: BleakClient | None = None
        self.device_name = ""
        self.device_address = ""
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

    def send_command(self, cmd: int):
        asyncio.run_coroutine_threadsafe(self._send_command_coro(cmd), self.loop)

    async def _scan_coro(self):
        try:
            devices = await BleakScanner.discover(timeout=4.0)
            results = []
            for d in devices:
                name = d.name or "(Sin nombre)"
                results.append((name, d.address))
            # Priorizar Nano33IMU arriba de la lista
            results.sort(key=lambda item: (item[0] != TARGET_DEVICE_NAME, item[0] == "(Sin nombre)", item[0]))
            self.scan_finished.emit(results)
        except Exception as exc:
            self.status_error.emit(f"Error al escanear BLE: {exc}")
            self.scan_finished.emit([])

    def _on_ble_disconnect(self, _client):
        self.client = None
        self.disconnected.emit()

    def _notification_handler(self, _sender, data: bytearray):
        if len(data) != PACKET_SIZE:
            return
        unpacked = struct.unpack(PACKET_FORMAT, data)
        start_seq = unpacked[0]
        start_ms = unpacked[1]
        floats = unpacked[2:]
        samples = [
            floats[i * 9 : (i + 1) * 9]
            for i in range(SAMPLES_PER_PACKET)
        ]
        self.data_queue.put((start_seq, start_ms, samples, time.monotonic()))

    async def _connect_coro(self, name: str, address: str):
        try:
            if self.client and self.client.is_connected:
                await self.client.disconnect()

            client = BleakClient(address, disconnected_callback=self._on_ble_disconnect)
            await client.connect(timeout=10.0)
            await client.start_notify(DATA_CHAR_UUID, self._notification_handler)

            self.client = client
            self.device_name = name
            self.device_address = address
            self.connected.emit(name, address)
        except Exception as exc:
            self.client = None
            self.status_error.emit(f"No se pudo conectar a {address}: {exc}")
            self.disconnected.emit()

    async def _disconnect_coro(self):
        try:
            if self.client and self.client.is_connected:
                try:
                    await self.client.stop_notify(DATA_CHAR_UUID)
                except Exception:
                    pass
                await self.client.disconnect()
        except Exception as exc:
            self.status_error.emit(f"Error al desconectar: {exc}")
        finally:
            self.client = None
            self.disconnected.emit()

    async def _send_command_coro(self, cmd: int):
        if not self.client or not self.client.is_connected:
            return
        try:
            await self.client.write_gatt_char(CTRL_CHAR_UUID, bytes([cmd]), response=True)
        except Exception as exc:
            self.status_error.emit(f"Error enviando comando 0x{cmd:02X}: {exc}")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Adquisición IMU BLE -> Edge Impulse (Nano 33 BLE Sense Rev1)")
        self.resize(1200, 820)

        # Estado BLE y flujo
        self.data_queue: queue.Queue = queue.Queue()
        self.ble = BleBridge(self.data_queue)
        self.is_connected = False
        self.is_paused = False
        self.connected_address = ""

        # Métricas de sesión en vivo
        self.stream_expected_seq: int | None = None
        self.session_received = 0
        self.session_lost = 0
        self.rate_window_times: list[tuple[float, int]] = []

        # Estado de cuenta atrás y grabación
        self.state = "IDLE"  # "IDLE" | "COUNTDOWN" | "RECORDING"
        self.countdown_remaining = 0
        self.rec_duration_target = 0
        self.rec_target_samples = 0
        self.rec_start_mono = 0.0
        self.rec_label = ""
        self.rec_values: list[list[float]] = []
        self.rec_expected_seq: int | None = None
        self.rec_received = 0
        self.rec_lost = 0
        self.rec_last_sample: list[float] | None = None

        # Carpeta de salida local
        self.output_dir = os.path.join(os.getcwd(), "recordings")
        os.makedirs(self.output_dir, exist_ok=True)

        # Buffers circulares para gráficas (9 canales x 500 muestras)
        self.plot_data = np.zeros((9, PLOT_WINDOW_SAMPLES), dtype=np.float32)
        self.plot_x = np.linspace(
            -PLOT_WINDOW_SAMPLES / SAMPLE_RATE_HZ, 0.0, PLOT_WINDOW_SAMPLES
        )

        self._build_ui()
        self._connect_signals()
        self._update_sample_counter()

        # Timer de refresco de datos y gráficas (20 FPS)
        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(UI_REFRESH_MS)
        self.ui_timer.timeout.connect(self._process_incoming_data)
        self.ui_timer.start()

        # Timer de 1 segundo para la cuenta atrás
        self.countdown_timer = QTimer(self)
        self.countdown_timer.setInterval(1000)
        self.countdown_timer.timeout.connect(self._on_countdown_tick)

    def _build_ui(self):
        pg.setConfigOptions(antialias=False, background="#1e1e1e", foreground="#e0e0e0")

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)

        # --- Panel izquierdo de controles ---
        left_panel = QVBoxLayout()
        left_panel.setSpacing(10)
        left_widget = QWidget()
        left_widget.setFixedWidth(360)
        left_widget.setLayout(left_panel)
        main_layout.addWidget(left_widget)

        # 1. Grupo Conexión BLE
        ble_group = QGroupBox("1. Conexión BLE")
        ble_layout = QVBoxLayout(ble_group)

        self.device_combo = QComboBox()
        self.device_combo.setPlaceholderText("Pulsa 'Buscar' para escanear...")
        ble_layout.addWidget(self.device_combo)

        ble_btn_row = QHBoxLayout()
        self.btn_scan = QPushButton("Buscar")
        self.btn_connect = QPushButton("Conectar")
        self.btn_connect.setEnabled(False)
        ble_btn_row.addWidget(self.btn_scan)
        ble_btn_row.addWidget(self.btn_connect)
        ble_layout.addLayout(ble_btn_row)

        self.btn_pause = QPushButton("Pausar envío")
        self.btn_pause.setEnabled(False)
        ble_layout.addWidget(self.btn_pause)

        self.lbl_conn_status = QLabel("Estado: Desconectado")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #c0392b;")
        ble_layout.addWidget(self.lbl_conn_status)

        left_panel.addWidget(ble_group)

        # 2. Grupo Etiqueta y Carpeta
        label_group = QGroupBox("2. Etiqueta y destino (.json)")
        label_layout = QVBoxLayout(label_group)

        label_layout.addWidget(QLabel("Etiqueta activa:"))
        self.label_combo = QComboBox()
        self.label_combo.addItems(INITIAL_LABELS)
        label_layout.addWidget(self.label_combo)

        self.lbl_sample_count = QLabel("Muestras: 0 (Total carpeta: 0)")
        self.lbl_sample_count.setStyleSheet("font-size: 11px; font-weight: bold; color: #2c3e50;")
        label_layout.addWidget(self.lbl_sample_count)

        add_label_row = QHBoxLayout()
        self.new_label_input = QLineEdit()
        self.new_label_input.setPlaceholderText("Nueva etiqueta (ej. back-row)")
        self.btn_add_label = QPushButton("+ Añadir")
        add_label_row.addWidget(self.new_label_input)
        add_label_row.addWidget(self.btn_add_label)
        label_layout.addLayout(add_label_row)

        folder_row = QHBoxLayout()
        self.lbl_folder = QLabel(self.output_dir)
        self.lbl_folder.setWordWrap(True)
        self.lbl_folder.setStyleSheet("font-size: 11px; color: #555;")
        self.btn_folder = QPushButton("Carpeta...")
        folder_row.addWidget(self.lbl_folder, 1)
        folder_row.addWidget(self.btn_folder)
        label_layout.addLayout(folder_row)

        left_panel.addWidget(label_group)

        # 3. Grupo Grabación
        rec_group = QGroupBox("3. Grabación de muestra")
        rec_layout = QVBoxLayout(rec_group)

        cd_row = QHBoxLayout()
        cd_row.addWidget(QLabel("Cuenta atrás (s):"))
        self.spin_countdown = QSpinBox()
        self.spin_countdown.setRange(0, 60)
        self.spin_countdown.setValue(3)
        cd_row.addWidget(self.spin_countdown)
        rec_layout.addLayout(cd_row)

        dur_row = QHBoxLayout()
        dur_row.addWidget(QLabel("Duración (s) [0 = manual]:"))
        self.spin_duration = QSpinBox()
        self.spin_duration.setRange(0, 600)
        self.spin_duration.setValue(10)
        dur_row.addWidget(self.spin_duration)
        rec_layout.addLayout(dur_row)

        self.btn_record = QPushButton("Iniciar grabación")
        self.btn_record.setMinimumHeight(44)
        self.btn_record.setEnabled(False)
        self.btn_record.setStyleSheet(
            "QPushButton { font-size: 14px; font-weight: bold; }"
        )
        rec_layout.addWidget(self.btn_record)

        self.lbl_rec_banner = QLabel("Listo para grabar")
        self.lbl_rec_banner.setAlignment(Qt.AlignCenter)
        banner_font = QFont()
        banner_font.setPointSize(11)
        banner_font.setBold(True)
        self.lbl_rec_banner.setFont(banner_font)
        self.lbl_rec_banner.setStyleSheet(
            "padding: 8px; border-radius: 4px; background-color: #ecf0f1; color: #2c3e50;"
        )
        rec_layout.addWidget(self.lbl_rec_banner)

        left_panel.addWidget(rec_group)

        # 4. Grupo Métricas y Pérdidas
        stats_group = QGroupBox("4. Calidad de recepción (100 Hz)")
        stats_layout = QVBoxLayout(stats_group)

        self.lbl_rate = QLabel("Frecuencia real: 0.0 Hz")
        self.lbl_session_loss = QLabel("Pérdidas sesión: 0 (0.00%)")
        self.lbl_rec_loss = QLabel("Pérdidas grabación: 0 (0.00%)")
        self.lbl_rec_loss.setStyleSheet("font-weight: bold;")

        stats_layout.addWidget(self.lbl_rate)
        stats_layout.addWidget(self.lbl_session_loss)
        stats_layout.addWidget(self.lbl_rec_loss)
        left_panel.addWidget(stats_group)

        # 5. Registro de archivos guardados / eventos
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Registro de sesiones y archivos guardados...")
        left_panel.addWidget(self.log_box, 1)

        # --- Panel derecho: 3 gráficas en tiempo real ---
        plot_panel = QVBoxLayout()
        main_layout.addLayout(plot_panel, 1)

        colors = [
            pg.mkPen("#e74c3c", width=1.5),  # X: Rojo
            pg.mkPen("#2ecc71", width=1.5),  # Y: Verde
            pg.mkPen("#3498db", width=1.5),  # Z: Azul
        ]

        self.curves = []
        plot_configs = [
            ("Acelerómetro", "m/s²", ["accX", "accY", "accZ"]),
            ("Giroscopio", "deg/s", ["gyrX", "gyrY", "gyrZ"]),
            ("Magnetómetro", "uT", ["magX", "magY", "magZ"]),
        ]

        for title, units, names in plot_configs:
            pw = pg.PlotWidget(title=f"{title} ({units})")
            pw.showGrid(x=True, y=True, alpha=0.3)
            pw.setLabel("left", units)
            pw.setLabel("bottom", "Tiempo", units="s")
            pw.addLegend(offset=(10, 10))
            pw.setMouseEnabled(x=False, y=True)
            for idx, axis_name in enumerate(names):
                curve = pw.plot(self.plot_x, np.zeros(PLOT_WINDOW_SAMPLES), pen=colors[idx], name=axis_name)
                self.curves.append(curve)
            plot_panel.addWidget(pw)

    def _connect_signals(self):
        self.btn_scan.clicked.connect(self._on_scan_clicked)
        self.btn_connect.clicked.connect(self._on_connect_clicked)
        self.btn_pause.clicked.connect(self._on_pause_clicked)
        self.label_combo.currentTextChanged.connect(self._update_sample_counter)
        self.btn_add_label.clicked.connect(self._on_add_label)
        self.new_label_input.returnPressed.connect(self._on_add_label)
        self.btn_folder.clicked.connect(self._on_choose_folder)
        self.btn_record.clicked.connect(self._on_record_clicked)

        self.ble.scan_finished.connect(self._on_scan_finished)
        self.ble.connected.connect(self._on_ble_connected)
        self.ble.disconnected.connect(self._on_ble_disconnected)
        self.ble.status_error.connect(self._log)

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.append(f"[{ts}] {msg}")

    def _update_sample_counter(self):
        label = self.label_combo.currentText()
        label_count = 0
        total_count = 0
        if os.path.isdir(self.output_dir):
            prefix = f"{label}."
            for fname in os.listdir(self.output_dir):
                if fname.endswith(".json"):
                    total_count += 1
                    if fname.startswith(prefix):
                        label_count += 1
        self.lbl_sample_count.setText(
            f"Muestras de '{label}': {label_count}  (Total carpeta: {total_count})"
        )

    # --- Eventos BLE ---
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
        has_devices = len(devices) > 0
        self.btn_connect.setEnabled(has_devices or self.is_connected)
        self._log(f"Escaneo finalizado: {len(devices)} dispositivo(s) encontrado(s).")

    def _on_connect_clicked(self):
        if self.is_connected:
            if self.state == "RECORDING":
                self._finish_recording(reason="desconexión manual")
            elif self.state == "COUNTDOWN":
                self._cancel_countdown()
            self.ble.disconnect_device()
            return

        data = self.device_combo.currentData()
        if not data:
            return
        name, addr = data
        self.btn_connect.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.lbl_conn_status.setText(f"Estado: Conectando a {name}...")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #d35400;")
        self.ble.connect_device(name, addr)

    def _on_ble_connected(self, name: str, addr: str):
        self.is_connected = True
        self.is_paused = False
        self.connected_address = addr
        self.stream_expected_seq = None
        self.session_received = 0
        self.session_lost = 0
        self.rate_window_times.clear()

        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Desconectar")
        self.btn_scan.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("Pausar envío")
        self.btn_record.setEnabled(True)

        self.lbl_conn_status.setText(f"Estado: Conectado ({name} | {addr})")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #27ae60;")
        self._log(f"Conectado a {name} ({addr}). Recibiendo 9 ejes a 100 Hz.")

    def _on_ble_disconnected(self):
        if self.state == "RECORDING":
            self._finish_recording(reason="desconexión BLE inesperada")
        elif self.state == "COUNTDOWN":
            self._cancel_countdown()

        self.is_connected = False
        self.is_paused = False
        self.connected_address = ""
        self.stream_expected_seq = None

        self.btn_connect.setText("Conectar")
        self.btn_connect.setEnabled(self.device_combo.count() > 0)
        self.btn_scan.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("Pausar envío")
        self.btn_record.setEnabled(False)

        self.lbl_conn_status.setText("Estado: Desconectado")
        self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #c0392b;")
        self._log("Dispositivo BLE desconectado.")

    def _on_pause_clicked(self):
        if not self.is_connected or self.state != "IDLE":
            return
        if not self.is_paused:
            self.is_paused = True
            self.ble.send_command(CMD_STREAM_PAUSE)
            self.btn_pause.setText("Reanudar envío")
            self.lbl_conn_status.setText(f"Estado: Envío pausado ({self.connected_address})")
            self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #b7950b;")
            self._log("Envío BLE pausado (LED amarillo).")
        else:
            self.is_paused = False
            self.stream_expected_seq = None  # No contar la pausa como pérdida
            self.ble.send_command(CMD_STREAM_ON)
            self.btn_pause.setText("Pausar envío")
            self.lbl_conn_status.setText(f"Estado: Conectado ({self.connected_address})")
            self.lbl_conn_status.setStyleSheet("font-weight: bold; color: #27ae60;")
            self._log("Envío BLE reanudado (LED verde).")

    # --- Etiquetas y carpeta ---
    def _on_add_label(self):
        raw = self.new_label_input.text().strip()
        # Saneamiento: sin puntos ni caracteres prohibidos en Windows para no romper "Infer from filename"
        clean = re.sub(r"[^A-Za-z0-9_\-]", "_", raw).strip("_")
        if not clean:
            return
        existing = [self.label_combo.itemText(i) for i in range(self.label_combo.count())]
        if clean not in existing:
            self.label_combo.addItem(clean)
            self._log(f"Etiqueta añadida: '{clean}'")
        self.label_combo.setCurrentText(clean)
        self.new_label_input.clear()

    def _on_choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Seleccionar carpeta de salida", self.output_dir)
        if folder:
            self.output_dir = folder
            self.lbl_folder.setText(self.output_dir)
            self._update_sample_counter()
            self._log(f"Carpeta de guardado: {self.output_dir}")

    # --- Máquina de estados de grabación ---
    def _set_controls_locked(self, locked: bool):
        self.btn_pause.setEnabled(not locked and self.is_connected)
        self.label_combo.setEnabled(not locked)
        self.new_label_input.setEnabled(not locked)
        self.btn_add_label.setEnabled(not locked)
        self.spin_countdown.setEnabled(not locked)
        self.spin_duration.setEnabled(not locked)
        self.btn_folder.setEnabled(not locked)

    def _on_record_clicked(self):
        if not self.is_connected:
            return

        if self.state == "IDLE":
            # Si estaba pausado, reanudar automáticamente antes de empezar
            if self.is_paused:
                self.is_paused = False
                self.stream_expected_seq = None
                self.btn_pause.setText("Pausar envío")
                self.ble.send_command(CMD_STREAM_ON)

            self.rec_label = self.label_combo.currentText()
            self.rec_duration_target = self.spin_duration.value()
            self.rec_target_samples = self.rec_duration_target * SAMPLE_RATE_HZ
            cd_seconds = self.spin_countdown.value()

            self._set_controls_locked(True)

            if cd_seconds > 0:
                self.state = "COUNTDOWN"
                self.countdown_remaining = cd_seconds
                self.btn_record.setText("Cancelar cuenta atrás")
                self._update_banner(f"Preparando... {self.countdown_remaining} s", "#f39c12", "#ffffff")
                self.countdown_timer.start()
            else:
                self._start_recording()

        elif self.state == "COUNTDOWN":
            self._cancel_countdown()

        elif self.state == "RECORDING":
            self._finish_recording(reason="parada manual")

    def _on_countdown_tick(self):
        self.countdown_remaining -= 1
        if self.countdown_remaining > 0:
            self._update_banner(f"Preparando... {self.countdown_remaining} s", "#f39c12", "#ffffff")
        else:
            self.countdown_timer.stop()
            self._start_recording()

    def _cancel_countdown(self):
        self.countdown_timer.stop()
        self.state = "IDLE"
        self._set_controls_locked(False)
        self.btn_record.setText("Iniciar grabación")
        self._update_banner("Cuenta atrás cancelada", "#ecf0f1", "#2c3e50")

    def _start_recording(self):
        self.state = "RECORDING"
        self.rec_values = []
        self.rec_expected_seq = None
        self.rec_received = 0
        self.rec_lost = 0
        self.rec_last_sample = None
        self.rec_start_mono = time.monotonic()

        self.ble.send_command(CMD_REC_START)
        self.btn_record.setText("Detener grabación")
        self.lbl_rec_loss.setText("Pérdidas grabación: 0 (0.00%)")
        self._update_banner(f"GRABANDO '{self.rec_label}'...", "#c0392b", "#ffffff")
        dur_txt = f"{self.rec_duration_target} s" if self.rec_duration_target > 0 else "manual"
        self._log(f"Iniciada grabación -> etiqueta='{self.rec_label}', duración={dur_txt}")

    def _finish_recording(self, reason: str):
        if self.state != "RECORDING":
            return
        self.state = "IDLE"
        if self.is_connected:
            self.ble.send_command(CMD_REC_STOP)

        self._set_controls_locked(False)
        self.btn_record.setText("Iniciar grabación")

        total_expected = self.rec_received + self.rec_lost
        loss_pct = (self.rec_lost / total_expected * 100.0) if total_expected > 0 else 0.0
        self.lbl_rec_loss.setText(f"Pérdidas grabación: {self.rec_lost} ({loss_pct:.2f}%)")

        if not self.rec_values:
            self._update_banner("Sin muestras recibidas (no guardado)", "#7f8c8d", "#ffffff")
            self._log(f"Grabación detenida ({reason}): 0 muestras recibidas.")
            return

        filepath = self._save_edge_impulse_json()
        self._update_sample_counter()
        filename = os.path.basename(filepath)
        dur_real = len(self.rec_values) / SAMPLE_RATE_HZ

        if self.rec_lost > 0:
            self._update_banner(
                f"Guardado con pérdidas: {self.rec_lost} ({loss_pct:.2f}%)", "#e67e22", "#ffffff"
            )
        else:
            self._update_banner(
                f"Guardado OK ({len(self.rec_values)} muestras, 0% pérdidas)", "#27ae60", "#ffffff"
            )

        self._log(
            f"Guardado ({reason}): {filename} | {len(self.rec_values)} muestras ({dur_real:.2f} s) | "
            f"Pérdidas: {self.rec_lost} ({loss_pct:.2f}%)"
        )

    def _save_edge_impulse_json(self) -> str:
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        filename = f"{self.rec_label}.{timestamp_str}.json"
        filepath = os.path.join(self.output_dir, filename)

        payload_doc = {
            "protected": {
                "ver": "v1",
                "alg": "none",
            },
            "signature": "0" * 64,
            "payload": {
                "device_name": self.connected_address or "ARDUINO_NANO33BLE",
                "device_type": "ARDUINO_NANO33BLE",
                "interval_ms": INTERVAL_MS,
                "sensors": [
                    {"name": "accX", "units": "m/s2"},
                    {"name": "accY", "units": "m/s2"},
                    {"name": "accZ", "units": "m/s2"},
                    {"name": "gyrX", "units": "deg/s"},
                    {"name": "gyrY", "units": "deg/s"},
                    {"name": "gyrZ", "units": "deg/s"},
                    {"name": "magX", "units": "uT"},
                    {"name": "magY", "units": "uT"},
                    {"name": "magZ", "units": "uT"},
                ],
                "values": self.rec_values,
            },
        }

        os.makedirs(self.output_dir, exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(payload_doc, f, separators=(",", ":"))
        return filepath

    def _update_banner(self, text: str, bg_hex: str, fg_hex: str):
        self.lbl_rec_banner.setText(text)
        self.lbl_rec_banner.setStyleSheet(
            f"padding: 8px; border-radius: 4px; background-color: {bg_hex}; color: {fg_hex};"
        )

    # --- Procesado de paquetes y actualización de gráficas (20 FPS) ---
    def _process_incoming_data(self):
        new_samples_for_plot = []
        now_mono = time.monotonic()

        while True:
            try:
                start_seq, _start_ms, samples, arrival_mono = self.data_queue.get_nowait()
            except queue.Empty:
                break

            # 1. Control de pérdidas de sesión en vivo
            if self.stream_expected_seq is not None and start_seq > self.stream_expected_seq:
                self.session_lost += start_seq - self.stream_expected_seq
            self.session_received += len(samples)
            self.stream_expected_seq = start_seq + len(samples)
            self.rate_window_times.append((arrival_mono, len(samples)))

            new_samples_for_plot.extend(samples)

            # 2. Captura para archivo si estamos grabando
            if self.state == "RECORDING":
                self._append_recording_packet(start_seq, samples)
                if self.rec_target_samples > 0 and len(self.rec_values) >= self.rec_target_samples:
                    self._finish_recording(reason="duración completada")

        # Seguridad: cerrar grabación por tiempo límite si el enlace BLE se congeló
        if self.state == "RECORDING":
            elapsed = now_mono - self.rec_start_mono
            if self.rec_duration_target > 0:
                self._update_banner(
                    f"GRABANDO '{self.rec_label}': {elapsed:.1f} / {self.rec_duration_target} s",
                    "#c0392b",
                    "#ffffff",
                )
                if elapsed >= self.rec_duration_target + 1.0:
                    self._finish_recording(reason="tiempo límite alcanzado")
            else:
                self._update_banner(
                    f"GRABANDO '{self.rec_label}': {elapsed:.1f} s (manual)",
                    "#c0392b",
                    "#ffffff",
                )

            rec_total = self.rec_received + self.rec_lost
            rec_pct = (self.rec_lost / rec_total * 100.0) if rec_total > 0 else 0.0
            self.lbl_rec_loss.setText(f"Pérdidas grabación: {self.rec_lost} ({rec_pct:.2f}%)")

        # 3. Actualizar métricas de tasa y pérdidas de sesión
        cutoff = now_mono - 2.0
        self.rate_window_times = [item for item in self.rate_window_times if item[0] >= cutoff]
        if len(self.rate_window_times) >= 2:
            dt = self.rate_window_times[-1][0] - self.rate_window_times[0][0]
            total_s = sum(c for _, c in self.rate_window_times[1:])
            hz = (total_s / dt) if dt > 0 else 0.0
        else:
            hz = 0.0
        self.lbl_rate.setText(f"Frecuencia real: {hz:.1f} Hz")

        sess_total = self.session_received + self.session_lost
        sess_pct = (self.session_lost / sess_total * 100.0) if sess_total > 0 else 0.0
        self.lbl_session_loss.setText(f"Pérdidas sesión: {self.session_lost} ({sess_pct:.2f}%)")

        # 4. Actualizar gráficas en lote (solo si entraron muestras nuevas)
        if new_samples_for_plot:
            arr = np.asarray(new_samples_for_plot, dtype=np.float32).T  # shape (9, N)
            n = arr.shape[1]
            if n >= PLOT_WINDOW_SAMPLES:
                self.plot_data[:, :] = arr[:, -PLOT_WINDOW_SAMPLES:]
            else:
                self.plot_data = np.roll(self.plot_data, -n, axis=1)
                self.plot_data[:, -n:] = arr

            for ch in range(9):
                self.curves[ch].setData(self.plot_x, self.plot_data[ch])

    def _append_recording_packet(self, start_seq: int, samples: list[tuple[float, ...]]):
        # Si hay salto de secuencia dentro de la grabación, interpolar linealmente el hueco
        if self.rec_expected_seq is not None and start_seq > self.rec_expected_seq:
            gap = start_seq - self.rec_expected_seq
            if self.rec_target_samples > 0:
                remaining = self.rec_target_samples - len(self.rec_values)
                gap_to_fill = min(gap, max(0, remaining))
            else:
                gap_to_fill = gap

            if gap_to_fill > 0 and self.rec_last_sample is not None:
                first_new = samples[0]
                for step in range(1, gap_to_fill + 1):
                    alpha = step / (gap + 1)
                    interp = [
                        round(self.rec_last_sample[c] + alpha * (first_new[c] - self.rec_last_sample[c]), 4)
                        for c in range(9)
                    ]
                    self.rec_values.append(interp)
                self.rec_lost += gap_to_fill

        # Añadir las muestras recibidas (recortando si se alcanza la duración exacta)
        for s in samples:
            if self.rec_target_samples > 0 and len(self.rec_values) >= self.rec_target_samples:
                break
            rounded = [round(v, 4) for v in s]
            self.rec_values.append(rounded)
            self.rec_last_sample = rounded
            self.rec_received += 1

        self.rec_expected_seq = start_seq + len(samples)

    def closeEvent(self, event):
        if self.state == "RECORDING":
            self._finish_recording(reason="cierre de aplicación")
        self.ui_timer.stop()
        self.countdown_timer.stop()
        self.ble.shutdown()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())