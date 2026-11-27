# Validación de etiquetas y reanálisis en Myboru 3.3.1.8

## Por qué una foto puede quedar pendiente

**Reanalizar todas las imágenes sin clasificar** toma las imágenes disponibles con tipo pendiente y prepara una lista de IDs y huellas. Cada fila se envía una vez a SigLIP 2 v4 en esa ejecución. Las etiquetas existentes servían de control en la prueba, pero la consulta de candidatos no las usa y el clasificador recibe el archivo y su firma. El reanálisis omite los tipos fijados manualmente. Un error conserva el resultado anterior y un nuevo resultado válido se guarda con su versión, fecha y puntuaciones. El visor expone estos datos en **Diagnóstico de tipo…**.

El margen de v4 se mide contra el siguiente tipo o medio. Una foto puede aventajar al Arte digital y quedar cerca de otra explicación, como un medio ambiguo o una captura. En un recorte pequeño y borroso del retrato de prueba, la candidata Fotografía obtuvo −4,96 y aventajó al mejor Arte digital en 3,40 logits. El siguiente medio quedó a 0,98 logits, bajo el margen requerido de 1,25. SigLIP 2 repitió ese resultado en la segunda ejecución. La regla y el vocabulario v4 se conservaron.

## Inferencia y persistencia

Se usaron cuatro copias en un catálogo SQLite temporal con los modelos locales, CUDA y las conexiones de red bloqueadas. El recorte proviene del retrato de astronauta de la prueba anterior. [Muestras de la etapa 3.3.1.7](validacion-siglip-3.3.1.7.md).

| Muestra | Candidata y margen v4 | Resultado |
|---|---|---|
| Calle con autobús | Fotografía · 4,46 | Vida real y etiqueta general «transporte público» |
| Sylva | Anime 2D · 6,56 | Arte digital y etiquetas especializadas de PixAI |
| Recorte borroso del retrato | Fotografía · 0,98 | En revisión por cercanía a otro medio |
| Escena fotorrealista | Render 3D · 2,03 | En revisión por cercanía a fotografía |

La segunda ejecución volvió a inferir los dos pendientes y guardó las dos predicciones anteriores en el historial. La retirada de la ilustración archivó y restauró 21 etiquetas de PixAI y WD, incluida la etiqueta de prueba de WD. Las etiquetas manuales y los originales se conservaron. Las pruebas automatizadas también cubrieron retirada de SigLIP 2 y fallos deliberados de inferencia y de validación. Estas muestras explican casos concretos y no permiten atribuir la causa a las imágenes del catálogo real.
