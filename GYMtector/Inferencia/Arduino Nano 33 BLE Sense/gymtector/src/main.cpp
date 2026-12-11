#include <ArduinoBLE.h>
#include <Arduino_LSM9DS1.h>
#include <GYMtector_inferencing.h>
#include <cstring>

// --- Configuración de muestreo e inferencia ---
constexpr float CONVERT_G_TO_MS2 = 9.80665f;
constexpr uint32_t SAMPLE_PERIOD_US = (uint32_t)EI_CLASSIFIER_INTERVAL_MS * 1000UL;   // 10000 us (100 Hz)
constexpr size_t AXES_PER_FRAME = EI_CLASSIFIER_RAW_SAMPLES_PER_FRAME;                // 6 ejes
constexpr size_t WINDOW_FRAMES = EI_CLASSIFIER_DSP_INPUT_FRAME_SIZE / AXES_PER_FRAME; // 200 muestras (2 s)
constexpr size_t INFERENCE_STEP_FRAMES = 50;                                          // 50 muestras = 500 ms (2 Hz)

// --- Parámetros por defecto (ajustables por BLE) ---
constexpr float DEFAULT_THRESHOLD = 0.60f;
constexpr uint8_t DEFAULT_N_ENTER = 3; // Ventanas seguidas para confirmar una clase nueva
constexpr uint8_t DEFAULT_N_EXIT = 2;  // Ventanas seguidas distintas para pasar a UNKNOWN
constexpr uint8_t MAX_HYST_COUNT = 20;

// --- UUIDs BLE ---
const char *DEVICE_NAME = "GYMtector";
const char *SERVICE_UUID = "19b20000-e8f2-537e-4f6c-d104768a1214";
const char *INFER_CHAR_UUID = "19b20001-e8f2-537e-4f6c-d104768a1214";
const char *THRESH_CHAR_UUID = "19b20002-e8f2-537e-4f6c-d104768a1214";
const char *N_ENTER_CHAR_UUID = "19b20003-e8f2-537e-4f6c-d104768a1214";
const char *N_EXIT_CHAR_UUID = "19b20004-e8f2-537e-4f6c-d104768a1214";

constexpr uint8_t CLASS_UNKNOWN = 255;

// --- Paquete binario BLE (54 bytes cada 500 ms para 10 clases) ---
// Formato Python struct: "<II10fBBHH"
struct __attribute__((packed)) InferencePacket
{
  uint32_t seq;
  uint32_t timestampMs;
  float probs[EI_CLASSIFIER_LABEL_COUNT]; // Orden alfabético de Edge Impulse (0..9)
  uint8_t rawClass;                       // Clase instantánea tras aplicar umbral
  uint8_t predictedClass;                 // Clase estabilizada tras histéresis asimétrica
  uint16_t dspMs;
  uint16_t classMs;
};

BLEService inferService(SERVICE_UUID);
BLECharacteristic inferChar(INFER_CHAR_UUID, BLENotify, sizeof(InferencePacket), true);
BLEByteCharacteristic threshChar(THRESH_CHAR_UUID, BLERead | BLEWrite | BLEWriteWithoutResponse);
BLEByteCharacteristic nEnterChar(N_ENTER_CHAR_UUID, BLERead | BLEWrite | BLEWriteWithoutResponse);
BLEByteCharacteristic nExitChar(N_EXIT_CHAR_UUID, BLERead | BLEWrite | BLEWriteWithoutResponse);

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
const char *classLabels[EI_CLASSIFIER_LABEL_COUNT] = {nullptr};

size_t ringWriteFrame = 0;
size_t filledFrames = 0;
size_t framesSinceInfer = 0;
uint32_t nextSampleUs = 0;
uint32_t inferSeq = 0;
bool wasConnected = false;

// --- Estado de configuración y filtro de histéresis asimétrica ---
float confidenceThresh = DEFAULT_THRESHOLD;
uint8_t enterCountN = DEFAULT_N_ENTER;
uint8_t exitCountN = DEFAULT_N_EXIT;

uint8_t stableClass = CLASS_UNKNOWN;
uint8_t candidateClass = CLASS_UNKNOWN;
uint8_t candidateStreak = 0;
uint8_t mismatchStreak = 0;

// --- LED RGB integrado (activo en LOW) ---
void setRgbLed(bool r, bool g, bool b)
{
  digitalWrite(LEDR, r ? LOW : HIGH);
  digitalWrite(LEDG, g ? LOW : HIGH);
  digitalWrite(LEDB, b ? LOW : HIGH);
}

void setLedForClass(uint8_t cls)
{
  if (cls == CLASS_UNKNOWN || cls >= EI_CLASSIFIER_LABEL_COUNT)
  {
    setRgbLed(false, false, false); // Apagado: desconocido / transición
    return;
  }

  const char *lbl = classLabels[cls];
  if (lbl != nullptr)
  {
    if (strncmp(lbl, "biceps", 6) == 0)
    {
      setRgbLed(true, false, false); // Rojo: biceps-*
    }
    else if (strncmp(lbl, "chest", 5) == 0)
    {
      setRgbLed(false, true, false); // Verde: chest-*
    }
    else if (strncmp(lbl, "triceps", 7) == 0)
    {
      setRgbLed(false, false, true); // Azul: triceps-*
    }
    else if (strncmp(lbl, "shoulder", 8) == 0)
    {
      setRgbLed(true, true, false); // Amarillo: shoulder-*
    }
    else if (strcmp(lbl, "idle") == 0)
    {
      setRgbLed(true, true, true); // Blanco: idle
    }
    else
    {
      setRgbLed(false, false, false);
    }
    return;
  }

  // Respaldo por índice alfabético estándar de las 10 clases
  if (cls <= 2)
  {
    setRgbLed(true, false, false); // 0..2: biceps-*
  }
  else if (cls <= 4)
  {
    setRgbLed(false, true, false); // 3..4: chest-*
  }
  else if (cls == 5)
  {
    setRgbLed(true, true, true); // 5: idle
  }
  else if (cls <= 7)
  {
    setRgbLed(true, true, false); // 6..7: shoulder-*
  }
  else
  {
    setRgbLed(false, false, true); // 8..9: triceps-*
  }
}

// --- Filtro de histéresis asimétrica ---
uint8_t applyAsymmetricHysteresis(uint8_t rawCls)
{
  // Caso 1: Actualmente en estado UNKNOWN -> requiere enterCountN seguidas de la misma clase
  if (stableClass == CLASS_UNKNOWN)
  {
    if (rawCls == CLASS_UNKNOWN)
    {
      candidateClass = CLASS_UNKNOWN;
      candidateStreak = 0;
    }
    else
    {
      if (rawCls == candidateClass)
      {
        candidateStreak++;
      }
      else
      {
        candidateClass = rawCls;
        candidateStreak = 1;
      }

      if (candidateStreak >= enterCountN)
      {
        stableClass = candidateClass;
        mismatchStreak = 0;
        candidateClass = CLASS_UNKNOWN;
        candidateStreak = 0;
      }
    }
    return stableClass;
  }

  // Caso 2: Ya hay una clase estable activa
  if (rawCls == stableClass)
  {
    // Se confirma la clase actual: reiniciar contadores de salida/cambio
    mismatchStreak = 0;
    candidateClass = CLASS_UNKNOWN;
    candidateStreak = 0;
    return stableClass;
  }

  // Llega una ventana distinta (otra clase o UNKNOWN)
  mismatchStreak++;

  if (rawCls != CLASS_UNKNOWN)
  {
    if (rawCls == candidateClass)
    {
      candidateStreak++;
    }
    else
    {
      candidateClass = rawCls;
      candidateStreak = 1;
    }
  }
  else
  {
    candidateClass = CLASS_UNKNOWN;
    candidateStreak = 0;
  }

  // Cambio directo si la nueva candidata alcanza N_entrada antes de salir
  if (candidateClass != CLASS_UNKNOWN && candidateStreak >= enterCountN)
  {
    stableClass = candidateClass;
    mismatchStreak = 0;
    candidateClass = CLASS_UNKNOWN;
    candidateStreak = 0;
  }
  // Caída a UNKNOWN si se acumulan N_salida ventanas seguidas distintas de la estable
  else if (mismatchStreak >= exitCountN)
  {
    stableClass = CLASS_UNKNOWN;
    mismatchStreak = 0;
    // Se conserva candidateClass y candidateStreak por si venía acumulando un nuevo ejercicio
  }

  return stableClass;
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

  // Copiar las 10 probabilidades y localizar la ganadora instantánea
  uint8_t bestIdx = 0;
  float bestVal = -1.0f;

  for (size_t ix = 0; ix < EI_CLASSIFIER_LABEL_COUNT; ix++)
  {
    classLabels[ix] = result.classification[ix].label;
    float val = result.classification[ix].value;
    pkt.probs[ix] = val;

    if (val > bestVal)
    {
      bestVal = val;
      bestIdx = (uint8_t)ix;
    }
  }

  pkt.rawClass = (bestVal >= confidenceThresh) ? bestIdx : CLASS_UNKNOWN;
  pkt.predictedClass = applyAsymmetricHysteresis(pkt.rawClass);

  // Actualizar LED RGB siempre con la clase estable (independiente de BLE)
  setLedForClass(pkt.predictedClass);

  // Enviar por BLE si hay un PC conectado y suscrito
  if (BLE.connected() && inferChar.subscribed())
  {
    inferChar.writeValue(reinterpret_cast<const uint8_t *>(&pkt), sizeof(InferencePacket));
  }

  // Salida compacta por Serial si está conectado al PC por USB
  if (Serial)
  {
    const char *rawName = (pkt.rawClass < EI_CLASSIFIER_LABEL_COUNT) ? classLabels[pkt.rawClass] : "UNKNOWN";
    const char *predName = (pkt.predictedClass < EI_CLASSIFIER_LABEL_COUNT) ? classLabels[pkt.predictedClass] : "UNKNOWN";

    Serial.print("Seq=");
    Serial.print(pkt.seq);
    Serial.print(" | Top=");
    Serial.print(classLabels[bestIdx]);
    Serial.print(" (");
    Serial.print(bestVal * 100.0f, 1);
    Serial.print("%) | Raw=");
    Serial.print(rawName);
    Serial.print(" | Stable=");
    Serial.print(predName);
    Serial.print(" [Nin=");
    Serial.print(enterCountN);
    Serial.print(", Nout=");
    Serial.print(exitCountN);
    Serial.print("] (DSP=");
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
    inferService.addCharacteristic(nEnterChar);
    inferService.addCharacteristic(nExitChar);
    BLE.addService(inferService);

    threshChar.writeValue((uint8_t)(DEFAULT_THRESHOLD * 100.0f));
    nEnterChar.writeValue(DEFAULT_N_ENTER);
    nExitChar.writeValue(DEFAULT_N_EXIT);
    BLE.advertise();
  }

  nextSampleUs = micros();
}

void loop()
{
  BLE.poll();

  bool connected = BLE.connected();
  if (connected != wasConnected)
  {
    wasConnected = connected;
    digitalWrite(LED_BUILTIN, connected ? HIGH : LOW);
    if (!connected)
    {
      BLE.advertise();
    }
  }

  // Actualizar umbral de confianza desde el PC (1..99 %)
  if (threshChar.written())
  {
    uint8_t pct = threshChar.value();
    if (pct >= 1 && pct <= 99)
    {
      confidenceThresh = pct / 100.0f;
    }
  }

  // Actualizar N_entrada desde el PC (1..20)
  if (nEnterChar.written())
  {
    uint8_t val = nEnterChar.value();
    if (val >= 1 && val <= MAX_HYST_COUNT)
    {
      enterCountN = val;
    }
  }

  // Actualizar N_salida desde el PC (1..20)
  if (nExitChar.written())
  {
    uint8_t val = nExitChar.value();
    if (val >= 1 && val <= MAX_HYST_COUNT)
    {
      exitCountN = val;
    }
  }

  pollImuSensors();

  uint32_t nowUs = micros();
  if ((int32_t)(nowUs - nextSampleUs) >= 0)
  {
    nextSampleUs += SAMPLE_PERIOD_US;
    if ((int32_t)(nowUs - nextSampleUs) > (int32_t)SAMPLE_PERIOD_US)
    {
      nextSampleUs = nowUs + SAMPLE_PERIOD_US;
    }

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

    if (filledFrames >= WINDOW_FRAMES && framesSinceInfer >= INFERENCE_STEP_FRAMES)
    {
      framesSinceInfer = 0;
      runInferenceAndBroadcast();
    }
  }
}
