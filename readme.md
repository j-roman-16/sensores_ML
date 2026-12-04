# Sensores Inteligentes — Machine Learning Embebido (`sensores_ML`)

Repositorio de la asignatura **Sensores Inteligentes** (*Redes de Sensores Electrónicos*) del Máster Universitario en Ingeniería Electrónica de la Universidad de Zaragoza (Unizar).

Este repositorio reúne el desarrollo de las prácticas de laboratorio de *Machine Learning* embebido con **Edge Impulse**, así como el proyecto principal de la asignatura, **GYMtector**.

---

## Estructura del repositorio

```text
sensores_ML/
├── p1-a/          # Práctica 1 (Fase A): Reconocimiento de palabra clave (Audio / Edge Impulse)
├── p1-b/          # Práctica 1 (Fase B): Clasificación de inclinaciones con IMU (Roll, Pitch, Yaw)
├── GYMtector/     # Proyecto principal: Clasificación de ejercicios de gimnasio con IMU y TinyML
├── .gitignore
└── readme.md
```

> **Nota:** Este archivo ofrece una visión general del repositorio. Dentro de cada carpeta encontrarás un archivo `readme.md` dedicado que detalla en profundidad la metodología, el hardware, el código y las instrucciones de ejecución correspondientes.

---

## Contenido por carpeta

### 1. [P1-A](./p1-a/) — Práctica 1 (Fase A): Reconocimiento de voz (Keyword Spotting)
Primera parte de la práctica de introducción al desarrollo de *Machine Learning* embebido con **Edge Impulse**.
* **Objetivo:** Generar una base de datos de audio y entrenar un modelo neuronal capaz de reconocer una palabra clave específica (nombre propio).
* **Despliegue:** Implementación del modelo entrenado en microcontrolador (Arduino Nano 33 BLE Sense) para encender un LED al detectar la palabra objetivo en tiempo real.

### 2. [P2-B](./p1-b/) — Práctica 1 (Fase B): Reconocimiento de inclinaciones (IMU)
Segunda parte de la práctica de laboratorio centrada en el procesamiento de señales inerciales.
* **Objetivo:** Recopilar datos del sensor inercial (IMU) y entrenar un modelo en Edge Impulse (optimizable mediante *EON Tuner*) para clasificar distintas orientaciones del microcontrolador (*Roll*, *Pitch* y *Yaw*, tanto positivos como negativos).
* **Despliegue:** Ejecución en el microcontrolador asignando un color específico en el LED RGB integrado para cada una de las 6 posiciones detectadas.

### 3. [GYMtector](./GYMtector/) — Proyecto Principal: Clasificación de Ejercicios de Gimnasio
Proyecto principal de la asignatura orientado al reconocimiento automático de ejercicios de fuerza de tren superior mediante un dispositivo *wearable* con IMU y *TinyML*.
* **Contenido:** Incluye la documentación de las distintas fases de investigación y desarrollo, así como los módulos de **Implementación** (adquisición de muestras vía BLE entre Arduino Nano 33 BLE Sense y PC Windows en formato JSON para Edge Impulse) e **Inferencia** (ejecución del modelo embebido y envío de predicciones en tiempo real por BLE).

---

## Tecnologías principales

* **Plataforma TinyML:** [Edge Impulse](https://www.edgeimpulse.com/)
* **Hardware:** Microcontrolador basados en Nordic (Arduino Nano 33 BLE Sense) con sensores integrados (micrófono PDM e IMU).
* **Comunicación y soporte:** Bluetooth Low Energy (BLE), Arduino y Python.
* 