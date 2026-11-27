# Reconocimiento facial local en Myboru 3.4.0

## Modelos evaluados

| Opción | Código y pesos | Decisión |
| --- | --- | --- |
| OpenCV YuNet + SFace | [OpenCV Apache-2.0](https://github.com/opencv/opencv/blob/4.x/LICENSE), [YuNet MIT](https://github.com/opencv/opencv_zoo/blob/main/models/face_detection_yunet/LICENSE) y [SFace Apache-2.0](https://github.com/opencv/opencv_zoo/blob/main/models/face_recognition_sface/LICENSE) | Adaptador para YuNet 2023mar y SFace 2021dec. Detección y extracción ONNX en el mismo entorno local, con CPU y opción CUDA. Las licencias publicadas de ambos pesos son permisivas. |
| InsightFace SCRFD/RetinaFace + ArcFace | Código MIT y pesos oficiales preentrenados de uso no comercial. [Licencias de InsightFace](https://github.com/deepinsight/insightface#license) | Los pesos públicos evaluados restringen una futura distribución comercial. |
| dlib HOG/CNN + ResNet facial | Código Boost 1.0. El repositorio distribuye modelos con CC0 y avisa de restricciones de datos de entrenamiento para el predictor de 68 puntos. [Licencia de dlib](https://dlib.net/license.html) · [Modelos oficiales](https://github.com/davisking/dlib-models) | Opción local con CPU y CNN acelerable en compilaciones CUDA. Se priorizó el par ONNX para evitar otra cadena de compilación nativa en Windows. |

## Uso en Windows

1. Prepara explícitamente el entorno opcional `faces` de Myboru para CPU. El paquete `opencv-python-headless` ofrece ruedas para Windows que usan CPU. Para la RTX 2060, la opción **Preferir CUDA** requiere una compilación de OpenCV con DNN CUDA, CUDA y cuDNN compatibles. Si OpenCV no anuncia un destino CUDA o falla al abrir los modelos en ese destino, se abre el motor de CPU. La opción **CPU** está disponible siempre que OpenCV esté instalado. [Paquetes de OpenCV para Python](https://github.com/opencv/opencv-python)
2. En **Etiquetas → Rostros → Importar pesos locales…**, elige los archivos oficiales `face_detection_yunet_2023mar.onnx` y `face_recognition_sface_2021dec.onnx`. El importador verifica tamaños y SHA-256 y guarda el par en `data/models/opencv-yunet-sface`. El cargador vuelve a verificar ambos archivos antes de entregarlos en memoria a OpenCV. [YuNet](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) · [SFace](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface)
3. Selecciona las imágenes en Biblioteca, Organización o ambas. En **Rostros**, elige el alcance y pulsa **Analizar rostros…**. La confirmación muestra cuántos archivos de Vida real o Sin clasificar son elegibles y cuántos se omiten. La operación respeta la selección con cualquier perfil activo.
4. El análisis se ejecuta en segundo plano. Muestra el progreso y los errores por archivo. Al cancelar se conserva el trabajo ya guardado. Al terminar se aplica la preferencia de sonido de Myboru.

## Detección, propuestas y persistencia

- Cada imagen se abre en modo lectura y se verifica contra la huella del catálogo. Se detectan cero o más rostros y se guardan las coordenadas normalizadas respecto de la imagen orientada, la confianza del detector y un vector normalizado por rostro. Los recortes alineados se usan en memoria.
- Para proponer un grupo se compara la similitud coseno contra sus miembros activos del mismo modelo y versión. El miembro menos parecido debe alcanzar **0,68** y superar en **0,08** al mejor miembro del grupo rival. Si ningún grupo alcanza 0,68, se inicia un grupo de un rostro. Si hay conflicto entre candidatos, miembros o identidades confirmadas, el rostro queda pendiente. Cada grupo admite como máximo un rostro por imagen. Se conservan las puntuaciones de hasta tres candidatos para la revisión. Estos límites son iniciales y requieren calibración con fotografías autorizadas.
- SQLite v14 conserva ejecuciones por imagen, huella y versión de modelo, incluidos resultados sin rostros. Repetir el mismo análisis reutiliza los resultados. Después de reindexar un archivo modificado, las asociaciones con la huella anterior quedan fuera de las vistas activas y se conservan como historial. Los respaldos SQLite incluyen los vectores, nombres e historial. Para volver a una versión anterior de Myboru se puede restaurar un respaldo previo a la migración.
- Los servicios locales permiten crear y renombrar personas, confirmar o retirar asociaciones, consultar sus imágenes y corregir grupos rostro por rostro. En la barra, el orden es **tipo visual → personas confirmadas → etiquetas descriptivas**. La interfaz de administración y los filtros por persona quedan para otra etapa. SigLIP 2, PixAI y WD siguen ejecutándose de forma independiente.

## Validación de la etapa

Las pruebas usan catálogos temporales y un detector y extractor sintéticos. En este entorno faltaban OpenCV y los pesos faciales. Quedan pendientes las primeras inferencias reales offline en CPU y CUDA en Windows y la medición de precisión en fotografías convencionales y cosplay.
