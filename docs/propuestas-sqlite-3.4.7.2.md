# Reconstrucción de propuestas en Myboru 3.4.7.2

## Causa

El flujo de PixAI guarda cada imagen y su propuesta en una transacción. La llamada ya pasaba los ID afectados, pero la consulta materializaba toda la vista `organization_anime_map` para resolver una posible asignación manual. El plan evaluaba la búsqueda de alias para cada serie y recorría el índice de series dentro de esa búsqueda. Además, la reconstrucción copiaba las marcas a una tabla temporal, borraba la propuesta y volvía a insertarla aunque sus datos fueran idénticos. Limitar la entrada de imágenes no limitaba ese trabajo.

Se reprodujo el crecimiento con 600 imágenes fijas. Ampliar el vocabulario sintético de 80 a 350 y 1.200 series elevó la mediana original de 5,27 a 70,95 y 913,60 ms por reconstrucción. Con 80 series constantes, pasar de 600 a 20.000 imágenes mantuvo el tiempo original alrededor de 5 ms. La variable dominante en esta prueba fue el vocabulario de series.

## Cambio

La reconstrucción acotada empieza por los ID afectados. Localiza las etiquetas, los resultados vigentes y los crossover con sus claves existentes. Resuelve la serie de una asignación manual por su ID, solo si la asignación está vigente. Conserva la vista de alias y las reglas de candidatos. En la reconstrucción global, SQLite puede elegir el orden de las uniones y las consultas comparten un mapa de alias.

Se retiran únicamente las propuestas de imágenes del alcance que ya no están presentes o han perdido su huella. Un `UPSERT` guarda las propuestas nuevas o modificadas y conserva las exclusiones y aprobaciones aplicables a la huella y serie correspondientes. Las filas idénticas no se escriben. Se mantiene la transacción de la operación que llama a la reconstrucción, incluidos los puntos de cancelación y de reanudación. La corrección usa los índices existentes y carece de migración SQLite.

## Resultados reproducibles

Cada catálogo sintetiza 24 etiquetas visuales por imagen, etiquetas de anime, alias, crossover, correcciones manuales, asignaciones vigentes y obsoletas y predicciones PixAI/WD. Se comparan las filas completas de propuestas, etiquetas, carpetas y asignaciones. Los tiempos corresponden a la reconstrucción por imagen dentro de la transacción, con el mismo conjunto de cambios para el respaldo y la versión actual.

| Imágenes | Series sintéticas adicionales | Mediana anterior | Mediana actual |
| ---: | ---: | ---: | ---: |
| 600 | 80 | 4,98 ms | 0,35 ms |
| 5.000 | 350 | 67,99 ms | 0,59 ms |
| 20.000 | 1.200 | 844,51 ms | 0,97 ms |

En el catálogo de 20.000 imágenes, una propuesta modificada pasó de siete a cuatro sentencias y de dos a una escritura. Una propuesta idéntica pasó de dos escrituras a cero. El contador de la máquina virtual SQLite para una llamada pasó de aproximadamente 24,74 millones a 24.600 instrucciones. Con 80 series fijas, la reconstrucción actual se mantuvo entre 0,37 y 0,39 ms al pasar de 600 a 20.000 imágenes. La reconstrucción global de 5.000 imágenes con 80 series pasó de 346,53 a 336,61 ms y de 12.996 a 4.992 escrituras, con las mismas filas finales.

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_organization_reviews.py --samples 8
.\.venv\Scripts\python.exe -B tests\benchmark_organization_reviews.py --sizes 600 5000 20000 --series 80 80 80 --samples 8
.\.venv\Scripts\python.exe -B tests\benchmark_organization_reviews.py --sizes 600 5000 --series 80 80 --samples 4 --full
```

El ensayo recrea SQLite dentro de `temp` y usa el tag `v3.4.7.1-myboru-backup` como referencia. `--plan` incluye el plan detallado de la primera pareja. Las pruebas automatizadas conservan las etiquetas y verifican aprobación, exclusión, cambio de huella, reversión atómica, historial, Deshacer y reanudación. La duración del lote real de 600 imágenes queda pendiente de medir nuevamente.

La prueba integral usó 12 archivos sintéticos, 1.200 series adicionales y los modelos locales SigLIP 2 y PixAI mediante CUDA. Las cuatro propuestas y las etiquetas finales coincidieron, con cero errores. La fase de reconstrucción pasó de 3,551 s a 3,133 ms. El plan completo pasó de 30,54 a 20,94 s, con variación adicional en la carga de modelos. Hubo 758 → 746 sentencias observadas en el plan.

Pasaron 54 pruebas automatizadas con catálogos temporales. Se verificaron las filas guardadas tras cancelar y reanudar, y la reversión de etiquetas y propuestas al abortar la misma transacción.
