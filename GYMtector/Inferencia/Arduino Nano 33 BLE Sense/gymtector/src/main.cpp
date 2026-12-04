#include <ArduinoBLE.h>
#include <Arduino_LSM9DS1.h>
#include <GYMtector_inferencing.h>
#include <strings.h>

// --- Configuración de muestreo e inferencia ---
constexpr float CONVERT_G_TO_MS2 = 9.80665f;
constexpr uint32_t SAMPLE_PERIOD_US = (uint32_t)EI_CLASSIFIER_INTERVAL_MS * 1000UL;   // 10000 us (100 Hz)
constexpr size_t AXES_PER_FRAME = EI_CLASSIFIER_RAW_SAMPLES_PER_FRAME;                // 6 ejes
constexpr size_t WINDOW_FRAMES = EI_CLASSIFIER_DSP_INPUT_FRAME_SIZE / AXES_PER_FRAME; // 200 muestras (2 s)
constexpr size_t INFERENCE_STEP_FRAMES = 50;                                          // 50 muestras = 500 ms (2 Hz)
constexpr float DEFAULT_THRESHOLD = 0.60f;

// --- UUIDs BLE ---
const char *DEVICE_NAME = "GYMtector";
const char *SERVICE_UUID = "19b20000-e8f2-537e-4f6c-d104768a1214";
const char *INFER_CHAR_UUID = "19b20001-e8f2-537e-4f6c-d104768a1214";
const char *THRESH_CHAR_UUID = "19b20002-e8f2-537e-4f6c-d104768a1214";

// --- IDs de clase (coinciden con la app en Python) ---
constexpr uint8_t CLASS_BICEPS = 0;
constexpr uint8_t CLASS_CHEST = 1;
constexpr uint8_t CLASS_TRICEPS = 2;
constexpr uint8_t CLASS_IDLE = 3;
constexpr uint8_t CLASS_UNKNOWN = 255;

// --- Paquete binario BLE (29 bytes cada 500 ms) ---
struct __attribute__((packed)) InferencePacket
{
  uint32_t seq;
  uint32_t timestampMs;
  float probBiceps;
  float probChest;
  float probTriceps;
  float probIdle;
  uint8_t predictedClass;
  uint16_t dspMs;
  uint16_t classMs;
};

BLEService inferService(SERVICE_UUID);
BLECharacteristic inferChar(INFER_CHAR_UUID, BLENotify, sizeof(InferencePacket), true);
BLEByteCharacteristic threshChar(THRESH_CHAR_UUID, BLEWrite | BLEWriteWithoutResponse);

// --- Mapeo dinámico de los ejes requeridos por el modelo ---
constexpr size_t MAX_IMU_AXES = 9;
const char *imuAxisNames[MAX_IMU_AXES] = {
    "accX", "accY", "accZ",
    "gyrX", "gyrY", "gyrZ",
    "magX", "magY", "magZ"};
float imuLatest[MAX_IMU_AXES] = {0};
int8_t modelAxes[MAX_IMU_AXES];
size_t modelAxisCount = 0;

// --- Buffers de ventana deslizante ---
static float ringBuffer[EI_CLASSIFIER_DSP_INPUT_FRAME_SIZE];
static float inferBuffer[EI_CLASSIFIER_DSP_INPUT_FRAME_SIZE];

size_t ringWriteFrame = 0;
size_t filledFrames = 0;
size_t framesSinceInfer = 0;
uint32_t nextSampleUs = 0;
uint32_t inferSeq = 0;
float confidenceThresh = DEFAULT_THRESHOLD;
bool wasConnected = false;

// --- LED RGB integrado (activo en LOW) ---
void setRgbLed(bool r, bool g, bool b)
{
  digitalWrite(LEDR, r ? LOW : HIGH);
  digitalWrite(LEDG, g ? LOW : HIGH);
  digitalWrite(LEDB, b ? LOW : HIGH);
}

void setLedForClass(uint8_t cls)
{
  switch (cls)
  {
  case CLASS_BICEPS:
    setRgbLed(true, false, false);
    break; // Rojo: biceps
  case CLASS_CHEST:
    setRgbLed(false, true, false);
    break; // Verde: chest
  case CLASS_TRICEPS:
    setRgbLed(false, false, true);
    break; // Azul: triceps
  case CLASS_IDLE:
    setRgbLed(true, true, true);
    break; // Blanco: idle
  default:
    setRgbLed(false, false, false);
    break; // Apagado: desconocido
  }
}

bool parseModelAxes(const char *axesString)
{
  char *copy = (char *)ei_malloc(strlen(axesString) + 1);
  if (!copy)
    return false;
  strcpy(copy, axesString);

  modelAxisCount = 0;
  char *token = strtok(copy, "+ ");
  while (token != nullptr)
  {
    int8_t found = -1;
    for (size_t i = 0; i < MAX_IMU_AXES; i++)
    {
      if (strcmp(token, imuAxisNames[i]) == 0)
      {
        found = (int8_t)i;
        break;
      }
    }
    if (found < 0 || modelAxisCount >= MAX_IMU_AXES)
    {
      ei_free(copy);
      return false;
    }
    modelAxes[modelAxisCount++] = found;
    token = strtok(nullptr, "+ ");
  }

  ei_free(copy);
  return (modelAxisCount == AXES_PER_FRAME);
}

void pollImuSensors()
{
  float x, y, z;
  if (IMU.accelerationAvailable())
  {
    IMU.readAcceleration(x, y, z);
    imuLatest[0] = x * CONVERT_G_TO_MS2;
    imuLatest[1] = y * CONVERT_G_TO_MS2;
    imuLatest[2] = z * CONVERT_G_TO_MS2;
  }
  if (IMU.gyroscopeAvailable())
  {
    IMU.readGyroscope(x, y, z);
    imuLatest[3] = x;
    imuLatest[4] = y;
    imuLatest[5] = z;
  }
  if (IMU.magneticFieldAvailable())
  {
    IMU.readMagneticField(x, y, z);
    imuLatest[6] = x;
    imuLatest[7] = y;
    imuLatest[8] = z;
  }
}

void runInferenceAndBroadcast()
{
  // Ordenar el buffer circular cronológicamente en inferBuffer
  size_t firstPartFrames = WINDOW_FRAMES - ringWriteFrame;
  size_t firstPartFloats = firstPartFrames * AXES_PER_FRAME;
  size_t secondPartFloats = ringWriteFrame * AXES_PER_FRAME;

  memcpy(inferBuffer, &ringBuffer[ringWriteFrame * AXES_PER_FRAME], firstPartFloats * sizeof(float));
  if (secondPartFloats > 0)
  {
    memcpy(&inferBuffer[firstPartFloats], ringBuffer, secondPartFloats * sizeof(float));
  }

  signal_t signal;
  if (numpy::signal_from_buffer(inferBuffer, EI_CLASSIFIER_DSP_INPUT_FRAME_SIZE, &signal) != 0)
  {
    return;
  }

  ei_impulse_result_t result = {0};
  if (run_classifier(&signal, &result, false) != EI_IMPULSE_OK)
  {
    return;
  }

  InferencePacket pkt = {0};
  pkt.seq = inferSeq++;
  pkt.timestampMs = millis();
  pkt.dspMs = (uint16_t)result.timing.dsp;
  pkt.classMs = (uint16_t)result.timing.classification;

  // Mapear probabilidades comparando por nombre de etiqueta
  for (size_t ix = 0; ix < EI_CLASSIFIER_LABEL_COUNT; ix++)
  {
    const char *lbl = result.classification[ix].label;
    float val = result.classification[ix].value;

    if (strcasecmp(lbl, "biceps") == 0)
    {
      pkt.probBiceps = val;
    }
    else if (strcasecmp(lbl, "chest") == 0)
    {
      pkt.probChest = val;
    }
    else if (strcasecmp(lbl, "triceps") == 0)
    {
      pkt.probTriceps = val;
    }
    else if (strcasecmp(lbl, "idle") == 0)
    {
      pkt.probIdle = val;
    }
  }

  // Determinar clase ganadora aplicando el umbral
  float probs[4] = {pkt.probBiceps, pkt.probChest, pkt.probTriceps, pkt.probIdle};
  uint8_t bestIdx = 0;
  float bestVal = probs[0];
  for (uint8_t i = 1; i < 4; i++)
  {
    if (probs[i] > bestVal)
    {
      bestVal = probs[i];
      bestIdx = i;
    }
  }
  pkt.predictedClass = (bestVal >= confidenceThresh) ? bestIdx : CLASS_UNKNOWN;

  // Actualizar LED RGB siempre (independiente de la conexión BLE)
  setLedForClass(pkt.predictedClass);

  // Enviar por BLE si hay un PC conectado y suscrito
  if (BLE.connected() && inferChar.subscribed())
  {
    inferChar.writeValue(reinterpret_cast<const uint8_t *>(&pkt), sizeof(InferencePacket));
  }

  // Salida opcional por Serial si está conectado al PC por USB
  if (Serial)
  {
    Serial.print("Seq=");
    Serial.print(pkt.seq);
    Serial.print(" | B=");
    Serial.print(pkt.probBiceps * 100.0f, 1);
    Serial.print("% C=");
    Serial.print(pkt.probChest * 100.0f, 1);
    Serial.print("% T=");
    Serial.print(pkt.probTriceps * 100.0f, 1);
    Serial.print("% I=");
    Serial.print(pkt.probIdle * 100.0f, 1);
    Serial.print("% | Pred=");
    Serial.print(pkt.predictedClass);
    Serial.print(" (DSP=");
    Serial.print(pkt.dspMs);
    Serial.print("ms, NN=");
    Serial.print(pkt.classMs);
    Serial.println("ms)");
  }
}

void setup()
{
  pinMode(LEDR, OUTPUT);
  pinMode(LEDG, OUTPUT);
  pinMode(LEDB, OUTPUT);
  pinMode(LED_BUILTIN, OUTPUT);
  setRgbLed(false, false, false);
  digitalWrite(LED_BUILTIN, LOW);

  Serial.begin(115200);

  if (!parseModelAxes(EI_CLASSIFIER_FUSION_AXES_STRING) || !IMU.begin())
  {
    while (true)
    {
      setRgbLed(true, false, false);
      delay(200);
      setRgbLed(false, false, false);
      delay(200);
    }
  }

  if (BLE.begin())
  {
    BLE.setLocalName(DEVICE_NAME);
    BLE.setDeviceName(DEVICE_NAME);
    BLE.setAdvertisedService(inferService);

    inferService.addCharacteristic(inferChar);
    inferService.addCharacteristic(threshChar);
    BLE.addService(inferService);

    threshChar.writeValue((uint8_t)(DEFAULT_THRESHOLD * 100.0f));
    BLE.advertise();
  }

  nextSampleUs = micros();
}

void loop()
{
  // Mantener BLE siempre activo sin bloquear la inferencia
  BLE.poll();

  bool connected = BLE.connected();
  if (connected != wasConnected)
  {
    wasConnected = connected;
    digitalWrite(LED_BUILTIN, connected ? HIGH : LOW); // LED naranja indica conexión BLE
    if (!connected)
    {
      BLE.advertise();
    }
  }

  // Permitir cambiar el umbral de confianza desde el PC (1..99 %)
  if (threshChar.written())
  {
    uint8_t pct = threshChar.value();
    if (pct >= 1 && pct <= 99)
    {
      confidenceThresh = pct / 100.0f;
    }
  }

  pollImuSensors();

  uint32_t nowUs = micros();
  if ((int32_t)(nowUs - nextSampleUs) >= 0)
  {
    nextSampleUs += SAMPLE_PERIOD_US;
    // Evitar ráfagas de muestras repetidas tras el tiempo de cómputo de la inferencia
    if ((int32_t)(nowUs - nextSampleUs) > (int32_t)SAMPLE_PERIOD_US)
    {
      nextSampleUs = nowUs + SAMPLE_PERIOD_US;
    }

    // Guardar muestra en el buffer circular
    size_t base = ringWriteFrame * AXES_PER_FRAME;
    for (size_t i = 0; i < AXES_PER_FRAME; i++)
    {
      ringBuffer[base + i] = imuLatest[modelAxes[i]];
    }

    ringWriteFrame = (ringWriteFrame + 1) % WINDOW_FRAMES;
    if (filledFrames < WINDOW_FRAMES)
    {
      filledFrames++;
    }
    framesSinceInfer++;

    // Lanzar inferencia cada 500 ms una vez llena la ventana inicial de 2 s
    if (filledFrames >= WINDOW_FRAMES && framesSinceInfer >= INFERENCE_STEP_FRAMES)
    {
      framesSinceInfer = 0;
      runInferenceAndBroadcast();
    }
  }
}