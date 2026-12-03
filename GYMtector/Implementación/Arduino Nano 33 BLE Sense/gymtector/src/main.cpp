#include <ArduinoBLE.h>
#include <Arduino_LSM9DS1.h>

// --- Configuración de muestreo y empaquetado ---
constexpr uint32_t SAMPLE_PERIOD_US = 10000UL; // 100 Hz (10 ms)
constexpr uint8_t SAMPLES_PER_PACKET = 5;      // 20 notificaciones BLE / s
constexpr float G_TO_MS2 = 9.80665f;

// --- UUIDs BLE (deben coincidir con la app en Python) ---
const char *DEVICE_NAME = "Nano33IMU";
const char *SERVICE_UUID = "19b10000-e8f2-537e-4f6c-d104768a1214";
const char *DATA_CHAR_UUID = "19b10001-e8f2-537e-4f6c-d104768a1214";
const char *CTRL_CHAR_UUID = "19b10002-e8f2-537e-4f6c-d104768a1214";

// --- Comandos PC -> Arduino ---
constexpr uint8_t CMD_STREAM_ON = 0x01;
constexpr uint8_t CMD_STREAM_PAUSE = 0x02;
constexpr uint8_t CMD_REC_START = 0x03;
constexpr uint8_t CMD_REC_STOP = 0x04;

// --- Paquete binario (4 + 4 + 5 * 36 = 188 bytes) ---
struct __attribute__((packed)) ImuSample
{
  float ax, ay, az; // m/s^2
  float gx, gy, gz; // deg/s
  float mx, my, mz; // uT
};

struct __attribute__((packed)) ImuPacket
{
  uint32_t startSeq;
  uint32_t startMillis;
  ImuSample samples[SAMPLES_PER_PACKET];
};

BLEService imuService(SERVICE_UUID);
BLECharacteristic dataChar(DATA_CHAR_UUID, BLENotify, sizeof(ImuPacket), true);
BLEByteCharacteristic ctrlChar(CTRL_CHAR_UUID, BLEWrite | BLEWriteWithoutResponse);

// Últimas lecturas cacheadas (sample-and-hold para el magnetómetro a 20 Hz)
float lastAx = 0.0f, lastAy = 0.0f, lastAz = 0.0f;
float lastGx = 0.0f, lastGy = 0.0f, lastGz = 0.0f;
float lastMx = 0.0f, lastMy = 0.0f, lastMz = 0.0f;

// Estado operativo
bool isStreaming = true;
bool isRecording = false;
bool wasSubscribed = false;
uint32_t sampleSeq = 0;
uint8_t sampleIdx = 0;
uint32_t nextSampleUs = 0;

ImuPacket packet;

// El LED RGB del Nano 33 BLE Sense es activo en LOW
void setRgbLed(bool r, bool g, bool b)
{
  digitalWrite(LEDR, r ? LOW : HIGH);
  digitalWrite(LEDG, g ? LOW : HIGH);
  digitalWrite(LEDB, b ? LOW : HIGH);
}

void updateStatusLed(bool connected)
{
  if (!connected)
  {
    setRgbLed(false, false, true); // Azul: esperando conexión
  }
  else if (isRecording)
  {
    setRgbLed(true, false, false); // Rojo: grabando muestra
  }
  else if (!isStreaming)
  {
    setRgbLed(true, true, false); // Amarillo: envío pausado
  }
  else
  {
    setRgbLed(false, true, false); // Verde: conectado y enviando
  }
}

void pollSensors()
{
  float x, y, z;
  if (IMU.accelerationAvailable())
  {
    IMU.readAcceleration(x, y, z);
    lastAx = x * G_TO_MS2;
    lastAy = y * G_TO_MS2;
    lastAz = z * G_TO_MS2;
  }
  if (IMU.gyroscopeAvailable())
  {
    IMU.readGyroscope(x, y, z);
    lastGx = x;
    lastGy = y;
    lastGz = z;
  }
  if (IMU.magneticFieldAvailable())
  {
    IMU.readMagneticField(x, y, z);
    lastMx = x;
    lastMy = y;
    lastMz = z;
  }
}

void handleControlCommand(uint8_t cmd)
{
  switch (cmd)
  {
  case CMD_STREAM_ON:
    if (!isStreaming)
    {
      isStreaming = true;
      sampleIdx = 0;
      nextSampleUs = micros();
    }
    break;

  case CMD_STREAM_PAUSE:
    if (!isRecording)
    {
      isStreaming = false;
      sampleIdx = 0;
    }
    break;

  case CMD_REC_START:
    if (!isStreaming)
    {
      isStreaming = true;
      sampleIdx = 0;
      nextSampleUs = micros();
    }
    isRecording = true;
    break;

  case CMD_REC_STOP:
    isRecording = false;
    break;

  default:
    break;
  }
  updateStatusLed(true);
}

void setup()
{
  pinMode(LEDR, OUTPUT);
  pinMode(LEDG, OUTPUT);
  pinMode(LEDB, OUTPUT);
  setRgbLed(false, false, false);

  // Inicialización del IMU LSM9DS1 (Rev1)
  if (!IMU.begin())
  {
    while (true)
    {
      setRgbLed(true, false, false);
      delay(200);
      setRgbLed(false, false, false);
      delay(200);
    }
  }

  // Inicialización BLE
  if (!BLE.begin())
  {
    while (true)
    {
      setRgbLed(true, false, true);
      delay(200);
      setRgbLed(false, false, false);
      delay(200);
    }
  }

  BLE.setLocalName(DEVICE_NAME);
  BLE.setDeviceName(DEVICE_NAME);
  BLE.setAdvertisedService(imuService);

  imuService.addCharacteristic(dataChar);
  imuService.addCharacteristic(ctrlChar);
  BLE.addService(imuService);

  // Intervalo de conexión preferido (15 ms - 30 ms) para flujo estable a 20 pkt/s
  BLE.setConnectionInterval(12, 24);
  BLE.advertise();

  updateStatusLed(false);
}

void loop()
{
  BLEDevice central = BLE.central();

  if (central)
  {
    isStreaming = true;
    isRecording = false;
    wasSubscribed = false;
    sampleIdx = 0;
    updateStatusLed(true);

    while (central.connected())
    {
      BLE.poll();
      pollSensors();

      // Procesar comandos recibidos desde el PC
      if (ctrlChar.written())
      {
        handleControlCommand(ctrlChar.value());
      }

      bool subscribed = dataChar.subscribed();
      if (subscribed && !wasSubscribed)
      {
        // Arranque limpio al suscribirse el PC
        sampleIdx = 0;
        nextSampleUs = micros();
      }
      wasSubscribed = subscribed;

      if (isStreaming && subscribed)
      {
        uint32_t nowUs = micros();
        if ((int32_t)(nowUs - nextSampleUs) >= 0)
        {
          nextSampleUs += SAMPLE_PERIOD_US;
          // Evitar acumulación si hubo un retraso largo de BLE
          if ((int32_t)(nowUs - nextSampleUs) > 50000L)
          {
            nextSampleUs = nowUs + SAMPLE_PERIOD_US;
          }

          if (sampleIdx == 0)
          {
            packet.startSeq = sampleSeq;
            packet.startMillis = millis();
          }

          packet.samples[sampleIdx].ax = lastAx;
          packet.samples[sampleIdx].ay = lastAy;
          packet.samples[sampleIdx].az = lastAz;
          packet.samples[sampleIdx].gx = lastGx;
          packet.samples[sampleIdx].gy = lastGy;
          packet.samples[sampleIdx].gz = lastGz;
          packet.samples[sampleIdx].mx = lastMx;
          packet.samples[sampleIdx].my = lastMy;
          packet.samples[sampleIdx].mz = lastMz;

          sampleSeq++;
          sampleIdx++;

          if (sampleIdx >= SAMPLES_PER_PACKET)
          {
            dataChar.writeValue(reinterpret_cast<const uint8_t *>(&packet), sizeof(ImuPacket));
            sampleIdx = 0;
          }
        }
      }
    }

    // Al desconectarse el PC
    isStreaming = true;
    isRecording = false;
    wasSubscribed = false;
    sampleIdx = 0;
    updateStatusLed(false);
  }
}
