# Diagnóstico técnico de Myboru 3.4.7.1

El informe aparece al finalizar o cancelar en **Análisis → Mostrar registro**. **Resumen técnico…** abre la misma información. **Guardar informe…** guarda un TXT con datos agregados. El TXT contiene tiempos, contadores, dispositivos y memoria. Se genera a partir del informe estructurado y omite el registro de archivos, las rutas, los nombres y los embeddings.

## Cómo leer el informe

- El reloj monotónico usa nanosegundos desde la solicitud del trabajador hasta el cierre de sus recursos. El total incluye la cola inicial, la confirmación y las pausas. El reloj de progreso conserva su medición de tiempo activo.
- El reparto porcentual usa intervalos exclusivos. Una consulta o actualización de progreso dentro de indexación ocupa su propia fila. La espera del lector se registra como tiempo real y los tiempos acumulados de cabeceras y huellas se muestran aparte. En una reanudación, las cifras del indexador corresponden al trabajo de esta ejecución.
- SigLIP 2, PixAI, WD, YuNet y SFace registran la preparación, las llamadas y los dispositivos que se usaron. Las cargas incluyen transferencias y puesta en marcha en el diagnóstico acumulado. El tiempo real exclusivo muestra esas partes en filas distintas. Los promedios por modelo usan su tiempo de trabajo entre las imágenes que completaron inferencia. Las llamadas de texto de SigLIP y la extracción por rostro de SFace se cuentan por separado.
- El proceso de PixAI devuelve el desglose de su trabajo. Solo la parte de ese trabajo observada durante el intercambio se traslada a las etapas correspondientes. La fila de espera incluye el transporte, la serialización, el arranque del intérprete y cualquier intervalo que el subproceso no pueda atribuir.
- En PyTorch, la copia de salida ya espera a CUDA. El informe mide esa espera junto con la copia y consulta los eventos de CUDA después. Los intervalos en el stream se muestran por separado y pueden incluir huecos de lanzamiento. WD y OpenCV CUDA exponen un bloque de ejecución del proveedor, con copia y espera incluidas. El informe conserva los resultados FP32.
- SQLite incluye los tiempos de sus llamadas, las transacciones y la espera de sus bloqueos. La reconstrucción de propuestas y la comparación facial tienen filas propias. **Tiempo no atribuido** es el resto del reloj, incluidos el control de bucles y los intervalos sin un punto de medición.
- La actualización de progreso, el registro y la cola de entrega de Qt se miden aparte del reloj del trabajador. Las tareas de la interfaz pueden solaparse con el análisis. El tiempo hasta actualizar el resultado excluye el repintado del escritorio y los refrescos posteriores de las cuadrículas.
- La RAM muestra el máximo de conjunto de trabajo desde que arrancó cada proceso. El informe separa Myboru y el intérprete de PixAI. La VRAM informa la reserva máxima observada del asignador PyTorch. En SigLIP 2 el contador puede incluir un pico anterior del mismo proceso. ONNX Runtime y OpenCV no exponen su VRAM máxima en este informe.

## Análisis de 600 imágenes

1. Coloca las 600 imágenes en una carpeta de prueba y comprueba que sea la única ruta de origen disponible si necesitas medir exactamente ese conjunto.
2. En **Análisis**, usa **Analizar rutas de origen**. Si la prueba anterior incluía YuNet y SFace, marca también **Incluir análisis facial**. Una segunda pasada sobre el mismo catálogo puede reutilizar resultados, así que indica si es la primera.
3. Al terminar, abre **Resumen técnico…** y usa **Guardar informe…** para conservar o compartir el TXT. Si cancelas, el título identifica el informe como parcial.

## Reproducción con datos sintéticos

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --count 9 --source pixai-v1.0 --copies
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --count 9 --source wd-swinv2-v3 --device cpu
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py catalog --count 6 --source pixai-v1.0 --copies --interrupt
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py overhead --count 4
.\.venv\Scripts\python.exe -B tests\benchmark_analysis_models.py overhead --count 4 --device cpu
```

Las pruebas crean un SQLite temporal, bloquean conexiones y resolución DNS en Python y usan los pesos instalados. El modo de sobrecarga alterna cinco veces el mismo SigLIP 2 caliente con y sin captura de métricas. Compara las decisiones y los logits en cada par.

| SigLIP 2 caliente, cuatro imágenes por pasada | Sin captura | Con captura | Diferencia |
| --- | ---: | ---: | ---: |
| CUDA | 24,77 ms/imagen | 25,57 ms/imagen | +0,80 ms/imagen |
| CPU | 201,35 ms/imagen | 200,71 ms/imagen | −0,64 ms/imagen, dentro de la variación de la prueba |

El plan con PixAI y nueve archivos temporales duró 21,40 s. Hubo una inferencia PixAI y dos copias exactas reutilizadas. El desglose concilió exactamente con el total y las clasificaciones y etiquetas coincidieron con el respaldo. En este ensayo el pico de RAM fue de 2.227 MiB en Myboru y 2.611 MiB en PixAI. Estos valores describen el entorno temporal. El informe de las 600 imágenes permitirá localizar el tiempo observado en la colección de trabajo. Pasaron 76 pruebas automatizadas. Los planes con modelos reales en CPU y CUDA reprodujeron los resultados del respaldo con cero errores. También se probó cancelar después del primer resultado de PixAI y reanudar con el mismo catálogo temporal.
