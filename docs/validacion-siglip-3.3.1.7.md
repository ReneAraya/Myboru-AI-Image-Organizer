# Validación de SigLIP 2 en Myboru 3.3.1.7

Se compararon las reglas v3 y v4 con los mismos archivos de prueba y los mismos pesos locales de SigLIP 2 Base. La inferencia se ejecutó en CUDA en una RTX 2060 con las conexiones y la resolución DNS bloqueadas en el proceso. El conjunto incluye siete casos públicos y cinco controles o dibujos generados para la comparación. Es una muestra de diagnóstico pequeña que incluye casos usados al ajustar la regla. No permite estimar la precisión general. [Procedencia de las muestras públicas](validacion-siglip-3.3.1.4.md).

## Interpretación de las puntuaciones

- Cada logit es la similitud coseno entre la imagen y una descripción, multiplicada por la escala aprendida positiva del modelo y desplazada por su sesgo. El signo del logit depende de ese desplazamiento. Las diferencias cancelan el sesgo con el mismo modelo y encuadre. Los logits no son porcentajes de confianza de un tipo visual. [Implementación de SigLIP en Transformers 4.57.6](https://github.com/huggingface/transformers/blob/v4.57.6/src/transformers/models/siglip/modeling_siglip.py#L965-L977).
- Cada categoría específica tiene dos formulaciones, con el mismo peso en el promedio. Para cada tipo o medio se toma el promedio de su par más fuerte. El margen es el mejor promedio menos el de su siguiente tipo o medio, por lo que también puede comparar contra pantalla o medio mixto. El diagnóstico rotula aparte la diferencia firmada **Vida real menos Arte digital**. Añadir pares puede cambiar el máximo de un tipo al darle más candidatos. La puntuación no se multiplica ni se diluye por el tamaño del grupo.
- El ejemplo reportado tenía un promedio anime de −8,65 y un margen de 6,04 sobre la siguiente alternativa. Vida real menos Arte digital era −15,03 − (−8,65) = −6,38. El mínimo absoluto de −8 de la v3 explicaba el rechazo incluso con esa separación. Los totales publicados no determinan por sí solos la decisión v4, que también examina los logits de cada descripción. Una prueba numérica reprodujo ambos márgenes y verificó resultados distintos cuando una de las dos descripciones aporta evidencia insuficiente.
- La v4 mantiene el mínimo habitual de −8, el acuerdo de ambos textos sobre el tipo y el margen habitual de 1,25. En el intervalo entre −10 y −8 exige un margen de al menos 2,5 y que incluso el logit menor del par ganador supere por 1,25 el mayor logit de cualquier descripción de otro tipo o medio. Conserva las reglas especiales de documentos y renders fotorrealistas. Incluye un par de descripciones para medios mixtos que compite con los tipos visuales.

## Comparación en CUDA

Los pares de cifras indican logit medio y margen, redondeados a dos decimales.

| Muestra | Tipo esperado | v3 | v4 |
|---|---|---|---|
| Retrato de astronauta | Vida real | Vida real −7,35 / 4,42 | Vida real −7,35 / 4,42 |
| Calle con autobús | Vida real | Pendiente −8,13 / 4,46 | Vida real −8,13 / 4,46 |
| Gato | Vida real | Vida real −6,96 / 2,67 | Vida real −6,96 / 2,67 |
| Baloncesto | Vida real | Vida real −4,43 / 3,27 | Vida real −4,43 / 3,27 |
| Sylva | Arte digital | Arte digital −3,95 / 6,56 | Arte digital −3,95 / 6,56 |
| Dibujo lineal de una flor | Arte digital | Pendiente −9,17 / 0,28 | Pendiente −9,17 / 0,28 |
| Suzanne estilizada | Arte digital | Arte digital −1,66 / 5,28 | Arte digital −1,66 / 5,28 |
| Escena fotorrealista de Cycles | Arte digital | Pendiente −5,39 / 2,03 | Pendiente −5,39 / 2,03 |
| Imagen blanca | Abstención | Pendiente −6,95 / 0,20 | Pendiente −6,95 / 0,20 |
| Collage de retrato e ilustración | Abstención | Arte digital −4,12 / 5,82 | Pendiente −4,12 / 3,60 |
| Captura simulada | Abstención | Pendiente −1,73 / 6,29 | Pendiente −1,73 / 6,29 |
| Página digital generada | Abstención | Pendiente −5,55 / 0,61 | Pendiente −5,55 / 0,61 |

De las ocho muestras con tipo esperado, v3 acertó cinco y dejó tres pendientes. V4 acertó seis y dejó dos pendientes. Ninguna regla confundió esos ocho ejemplos entre Arte digital y Vida real. Entre los cuatro controles, v3 clasificó indebidamente el collage y v4 dejó los cuatro pendientes.

## Validación en SQLite

El reanálisis global procesó cuatro copias de origen y destino en dos lotes con una sola carga de SigLIP 2. Identificó dos fotos y una ilustración, y dejó el render fotorrealista pendiente. El retrato quedó identificado en Organización con cero etiquetas descriptivas aceptadas. La foto de calle obtuvo la etiqueta «transporte público». Se conservaron las dos predicciones anteriores v3 con sus logits, el tipo manual de una quinta copia, un rating histórico de PixAI y el contenido de todos los archivos.
