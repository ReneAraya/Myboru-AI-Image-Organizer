# Diagnóstico de PixAI en Myboru 3.4.9

## Sesiones informadas

| Medición | Sesión anterior | Sesión reciente |
| --- | ---: | ---: |
| Imágenes del análisis | 1.200 | 1.998 |
| Imágenes PixAI procesadas | 1.167 | 1.847 |
| Tiempo acumulado de llamadas PixAI | 1.579,62 s | 4.294,55 s |
| Trabajo medio informado por imagen | 1.357,5 ms | 2.328,8 ms |
| Ejecución en stream CUDA | — | 4.085,49 s |
| Reconstrucción de propuestas | — | 4,19 s |

El trabajo medio informado aumentó un **71,5 %**. El stream CUDA ocupó un tiempo equivalente al **95,1 %** de las llamadas a PixAI en la sesión reciente. La reconstrucción de propuestas ocupó 4,19 s. Ambos informes carecen de telemetría comparable y de categorías de los dos fallos históricos. El tiempo de ejecución en el stream y la espera de salida CUDA se solapan.

## Validación CUDA offline

Se procesaron las mismas 20 imágenes sintéticas PNG, JPEG y WebP en el mismo orden, en dos procesos independientes. Las fuentes tenían entre 0,31 y 1,92 Mpx y el tensor de entrada midió **1008 × 1008** en las 40 inferencias. Se ejecutó el adaptador PixAI de producción con pesos locales, FP32, una imagen por llamada y conexiones bloqueadas en los procesos Python. Coincidieron las etiquetas, sus puntuaciones, el orden y la decisión de incertidumbre. Un archivo temporal inválido por pasada se diagnosticó como fallo de formato o decodificación.

| Medición | Pasada 1 | Pasada 2 |
| --- | ---: | ---: |
| 20 imágenes válidas, sin carga | 42,39 s | 42,60 s |
| Carga total, incluidas transferencias iniciales | 30,79 s | 9,48 s |
| Stream CUDA acumulado | 41,31 s | 41,74 s |
| Stream CUDA p50 / p95 | 2.051 / 2.118 ms | 2.079 / 2.128 ms |
| Lectura y preprocesamiento en la pasada | 0,80 s | 0,62 s |
| RAM pico del proceso PixAI | 2.613 MiB | 2.612 MiB |
| VRAM máxima reservada por PyTorch | 2.372 MiB | 2.372 MiB |
| Frecuencia SM media | 1.886 MHz | 1.871 MHz |
| Temperatura media / máxima | 69,0 / 76,2 °C | 76,6 / 82,3 °C |
| Potencia media | 141,1 W | 142,5 W |
| Utilización media NVIDIA | 84,2 % | 87,8 % |

Con la carga excluida de ambas pasadas, el tiempo por imagen varió un 0,5 %. El stream medio por tramo se mantuvo entre 2,05 y 2,10 s. La consulta de NVIDIA enumeró 35 procesos adicionales en los ocho sondeos. Esto indica visibilidad simultánea bajo el controlador y por sí solo no mide actividad ni contención atribuible a esos procesos. Las dos pasadas localizaron el coste dominante en el stream y no establecen la causa del cambio entre las sesiones originales. Se conserva la ejecución individual FP32.

## Consultar y reproducir

En **Análisis → Resumen técnico…**, el bloque **PixAI · diagnóstico agregado** muestra percentiles y extremos, medias por tercios de llamadas completadas, fallos por categoría, formatos, tamaños, resolución efectiva, estado de la atención eficiente y una huella de configuración comparable. El tiempo exclusivo atribuye a PixAI la lectura, la preparación, la transferencia, la espera de salida y la persistencia de etiquetas. El sondeo NVIDIA es opcional, asíncrono y se realiza aproximadamente cada 12 s. Requiere una sola GPU NVIDIA visible y métricas expuestas por el controlador. En Windows, algunos procesos o métricas pueden quedar fuera de la consulta. El informe exportado omite identificadores de procesos, rutas, nombres de archivos y datos de imágenes.

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py pixai-diagnostics --count 20
```

Para validar la variación histórica, exporta el próximo informe con **Guardar informe…**. Si los dos errores quedan disponibles en el registro de la sesión anterior, conserva solo sus mensajes sin nombres ni rutas para poder compararlos con las categorías nuevas.
