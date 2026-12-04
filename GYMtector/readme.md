# GYMtector

**GYMtector** es un proyecto de sistema embebido basado en **Edge AI** para el reconocimiento de ejercicios de gimnasio mediante sensores inerciales (IMU). Este repositorio centraliza tanto el desarrollo técnico (adquisición de datos e inferencia en tiempo real sobre microcontrolador) como la documentación metodológica del Estado de la Cuestión (EdC).

---

## Estructura del Repositorio

```text
GYMtector/
├── Implementación/    # Códigos de adquisición de datos (Arduino + PC) y muestras grabadas
├── Inferencia/        # Códigos de inferencia del modelo Edge Impulse (Arduino + PC)
├── Paso 1/            # Definición del problema y protocolo PICOS
├── Paso 2/            # Búsqueda bibliográfica y cribado de artículos
├── Paso 3/            # Extracción y organización de datos
└── readme.md          # Documentación general del proyecto
```

> **Nota:** Actualmente el repositorio cuenta con las fases 1, 2 y 3 del estudio metodológico. El resto de las fases se irán añadiendo próximamente conforme avance el proyecto.

---

## Desarrollo Técnico (Edge AI)

El flujo técnico del proyecto se divide en dos directorios principales que cubren desde la captura de señales hasta la clasificación *offline* en el propio microcontrolador:

### [Implementación](./Implementación/)
Contiene todo lo necesario para la **adquisición de datos** y creación del *dataset*:
* **Hardware y conectividad:** Se utiliza un **Arduino Nano 33 BLE Sense** alimentado de forma autónoma mediante una *power bank* para permitir libertad de movimiento durante los ejercicios.
* **Transmisión y formato:** Los datos capturados por el sensor se envían vía **Bluetooth Low Energy (BLE)** a un PC con Windows.
* **Contenido de la carpeta:**
  * [Código para el Arduino Nano 33 BLE Sense](./Implementación/Arduino%20Nano%2033%20BLE%20Sense/gymtector/) (lectura del sensor y envío por BLE).
  * [Código para el PC Windows](./Implementación/PC%20Windows/) encargado de recibir los datos, etiquetarlos y estructurarlos en archivos `.json` listos para su posterior importación en **Edge Impulse**.
  * [Muestras grabadas](./Implementación/PC%20Windows/recordings/) durante las sesiones de captura.

### [Inferencia](./Inferencia/)
Contiene el despliegue y ejecución de la red neuronal entrenada previamente en **Edge Impulse**:
* **Funcionamiento:** La inferencia se ejecuta directamente en el **Arduino Nano 33 BLE Sense** (alimentado por *power bank*).
* **Monitorización:** Nuevamente mediante **BLE**, el Arduino transmite en tiempo real al PC Windows los **porcentajes de confianza** obtenidos en cada predicción.
* **Contenido de la carpeta:**
  * [Código para el Arduino Nano 33 BLE Sense](./Inferencia/Arduino%20Nano%2033%20BLE%20Sense/gymtector/) con el modelo integrado y transmisión BLE de resultados.
  * [Código para el PC Windows](./Inferencia/PC%20Windows/) para la recepción y visualización de las predicciones.

---

## Estado de la Cuestión (Fases de Investigación)

El análisis sistemático de la literatura sigue una metodología estructurada por pasos secuenciales:

* **[Paso 1](./Paso%201/) — Definición y Protocolo PICOS:** Planteamiento de la pregunta de investigación principal, tabla PICOS completa, definición de criterios de inclusión/exclusión, términos clave en inglés y justificación de la relevancia del tema.
* **[Paso 2](./Paso%202/) — Búsqueda y Cribado:** Documentación de las cadenas de búsqueda aplicadas en las bases de datos científicas, recuento de resultados obtenidos, hoja de cálculo de cribado y selección de artículos.
* **[Paso 3](./Paso%203/) — Extracción y Organización de Datos:** Recopilación sistemática y verificación de los parámetros clave (sensores, plataformas hardware, algoritmos, métricas y *datasets*) de los estudios seleccionados.
* **Próximas fases *(En desarrollo)*:** Próximamente se incorporarán las carpetas correspondientes a la evaluación de calidad, síntesis comparativa de resultados y redacción final del artículo.

---

## Tecnologías Principales

* **Hardware:** Arduino Nano 33 BLE Sense + Power Bank.
* **Comunicación:** Bluetooth Low Energy (BLE).
* **Machine Learning / Edge AI:** Edge Impulse.
* **Software de apoyo:** Scripts en Python para PC Windows.
