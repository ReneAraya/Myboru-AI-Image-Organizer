# Rendimiento del análisis en Myboru 3.4.7

## Diagnóstico

El punto de partida es `0797e25`, respaldado como `v3.4.6.1-myboru-backup`. Se usaron imágenes dibujadas temporalmente y catálogos aislados en Windows con la RTX 2060 de 6 GiB y los modelos locales instalados. Cada versión recibió los mismos píxeles, modelos y criterios. El proceso de prueba y el subproceso de PixAI en la prueba integral bloquean las conexiones y la resolución DNS de Python. El ensayo no mide la colección de 1.400 imágenes.

| Motor | Dispositivo | Carga inicial | Inferencia directa de seis imágenes | Pico de RAM del proceso | VRAM reservada por Torch |
| --- | --- | ---: | ---: | ---: | ---: |
| SigLIP 2 | CUDA | 13,81 s | 0,50 s | 2.906 MiB | 1.696 MiB |
| PixAI | CUDA | 7,17 s | 9,27 s | 2.614 MiB | 2.372 MiB |
| WD SwinV2 | CUDA | 3,81 s | 0,99 s | 915 MiB | — |
| YuNet / SFace | CPU | 0,73 s | 0,26 s / 0,11 s | 332 MiB | — |

Las imágenes dibujadas no activaron detecciones. El tiempo de SFace corresponde a extracción real con puntos de referencia sintéticos fijos. WD informó el proveedor CUDA, pero PyTorch no mide la memoria reservada por ONNX Runtime. Las cifras de carga directa incluyen la inicialización del motor y las importaciones que ocurren dentro de su constructor.

En el perfil ampliado de 12 imágenes, PixAI pasó 17,46 s esperando que terminara el cómputo CUDA, 0,27 s preparando los píxeles y 4,0 ms copiando las puntuaciones al host después de sincronizar. Las transferencias hacia CUDA sumaron 1,05 s, incluida la carga de pesos. En el plan con SQLite temporal, preparar el alcance y guardar los resultados consumió unos 22 ms. Se emitieron 24 eventos de progreso y las llamadas al observador de la prueba sumaron 22 µs. El coste de dibujar la interfaz queda fuera de esa medición.

## Bloque 1 · Especialistas

- PixAI usa una llamada de atención global FP32 cuando CUDA admite el kernel eficiente. Si este falla o no es compatible, sigue usando bloques de 384 consultas. CPU conserva los bloques. Se mantiene una imagen por inferencia.
- PixAI y WD reutilizan en la misma operación hasta 32 resultados de copias exactas. El archivo candidato debe coincidir en firma y SHA-256 antes de reutilizar el resultado. Cada imagen mantiene su propio registro, etiquetas manuales y reglas de revisión.
- En cuatro imágenes, la atención completa produjo las mismas 30.877 puntuaciones por imagen. Sus dos pasadas tuvieron una mediana de 6,27 s, frente a 6,50 y 6,74 s con los bloques antes y después de la prueba. El pico reservado pasó de 2.372 a 2.396 MiB al comparar las primeras pasadas.
- El lote de dos de PixAI subió de 6,16 a 6,75 s y de 2.372 a 2.810 MiB. Los lotes de WD en CUDA cambiaron algunas puntuaciones, con diferencias máximas de 0,00000137 en la prueba. Se descartaron ambos cambios. Preparar imágenes representa una fracción pequeña del tiempo medido de PixAI.

Con 12 imágenes distintas, PixAI tardó 20,08 → 19,89 s en inferencia, con las mismas etiquetas, confianzas e incertidumbre almacenada. En un catálogo de 12 archivos con copias exactas, la fase PixAI pasó de 6,92 a 1,76 s y el plan completo de 32,15 a 25,14 s. Coincidieron las clasificaciones y etiquetas de los 12 archivos, con cero errores. Una segunda visita reutilizó el catálogo vigente sin abrir modelos. Una interrupción real tras guardar el primer resultado de PixAI también reanudó y terminó con cero errores.

## Bloque 2 · Carga de SigLIP 2

Se construye la arquitectura sin poblar pesos aleatorios en RAM. Se reconstruyen los índices posicionales no persistentes y se cargan directamente todos los tensores del archivo local verificado. Se conserva la carga estricta, FP32, el modo de evaluación y la misma ejecución de inferencia.

| Medida de arranque en proceso nuevo | Respaldo → Myboru 3.4.7 |
| --- | ---: |
| Carga en CUDA | 14,92 → 8,28 s |
| Pico de RAM con CUDA | 2.907 → 2.222 MiB |
| VRAM reservada con CUDA | 1.788 → 1.788 MiB |
| Carga en CPU | 13,10 → 10,34 s |
| Pico de RAM con CPU | 2.134 → 1.609 MiB |

La comparación usa seis imágenes por dispositivo y una pasada adicional de etiquetas generales. Coincidieron exactamente los logits, el tipo, la categoría y las puntuaciones generales dentro de cada dispositivo. El consumo se mide por proceso. Los tiempos de arranque dependen del dispositivo, del caché de lectura y de la carga concurrente.

Con ambos bloques, el plan completo con PixAI y 12 archivos con copias pasó de 32,15 a 23,14 s. El plan con WD y nueve archivos pasó de 19,02 a 14,48 s. En ambos se conservaron las clasificaciones y etiquetas finales, con cero errores. Los 67 casos automatizados cubrieron indexación, SQLite, clasificación, especialistas, cancelación y rostros. La prueba offline en Solo CPU también completó una imagen con PixAI (29,33 s de inferencia) y tres con WD (4,79 s).

## Reproducción

```powershell
New-Item -ItemType Directory -Force -Path temp | Out-Null
git archive --format=zip --output=temp/myboru-3461.zip v3.4.6.1-myboru-backup
.\.venv\Scripts\python.exe -B -m zipfile -e temp/myboru-3461.zip temp/myboru-3461
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py pixai --count 12 --code temp/myboru-3461
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py pixai --count 12
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py siglip --count 6 --code temp/myboru-3461
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py siglip --count 6
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --source pixai-v1.0 --count 12 --copies --code temp/myboru-3461
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --source pixai-v1.0 --count 12 --copies
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --source pixai-v1.0 --count 9 --copies --interrupt
```

El medidor también admite `siglip`, `wd` y `faces`, y `--device cpu`. Los tiempos de emisión de CUDA y de espera se solapan con parte del cómputo. Usa el tiempo total para comparar rendimiento. El script no necesita conexión ni instala modelos.
