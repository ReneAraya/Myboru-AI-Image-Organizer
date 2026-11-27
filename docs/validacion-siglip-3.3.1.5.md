# Validación de SigLIP 2 en Myboru 3.3.1.5

La comparación usó 14 copias temporales de las muestras de la etapa anterior. Ambas reglas usaron los mismos pesos locales en CUDA con la red bloqueada. Dos retratos tienen el mismo sujeto. Esta muestra permite comparar casos concretos y deja pendiente una evaluación más amplia. [Fuentes de las imágenes y evaluación v1/v2](validacion-siglip-3.3.1.4.md).

## Resultado por grupo

| Grupo esperado | Muestras | Identificadas v2 → v3 | En revisión v2 → v3 | Tipo incorrecto v2 → v3 |
|---|---:|---:|---:|---:|
| Fotografías | 9 | 6 → 8 | 3 → 1 | 0 → 0 |
| Renders 3D | 2 | 1 → 1 | 1 → 1 | 0 → 0 |
| Anime 2D y documento escaneado | 2 | 2 → 2 | 0 → 0 | 0 → 0 |
| Imagen blanca | 1 | — | 1 → 1 | 0 → 0 |

Los valores son logits de similitud. El margen se mide contra el siguiente tipo o medio. En la escena deportiva, la cifra de v3 corresponde al segundo encuadre que confirmó el resultado. Las demás cifras corresponden al encuadre original.

| Muestra | Tipo esperado | Candidata original v2 | Logit y margen v2 | Logit y margen v3 | Resultado v3 |
|---|---|---|---|---|---|
| Retrato de astronauta | Foto | Foto | −8,16 / 3,62 | −7,35 / 4,42 | Vida real |
| Escena deportiva | Foto | Foto | −11,80 / 2,10 | −6,97 / 5,06 | Vida real |
| Calle y autobús | Foto | Foto | −9,41 / 3,18 | −8,13 / 4,46 | Sin clasificar por evidencia débil en ambos encuadres |
| Suzanne | Arte 3D estilizado | Render | −1,66 / 5,28 | −1,66 / 5,28 | Arte digital |
| Escena de Cycles | Arte 3D fotorrealista | Render | −5,39 / 2,03 | −5,39 / 2,03 | Sin clasificar por cercanía a foto |

El retrato y la escena deportiva favorecían Vida real en v2. La fuerza absoluta de esa evidencia quedaba bajo el mínimo de −8 logits. La descripción de retrato formal confirmó el primer caso. Para el segundo, el encuadre rectangular sin estirar confirmó el tipo. La segunda vista se usa únicamente cuando la primera ya favorece una foto de forma consistente, supera el margen mínimo y falla por fuerza absoluta. La v3 conserva los umbrales de la v2 y el margen especial de 2,5 entre fotografía y render fotorrealista.

## Reanálisis en SQLite temporal

Un lote explícito de cuatro resultados en revisión de v2 recuperó dos fotos y conservó dos casos ambiguos con sus motivos. Las cuatro predicciones anteriores quedaron en el historial. Un quinto registro con tipo manual permaneció intacto y una etiqueta previa de PixAI se conservó. Las dos fotos recuperadas quedaron como Vida real con cero etiquetas de objetos aceptadas por el vocabulario general. Se verificó que las copias mantuvieran su contenido.
