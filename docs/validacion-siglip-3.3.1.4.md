# Validación de SigLIP 2 en Myboru 3.3.1.4

La comparación usó 17 imágenes de prueba, con los mismos pesos locales y la misma representación de imagen para las reglas v1 y v2. Se ejecutó en CUDA con las conexiones bloqueadas. El conjunto incluye dos muestras del mismo sujeto y una variante editada de una foto. Sirve para comprobar casos concretos, con una cobertura insuficiente para estimar la precisión general.

## Diagnóstico

La preparación utilizó RGB, 224 × 224 y la normalización local del modelo, con media y desviación de 0,5 por canal. Las descripciones de v2 tuvieron entre 4 y 17 tokens frente a los 64 disponibles. En esta comparación, la tokenización y el preprocesamiento permanecieron iguales. Los valores registrados son logits de similitud y sus diferencias, sin interpretación probabilística.

La v1 comparaba categorías individuales. Exigía que ambas descripciones eligieran la misma categoría y medía la diferencia incluso entre dos categorías del mismo tipo. En los retratos de muestra, las descripciones fotográficas genéricas daban señales débiles o discordantes. Las frases específicas para retratos y los grupos por tipo aportaron evidencia más clara. La v2 conserva el mínimo de −8 y el margen habitual de 1,25 logits. Para medios similares exige 2,5 logits entre documento y pantalla o entre render fotorrealista y Vida real. La categoría específica se toma de la descripción más fuerte del tipo ganador. Las etiquetas generales se puntúan después con su propio vocabulario.

Una nueva ejecución explícita de **Analizar imágenes** puede revisar los resultados v1 pendientes. Conserva las clasificaciones v1 aceptadas hasta que el usuario solicite reanalizarlas. Las decisiones manuales tienen prioridad.

## Comparación medida

En v1, el margen compara categorías. En v2, compara tipos y las alternativas de revisión. El formato de cada celda es candidato, logit promedio y margen. Los márgenes se muestran redondeados.

| Muestra | Esperado | v1 candidato / logit / margen | v1 resultado | v2 candidato / logit / margen | v2 resultado o motivo de revisión |
|---|---|---|---|---|---|
| Retrato de Grace Hopper | Fotografía | Foto / −12,01 / 0,35 | Sin clasificar, desacuerdo | Foto / −6,35 / 6,12 | Vida real |
| Retrato de muestra de Pillow | Fotografía | Otro / −12,43 / 0,20 | Sin clasificar, otro medio | Foto / −7,19 / 5,25 | Vida real |
| Retrato de astronauta | Fotografía | Foto / −11,52 / 0,26 | Sin clasificar, desacuerdo | Foto / −8,16 / 3,62 | Sin clasificar, señal débil |
| Grupo de baloncesto | Fotografía | Foto / −4,43 / 3,12 | Vida real | Foto / −4,43 / 3,27 | Vida real |
| Fotógrafo en exteriores | Fotografía | Foto / −4,08 / 5,46 | Vida real | Foto / −4,08 / 5,46 | Vida real |
| Dos personas en escena deportiva | Fotografía | Foto / −12,60 / 1,30 | Sin clasificar, desacuerdo | Foto / −11,80 / 2,10 | Sin clasificar, señal débil |
| Gato | Fotografía | Foto / −7,67 / 1,96 | Vida real | Foto / −6,96 / 2,67 | Vida real |
| Gato con saturación modificada | Fotografía editada | Foto / −7,72 / 2,01 | Vida real | Foto / −6,73 / 3,00 | Vida real |
| Yosemite | Paisaje fotográfico | Foto / −7,44 / 2,41 | Vida real | Foto / −5,55 / 4,73 | Vida real |
| Calle y autobús | Fotografía | Foto / −10,45 / 2,14 | Sin clasificar, señal débil | Foto / −9,41 / 3,18 | Sin clasificar, señal débil |
| Página impresa escaneada | Documento físico | Documento / −1,40 / 4,14 | Vida real | Documento / −1,40 / 4,14 | Vida real |
| Sylva | Anime 2D | Anime / −3,30 / 3,62 | Arte digital | Anime / −3,30 / 7,13 | Arte digital |
| Sunset | Pintura digital | Dibujo / −2,58 / 4,97 | Arte digital | Dibujo / −3,47 / 4,27 | Arte digital |
| Boceto simple generado | Dibujo | Otro / −6,02 / 0,84 | Sin clasificar, otro medio | Otro / −6,02 / 0,73 | Sin clasificar, predomina la evidencia de medio ambiguo |
| Suzanne | Render 3D estilizado | Render / −6,38 / 1,47 | Arte digital | Render / −1,66 / 5,28 | Arte digital |
| Escena de Cycles | Render 3D fotorrealista | Render / −6,56 / 3,73 | Arte digital | Render / −5,39 / 2,03 | Sin clasificar, cerca de foto |
| Imagen blanca | Ambigua | Otro / −6,95 / 0,20 | Sin clasificar, otro medio | Otro / −6,95 / 0,20 | Sin clasificar, predomina la evidencia de medio ambiguo |

El flujo unificado procesó después cinco copias en una base SQLite temporal. SigLIP 2 guardó `retrato`, `gato`, `documento` y `texto visible` en tres imágenes. PixAI guardó 22 predicciones para Sylva. La escena fotorrealista quedó en revisión con su motivo guardado. Se comprobó la integridad de las copias antes y después del análisis. El conjunto incluyó un documento escaneado, con cobertura pendiente para documentos fotografiados en escena.

## Fuentes de las muestras

- Retrato, gato, página y fotógrafo. [scikit-image](https://scikit-image.org/docs/0.25.x/api/skimage.data.html)
- Retratos adicionales. [Matplotlib](https://github.com/matplotlib/matplotlib/blob/v3.10.1/lib/matplotlib/mpl-data/sample_data/grace_hopper.jpg), [Pillow](https://github.com/python-pillow/Pillow/blob/main/Tests/images/hopper.jpg)
- Grupo y escenas de exteriores. [OpenCV](https://github.com/opencv/opencv/blob/4.11.0/samples/data/basketball1.png), [autobús de Ultralytics](https://github.com/ultralytics/assets/blob/main/im/bus.jpg), [escena deportiva de Ultralytics](https://github.com/ultralytics/assets/blob/main/im/zidane.jpg), [paisaje de Jon Sullivan](https://commons.wikimedia.org/wiki/File:Yosemite_valley.jpg)
- Arte digital. [Sylva de Cyastis](https://commons.wikimedia.org/wiki/File:Sylva_vector_art.svg), [Sunset de Raghukamath](https://commons.wikimedia.org/wiki/File:Sunset_-_Landscape_digital_painting_made_in_krita.png), [Suzanne de Psycho](https://commons.wikimedia.org/wiki/File:Blender3D_Suzanne_Render.png), [escena de Cycles de KaiaVintr](https://commons.wikimedia.org/wiki/File:Rendering_techniques_example,_path_tracing,_realistic,_Blender_Cycles.jpg)
