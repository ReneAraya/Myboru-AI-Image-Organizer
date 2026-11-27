# Validación facial de Myboru 3.4.2

## Procedencia y requisitos

YuNet 2023mar ocupa 232.589 bytes y SFace 2021dec ocupa 38.696.353 bytes. Los SHA-256 del código coinciden con los punteros Git LFS oficiales. Los pesos usan MIT y Apache 2.0, respectivamente. OpenCV CPU 4.14.0.94 para Windows x64 pesa 41.028.030 bytes. El total para instalar es 79.956.972 bytes. [YuNet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) · [SFace](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) · [OpenCV CPU](https://pypi.org/project/opencv-python-headless/4.14.0.94/)

Con autorización explícita se instaló únicamente `opencv-python-headless==4.14.0.94` en la `.venv` y los dos pesos oficiales en `data/models/opencv-yunet-sface`. Se verificaron los SHA-256 antes de instalar y se volvieron a leer los pesos instalados con el verificador de Myboru. El inventario de paquetes conservó todas las versiones previas, incluidas CPython 3.14.3, NumPy 2.5.5 y PySide6 6.12.0. `pip check` confirmó que los requisitos instalados son compatibles. [Preparación de la distribución](distribucion-windows.md)

## Validación offline

Después de la instalación local, se puede ejecutar la prueba mínima de CPU y cero rostros con una imagen de color liso generada durante la prueba:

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

## Resultados con los pesos oficiales

YuNet y SFace se ejecutaron en CPU con DNS y conexiones bloqueados en el proceso. La prueba usó nueve imágenes de personas ficticias generadas para la validación, incluidos cambios de ángulo e iluminación, un cosplay, una imagen de grupo y una persona desconocida. En un proceso separado, YuNet devolvió cero detecciones para un fondo liso.

| Comprobación | Resultado |
| --- | --- |
| Rostros detectados y con embedding normalizado de 128 valores | 10 de 10 esperados. La imagen de grupo aportó dos. |
| Agrupación inicial | Dos pares coherentes en grupos separados, sin grupos mixtos. |
| Similitud coseno de referencias | 0,715–0,815 en dos pares de la misma persona ficticia y 0,176–0,335 en cuatro pares de personas distintas. |
| Reconocimiento posterior | 1 de 5 coincidencias esperadas aceptada automáticamente y 4 enviadas a revisión. Cero nombres incorrectos. La persona desconocida quedó sin asignación. |
| Persistencia y filtro | Se reabrió SQLite, el lote interrumpido reutilizó una imagen y los filtros de Biblioteca y Organización devolvieron las asociaciones guardadas. Se verificaron los hashes de las imágenes de entrada. |

Mediciones en Intel Core i3-10105F con 16 GB de RAM para imágenes de aproximadamente 418 × 418 px:

| Fase por imagen | Mediana | Máximo |
| --- | ---: | ---: |
| Detección | 9,99 ms | 19,83 ms |
| Extracción | 12,44 ms | 53,36 ms |
| Comparación | 0,18 ms | 0,61 ms |
| Total | 32,02 ms | 404,83 ms |

El máximo total incluye el arranque en frío del motor. El lote de cuatro referencias tomó **0,505 s**. El lote reanudado, con cuatro imágenes nuevas y una ya guardada, tomó **0,345 s**. El pico de memoria residente del proceso fue **245,4 MiB**. Las 14 regresiones faciales, de filtros y aprovisionamiento pasaron.

Se conservó el criterio de reconocimiento. Las mediciones usan inferencias reales sobre imágenes ficticias de una sola serie generada. Quedan pendientes la calibración con fotografías reales representativas y el arranque del paquete `onedir` en una instalación limpia de Windows. La rueda instalada es CPU. El desarrollo se realizó con catálogos temporales.
