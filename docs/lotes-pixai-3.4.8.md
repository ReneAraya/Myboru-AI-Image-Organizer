# Evaluación de lotes CUDA de PixAI para Myboru 3.4.8

El respaldo `v3.4.7.2-myboru-backup` apunta a `677426d`. Se ensayó PixAI v1.0 sobre la RTX 2060 de 6.144 MiB. El modelo admite el eje de lote y devuelve una fila de 30.877 puntuaciones por imagen. El benchmark usa el mismo preparador, pesos, resolución 1008 × 1008, atención y umbrales predeterminados de la aplicación. Usa FP32, con TF32 desactivado como en el adaptador vigente.

Se generaron ocho PNG temporales distintos y se procesaron en el mismo orden con cada variante. Cada tamaño arranca en su propio proceso, carga el modelo, calienta un lote y mide tres pasadas de las mismas ocho imágenes. La columna **Carga + pasada** suma la carga de ese proceso a su mediana caliente. El calentamiento queda separado en todas las variantes. Todas las inferencias se ejecutaron con los pesos locales verificados y los accesos de red de Python bloqueados.

| Lote | Carga s | Pasada caliente s | Carga + pasada s | Imágenes/s | RAM pico MiB | VRAM reservada pico MiB |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 11,92 | 9,15 | 21,07 | 0,874 | 2.614 | 2.372 |
| 2 | 8,72 | 9,26 | 17,98 | 0,864 | 2.614 | 2.774 |
| 4 | 7,58 | 9,40 | 16,98 | 0,851 | 2.614 | 3.536 |
| 8 | — | — | — | — | — | Omitido |

El lote de 8 requería una estimación conservadora de 4.772 MiB frente a un presupuesto de 4.729 MiB. La proyección suma los pesos residentes, la mayor asignación incremental por imagen observada, la holgura del asignador y un margen de 128 MiB.

| Por pasada de ocho imágenes | Lote 1 | Lote 2 | Lote 4 |
| --- | ---: | ---: | ---: |
| Lectura y preparación | 178,7 ms | 181,4 ms | 172,7 ms |
| Transferencia CPU → CUDA | 19,0 ms | 17,1 ms | 16,3 ms |
| Cómputo en el stream CUDA | 8.908 ms | 8.986 ms | 9.142 ms |
| Salida CUDA y espera en el host | 8.680 ms | 8.866 ms | 9.083 ms |
| Copias bloqueantes de salida | 8 | 4 | 2 |

Los intervalos de cómputo y espera de salida se solapan. La copia de salida ya espera a CUDA y permite leer los eventos sin agregar una barrera. La RAM es el pico de vida del proceso y la VRAM es la reserva del asignador de PyTorch, desde el calentamiento. Los tiempos de carga incluyen importaciones y transferencia de los pesos. El arranque varió entre procesos, aunque cada tamaño ejecutó el mismo cargador.

Los lotes 1, 2 y 4 completaron las tres pasadas sin errores. Coincidieron el orden por imagen, las etiquetas en su orden original, la clasificación de contenido y la decisión de incertidumbre. La mayor diferencia de puntuación entre 1 y los otros lotes fue de 0,00000161 sobre las 30.877 puntuaciones por imagen. La diferencia es compatible con redondeos FP32 al ejecutar otro tamaño de tensor. La referencia también se comprobó contra el adaptador individual de producción.

**Decisión.** Se conserva la inferencia individual. Los lotes de 2 y 4 ocuparon más VRAM y no mejoraron las imágenes por segundo. La reducción de copias y esperas individuales no compensó el cómputo CUDA. El lote de 8 queda por evaluar con un presupuesto de memoria superior. Las cifras describen ocho muestras sintéticas y una RTX 2060.

Pasaron 34 regresiones dirigidas sobre catálogos temporales. Un plan real offline en CUDA canceló tras guardar la primera imagen, reanudó con cero errores y una pasada posterior quedó vacía. PixAI en Solo CPU completó una inferencia real en 25,15 s, con un pico de RAM de 2.898 MiB.

## Reproducir

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_batches.py --rounds 3
```

El benchmark guarda las puntuaciones únicamente en su carpeta temporal dentro de `temp` y comprueba igualdad y orden antes de informar las diferencias agregadas.
