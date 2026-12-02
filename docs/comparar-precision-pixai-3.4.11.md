# Comparación de precisión de PixAI en Myboru 3.4.11

El motor de Myboru sigue usando FP32. FP16 mixto y el híbrido se ejecutan solo en esta herramienta. Ambos usan los mismos pesos verificados, el mismo preprocesamiento y una entrada de 1008 × 1008. La agregación final de atención conserva FP32 durante la variante mixta.

## Probar una carpeta representativa

Desde la raíz del proyecto, indica la carpeta local que quieres usar:

```powershell
.\.venv\Scripts\python.exe -B tests\compare_pixai_precision.py --folder "C:\ruta\muestra-anime" --limit 12 --rounds 2
```

Escoge imágenes con anime y personajes reconocibles, obras parecidas entre sí, cruces de series y ejemplos ambiguos. Se eligen por nombre los primeros archivos compatibles, con un máximo de 16 por ejecución. La herramienta lee solo el nivel indicado, omite enlaces y subcarpetas, y respeta el límite preventivo de 83 °C. En equipos con poco margen térmico, se puede usar `--rounds 1` o reducir `--limit`. Ctrl+C cancela y limpia el catálogo temporal. Se necesitan los pesos verificados de PixAI, una sola GPU CUDA visible y lecturas de `nvidia-smi`.

El JSON de la salida estándar contiene totales y métricas agregadas, sin nombres de archivos ni rutas de la carpeta. Las imágenes se abren en solo lectura. Las propuestas se calculan con las reglas de Myboru y los umbrales predeterminados en un SQLite temporal sin asignaciones manuales ni alias particulares del catálogo personal. La herramienta no abre el catálogo principal ni cambia etiquetas guardadas.

Para reproducir la prueba sin fotografías seleccionadas:

```powershell
.\.venv\Scripts\python.exe -B tests\compare_pixai_precision.py --synthetic --limit 6 --rounds 2
```

## Qué mide

- Compara las 30.877 puntuaciones que PixAI produce tras la sigmoide. Mide media, mediana, p95, p99 y máximo de las diferencias absolutas, también por familia de etiquetas.
- Compara etiquetas emitidas, orden del vocabulario y de confianza, rating efectivo, incertidumbre y propuestas por estado, anime escogido, candidatos, orden y cruce de series. Registra la cobertura de anime y personajes frente a FP32.
- Cuenta cruces y valores cercanos a umbrales. Para cada margen de revisión, informa cuántos casos habría repetido y cuántas diferencias quedarían fuera. El porcentaje de omisiones entre resultados distintos es nulo en JSON cuando no hubo diferencias observadas.
- Mide carga, calentamiento, lectura y decodificación, preparación, latencia CUDA y tiempo total de cada modo. El híbrido ejecuta de verdad ambas inferencias en los casos de revisión. Las rondas invierten el orden de las variantes. Las cifras de VRAM son del asignador de PyTorch y el informe incluye los sondeos globales de GPU y el pico de RAM del proceso.

## Resultados en RTX 2060

Dos rondas con seis imágenes sintéticas fijas, PyTorch 2.10.0+cu128 y pesos locales. La temperatura máxima fue 76,2 °C. Cada fila incluye dos pasadas de seis imágenes. La carga y el calentamiento se midieron por separado.

| Modo | CUDA mediana por inferencia | Imágenes/s, excluye preparación | Total por pasada, incluye preparación | Pico de VRAM reservada |
| --- | ---: | ---: | ---: | ---: |
| FP32 | 1.117–1.131 ms | 0,87–0,88 | 7,03–7,06 s | 2.396 MiB |
| FP16 mixto | 314–321 ms | 2,90–3,02 | 2,18–2,26 s | 3.132 MiB |
| Híbrido | 320–323 ms FP16 y 1.119–1.133 ms por repetición FP32 | 1,38–1,40 | 4,48–4,55 s | 3.320 MiB |

Lectura y decodificación sumaron 49 ms y la preparación 139 ms en la ejecución final. La carga tardó 14,18 s. La RAM máxima del proceso fue 2.617 MiB. En las pasadas el máximo muestreado quedó entre 1.271 y 1.281 MiB. Al repetir con una carpeta temporal indicada por ruta, se verificó que el informe no incluyera nombres, que las subcarpetas quedaran fuera y que las huellas de los archivos siguieran iguales. Los resultados volvieron al mismo rango.

FP16 redujo el tiempo total un 68–69 %. El máximo absoluto fue 0,002784 y el p99 fue aproximadamente 0,00000535. El híbrido redujo el tiempo total un 35–36 % y revisó 2 de 6 imágenes en cada ronda. Ambas revisiones fueron cautelares por etiquetas visuales cercanas a un umbral. El máximo absoluto restante fue 0,001028.

FP16 y el híbrido conservaron las etiquetas emitidas, el orden del vocabulario, el rating, la incertidumbre y las propuestas en la muestra CUDA. Cambió el orden por puntuación en 2 de 6 imágenes en cada ronda. Las seis imágenes generaron etiquetas visuales. La cobertura de anime y personajes fue cero y sigue pendiente la comparación con una muestra representativa.

## Límite de la regla híbrida

El ensayo repite en FP32 si FP16 indica incertidumbre, una propuesta en revisión o cercanía a un umbral de emisión, candidato, identificación o incertidumbre. También revisa empates cercanos de rating y de confianza entre etiquetas de anime o personajes. Calibra márgenes absolutos de 0,001, 0,003 y 0,005. El modo cronometrado usa 0,003 y repite también ante incompatibilidades, salida numérica inválida o falta de VRAM.

La regla de 0,003 dejó fuera ambos cambios reales de orden por puntuación en cada ronda, con dos falsos negativos de dos diferencias observadas. Una prueba determinista con puntuaciones construidas perdió una etiqueta de anime y otra de personaje desde FP16 y también quedó fuera de esa regla. Otras pruebas verificaron cambios de estado, presencia y orden de candidatos con las mismas etiquetas emitidas. Estos casos verifican que el comparador puede contar falsos negativos y que la regla puede omitirlos. El caso construido ilustra el límite de la revisión sin estimar la frecuencia de esos cambios en imágenes reales. El margen no garantiza equivalencia.
