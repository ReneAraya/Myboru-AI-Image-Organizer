# Escaneo y progreso en Myboru 3.4.6

## Recorrido de una operación

- **Ubicaciones** valida las raíces y su identidad en un trabajador. **Iniciar escaneo** descubre archivos, verifica su firma, lee cabeceras y calcula SHA-256 para los archivos nuevos o modificados. SQLite conserva la cola, los errores y los lotes confirmados. El escaneo reutiliza la huella si coinciden tamaño, fechas e identidad.
- La versión anterior consultaba el catálogo por cada ruta y comprobaba duplicados con una consulta adicional por huella. Ahora busca las rutas por bloques, contabiliza copias en el lote y actualiza solo lo necesario en las filas reutilizadas. Si el directorio ya muestra un cambio de tamaño o fecha, se omite el descriptor preliminar. La lectura sigue verificando la identidad del archivo.
- Hasta cuatro lecturas independientes pueden solaparse. Cada trabajador conserva un búfer acotado y las escrituras SQLite siguen en el indexador. La pausa o cancelación se observa entre archivos y bloques de lectura. Se conserva el orden al aplicar resultados y la reconciliación de ausencias requiere completar las carpetas.
- Las miniaturas se generan bajo demanda en las cuadrículas y el visor. Se reutilizan por huella. **Resumen técnico…** en Ubicaciones informa el trabajo de miniaturas de la sesión por separado. La lectura de cabeceras y el hashing del indexador no requieren decodificar los píxeles.
- **Analizar rutas de origen** indexa antes de inferir. SigLIP 2 reutiliza resultados vigentes y puede compartir la apertura de una imagen entre tipo visual y etiquetas generales. PixAI o WD vuelven a abrir y decodificar las imágenes de arte que necesitan el especialista. YuNet y SFace verifican la huella y procesan los rostros elegibles después de la fase visual. Los modelos usan en secuencia la instancia de inferencia reservada para el trabajo.
- El registro y el informe de Análisis agregan las duraciones de las llamadas a SigLIP 2 y al especialista, que incluyen su preprocesamiento. YuNet y SFace informan detección y extracción separadas. Los recuentos y tiempos del resumen técnico carecen de nombres, rutas y datos biométricos. Los detalles de los archivos se conservan en el registro local para diagnóstico.

SQLite puede esperar por otro escritor y un descriptor puede bloquearse mientras el sistema accede al disco. La sesión puede pausarse, cancelarse o reanudarse. El tiempo transcurrido incluye estas esperas. Al hacer lecturas concurrentes, los tiempos de cabecera y hashing son sumas del trabajo de los lectores y pueden solaparse con el tiempo de indexación. Los tiempos de SQLite corresponden al acceso por lotes.

## Benchmark reproducible

Desde el proyecto, ejecuta la comparación con el commit anterior.

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_indexer.py --baseline 75036df --count 1200
```

La prueba usa 1.200 BMP sintéticos de 77.152.800 bytes en total, 32 subcarpetas y SQLite temporal. Modifica 24 archivos y cancela tras confirmar cinco carpetas, incluida la raíz. Compara el estado, los recuentos y los duplicados en ambas ejecuciones. Mide el pico de memoria de cada proceso de indexación. Las miniaturas y la inferencia quedan fuera de esta comparación.

Una comparación en Windows con el entorno virtual del proyecto.

| Medición | Antes | Myboru 3.4.6 |
| --- | ---: | ---: |
| Primera indexación | 7,099 s | 2,620 s |
| Sin cambios | 0,345 s | 0,317 s |
| 24 archivos modificados | 0,471 s | 0,339 s |
| Hasta cancelar | 0,052 s | 0,041 s |
| Reanudación | 0,291 s | 0,259 s |
| Pico de memoria | 35,3 MiB | 36,18 MiB |

La primera indexación actual registró 0,063 s de descubrimiento, 0,255 s agregados de hashing y 0,139 s de acceso a SQLite por lotes. El escaneo sin cambios leyó los metadatos de 1.200 archivos y reutilizó todas las huellas. La cancelación guardó 152 archivos y la reanudación terminó con los mismos 1.200 registrados y 962 duplicados en ambas versiones.

La medición sintética caracteriza la ruta de indexación. Para determinar cuánto de una operación real corresponde a descubrimiento, disco, miniaturas o modelos, consulta su resumen técnico y el registro de Análisis.
