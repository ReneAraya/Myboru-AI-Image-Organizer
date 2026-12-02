# PixAI v1.0 en RTX 2060 · diagnóstico 3.4.10

## Conclusión

Durante la sesión C, PixAI ejecutó 1.895 inferencias y acumuló 4.196,63 s en el stream CUDA. Su trabajo medio pasó de 1.357,5 a 2.350,7 ms por imagen entre A y C, un **73,2 % más**. Las medianas de C fueron 2.303 ms por llamada y 2.199 ms en el stream. SQLite empleó 4,27 s en reconstruir propuestas.

El mismo worker de Myboru, con PyTorch 2.10.0+cu128, RTX 2060 de 6 GiB y entrada de 1008 × 1008, volvió a **1,085–1,101 s de stream** en tres tramos equivalentes. La latencia de llamada fue 1,113–1,131 s. La diferencia de aproximadamente 28–30 ms engloba preparación, transferencias, salida y proceso local. El cómputo FP32 en GPU domina incluso en la ejecución rápida. El modelo tiene 32 bloques y 5.184 parches de entrada, con cuatro bloques de atención global. En una llamada aparte, el perfilador observó 33 ejecuciones de `_scaled_dot_product_efficient_attention` y ninguna ruta matemática de reemplazo. Esto confirma el backend en esa llamada local.

**Limitación de potencia confirmada en las pruebas actuales.** El controlador indicó `SW Power Cap` en 22/22 sondeos de los tramos FP32 del worker. Su límite configurado es 172,50 W. El contador acumulado no avanzó, así que 22/22 cuantifica observaciones instantáneas. La menor frecuencia media informada en C por sí sola resulta insuficiente para explicar una ejecución en stream aproximadamente dos veces más lenta. La limitación de potencia ya se observó mientras el worker mantenía el resultado rápido.

**Causa del deterioro de A a C todavía indeterminada.** En C hubo 84,5 °C de media, 86,6 °C de máxima, 1.738,5 MHz de media y 132,9 W de media. El controlador del equipo informa objetivo térmico de 83 °C, máximo operativo de 88 °C y umbral de ralentización de 90 °C. Faltan razones de limitación registradas durante C. Las pruebas actuales alcanzaron hasta 73,7 °C y no observamos motivos térmicos activos ni cambios de sus contadores. El benchmark deja de enviar imágenes al detectar 83 °C o una razón térmica activa. [Semántica del controlador NVIDIA](https://docs.nvidia.com/deploy/nvidia-smi/index.html).

**Contención no demostrada.** Con el controlador 621.24 en WDDM, la consulta devolvió 30–31 contextos incluso en reposo ligero y memoria no disponible por proceso en todos ellos. El contador 33–36 de C enumera procesos con contexto y puede incluir contextos inactivos. El informe ahora usa esa descripción. La utilización NVIDIA y la VRAM observada se refieren a la GPU completa. En tres sondeos con 100 % de utilización NVIDIA, hubo 32 contextos y el proveedor CIM de Windows devolvió cero motores activos, incluido el del benchmark. Esa exportación no permitió atribuir actividad. Para hacerlo se necesita verificar los motores y la memoria dedicada por proceso en Windows durante el tramo lento. [Procesos y memoria en NVML](https://docs.nvidia.com/deploy/nvml-api/620/pdf/NVML_API_Reference_Guide.pdf).

## Comparación reproducible

Imágenes sintéticas fijas, pesos verificados localmente, red de Python bloqueada, entrada 1008 × 1008 y una imagen por inferencia. La carga del proceso osciló entre 7,91 y 32,94 s y se midió por separado. El calentamiento del FP32 de producción fue 1,28 s. Para las alternativas se ejecutaron secuencias FP32–variante–variante–FP32 con igual orden e imágenes. Los tiempos excluyen carga y calentamiento, y el worker conserva su lectura, preprocesamiento y canal normales.

| Variante | Medianas CUDA por pasada | Imágenes/s | Resultado |
| --- | ---: | ---: | --- |
| FP32 de producción, 3 × 5 llamadas | 1.085 / 1.093 / 1.101 ms | 0,884–0,898 | 2.372 MiB de VRAM reservada y 2.612 MiB de RAM pico |
| FP32 con CUDA Graph, 2 × 4 llamadas | 1.095 / 1.097 ms frente a 1.118 / 1.099 ms | 0,911 frente a 0,888–0,904 | Puntuaciones idénticas. Aproximadamente 1,1 % menos latencia, dentro de la variación de la referencia. El proceso con captura reservó 2.846 MiB |
| Precisión mixta FP16, 2 × 6 llamadas variadas | 302 / 319 ms frente a 1.098 / 1.108 ms | 3,10–3,27 frente a 0,90 | Aproximadamente 72 % menos latencia y 3,5× el rendimiento. Reservó 3.202 MiB y alcanzó 2.616 MiB de RAM pico del proceso |

En la referencia directa, los tramos alcanzaron 61–71 °C, 1.770–1.845 MHz y 156,63–172,55 W. Sus medianas pasaron de 1.085 a 1.121 ms al calentarse. En producción, el cambio equivalente fue de 1.085 a 1.101 ms. La GPU marcó 97–100 % en los dos últimos tramos del worker.

En FP16 se mantuvo en FP32 el bloque final de agregación por atención para que consulta, clave y valor compartieran el tipo. Las cuatro muestras iniciales y los seis archivos del conjunto variado, con cinco contenidos distintos, conservaron etiquetas, orden, rating e incertidumbre en ambas pasadas. Una repetición de la secuencia variada obtuvo 299–305 ms en precisión mixta frente a 1.092–1.096 ms en FP32. Confirmó las mismas decisiones, incluido el criterio de desempate del rating de Myboru. La diferencia máxima en puntuaciones fue 0,002784. Hubo pocas salidas a menos de 0,002 de sus umbrales oficiales y ninguna los cruzó. Esa cobertura resulta insuficiente para activar la variante con garantías en el catálogo. CUDA Graph reduce principalmente la sobrecarga de despacho y aquí su ganancia es demasiado pequeña para justificar la captura, la memoria adicional y la recuperación de fallos. [CUDA Graphs en PyTorch](https://docs.pytorch.org/docs/stable/notes/cuda.html).

Se conserva la inferencia individual FP32 de producción. Con una instancia, La VRAM total rondó 3.700 MiB en la prueba del worker y llegó a 4.938 MiB en la sesión C. Una segunda instancia con una reserva observada de 2.372 MiB agotaría el margen, y la primera ya satura la GPU. Los lotes 2 y 4 perdieron rendimiento en 3.4.8. El lote 8 requería 4.772 MiB estimados y, con 1.263 MiB ocupados y 384 MiB de reserva de seguridad, el presupuesto observado sería de aproximadamente 4.497 MiB. Se omitieron ambos ensayos.

ONNX Runtime instalado anuncia proveedores CUDA y TensorRT. La instalación carece de `onnx`, `onnxscript` y TensorRT como módulo Python. La presencia del proveedor no verifica sus DLL, la conversión ni la aceleración de PixAI. La exportación requeriría validar las rotaciones complejas de RoPE, la atención, la memoria y los datos externos de pesos, además de comparar decisiones contra FP32. ONNX Runtime usa MIT. TensorRT tiene licencia de NVIDIA y dependencias propias que habría que verificar antes de redistribuirlo. OpenVINO y Triton tampoco estaban disponibles en el entorno. [Exportador PyTorch](https://docs.pytorch.org/docs/main/onnx_export.html) · [Proveedores ONNX Runtime](https://onnxruntime.ai/docs/execution-providers/index.html) · [Licencia MIT](https://github.com/microsoft/onnxruntime/blob/main/LICENSE) · [Licencia TensorRT](https://docs.nvidia.com/deeplearning/tensorrt/latest/reference/sla.html).

## Reproducción y datos necesarios de una sesión lenta

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_cuda.py production --images 4 --calls-per-window 5
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_cuda.py sustained --images 4 --calls-per-window 5
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_cuda.py sustained --images 2 --calls-per-window 2 --profile-attention
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_cuda.py alternatives --variant graph_fp32 --images 4
.\.venv\Scripts\python.exe -B tests\benchmark_pixai_cuda.py alternatives --variant amp_fp16 --images 6 --varied
```

- Si reaparece la lentitud, guarda **Análisis → Resumen técnico → Guardar informe…** y toma una lectura contemporánea con `nvidia-smi -q -d PERFORMANCE,TEMPERATURE,POWER`. Registra por separado los motivos activos, frecuencia y potencia. Si se activa un motivo térmico, detén la prueba y revisa la refrigeración. En Windows, la actividad y la memoria dedicada por proceso se pueden comprobar en el Administrador de tareas.
- Los cinco errores generales de C quedaron sin desglose y PixAI informó cero errores. El flujo suma errores de descubrimiento e indexación, lectura o procesamiento de SigLIP, etiquetado especializado y detección/extracción facial. Para identificarlos hace falta el mensaje original del registro de Análisis con la etapa o modelo, retirando nombres de archivos y rutas. El contador agregado por sí solo no permite asignar esos cinco casos.
