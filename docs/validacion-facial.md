# Validación facial de Myboru 3.4.2

## Procedencia y requisitos

YuNet 2023mar ocupa 232.589 bytes y SFace 2021dec ocupa 38.696.353 bytes. Los SHA-256 del código coinciden con los punteros Git LFS oficiales. Los pesos usan MIT y Apache 2.0, respectivamente. OpenCV CPU 4.14.0.94 para Windows x64 pesa 41.028.030 bytes. El total para instalar es 79.956.972 bytes. [YuNet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) · [SFace](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) · [OpenCV CPU](https://pypi.org/project/opencv-python-headless/4.14.0.94/)

La rueda CPU ya se comprobó de forma aislada con CPython 3.14.3, NumPy 2.5.5, PySide6 6.12.0, PyTorch 2.10.0 y ONNX Runtime 1.30.0. La activación requiere autorización explícita. El alcance propuesto conserva las versiones instaladas y coloca los pesos verificados en `data/models/opencv-yunet-sface`. El instalador `onedir` se prepara por separado en un entorno CPU limpio. [Preparación de la distribución](distribucion-windows.md)

## Validación offline

Después de la instalación local, se puede ejecutar la prueba mínima de CPU y cero rostros con una imagen de color liso generada en memoria:

```powershell
$env:PYTHONPATH = 'tests'
.\.venv\Scripts\python.exe -B -m validate_faces_live
```

Para una prueba de reconocimiento, añade `--manifest C:\ruta\muestras.json`. El manifiesto debe estar junto a los archivos que se autoriza leer. Usa alias de prueba y dos imágenes distintas con un solo rostro para cada persona de referencia. Reserva para las pruebas posteriores fotografías distintas de las referencias. Una muestra de una persona desconocida lleva `"expected": []`. Los escenarios admitidos son `frontal`, `angulo`, `iluminacion`, `cosplay`, `grupo`, `sin_clasificar` y `otra`.

```json
{
  "references": {"P1": ["ref1.jpg", "ref2.jpg"]},
  "probes": [
    {"file": "grupo.jpg", "faces": 2, "expected": ["P1"], "scenario": "grupo"},
    {"file": "cosplay.jpg", "faces": 1, "expected": ["P1"], "scenario": "cosplay"},
    {"file": "otra.jpg", "faces": 1, "expected": [], "scenario": "otra"}
  ]
}
```

El validador utiliza copias y un SQLite temporal dentro de `temp`. Bloquea DNS y conexiones desde el proceso. Comprueba embeddings normalizados, confirmación de referencias, interrupción y reanudación, búsqueda en ambas vistas, reapertura del catálogo e integridad de originales. Reporta solo métricas agregadas, incluidos tiempos por imagen y máximo de RAM del proceso. El recuento de detecciones y la atribución de nombres se evalúan por imagen. La revisión de la correspondencia de cada caja y la calibración de precisión requieren una muestra representativa validada manualmente.

## Estado previo a la activación

El validador pasó una ejecución integral con un adaptador simulado y datos generados para la prueba. Pasaron ocho regresiones dirigidas de reconocimiento, revisión, filtros, caché y aprovisionamiento. Quedan pendientes la autorización, la inferencia oficial, el rendimiento de CPU con los pesos y el arranque de una compilación `onedir` en Windows limpio. Las comparaciones de fotografía y cosplay requieren muestras autorizadas.
