# Validación de SigLIP 2 v5 en Myboru 3.3.1.9

## Decisión

`myboru-siglip2-prompts-v5` añade seis pares de descripciones de fotografía para cosplay, pelucas, maquillaje y vestuario, convenciones, disfraces de personajes y fotos con colores estilizados. Los seis pares pertenecen a Vida real. Se conservan los criterios de acuerdo, los mínimos de −8 y −10, el margen habitual de 1,25 y las separaciones especiales de 2,5. Los diagnósticos guardados conservan su propia versión.

## Comparación

Se usaron 40 muestras temporales con SigLIP 2 Base local en CUDA y conexiones bloqueadas. Las variantes compartieron las mismas representaciones de las imágenes y los mismos logits para las descripciones comunes. La comparación aisló cada parámetro antes de ensayar combinaciones. El margen experimental de 1,10 solo cambió la regla principal. La separación individual de la vía excepcional y los límites especiales siguieron iguales.

| Variante | Fotos de cosplay correctas | Aciertos | Errores | Sin clasificar |
|---|---:|---:|---:|---:|
| v4 | 0/8 | 20 | 4 | 16 |
| Seis pares nuevos, versión v5 | 8/8 | 29 | 2 | 9 |
| Mínimo habitual −8,20 | 0/8 | 21 | 4 | 15 |
| Mínimo excepcional −10,10 | 0/8 | 20 | 4 | 16 |
| Margen habitual 1,10 | 0/8 | 20 | 4 | 16 |
| Pares nuevos y mínimo habitual −8,20 | 8/8 | 30 | 2 | 8 |
| Pares nuevos y mínimo excepcional −10,10 | 8/8 | 29 | 2 | 9 |
| Pares nuevos y margen habitual 1,10 | 8/8 | 29 | 2 | 9 |

El conjunto consta de 20 fotografías, 15 obras digitales y 5 controles cuya respuesta esperada es abstenerse. Al sumar los aciertos se cuentan únicamente las clasificaciones en Vida real o Arte digital. Con v4, dos fotos de cosplay se confundieron con arte y seis quedaron pendientes. V5 recuperó las dos fotos de referencia y las seis que se agregaron para comprobación. También identificó un recorte borroso de otra fotografía. La combinación con −8,20 recuperó una foto deportiva adicional. Se mantuvo −8 para limitar el cambio a la mejora dirigida de cosplay.

Las dos ilustraciones de personajes disfrazados siguieron en Arte digital. Los controles de capturas y collage siguieron pendientes. Un render conservó el resultado de revisión por cercanía a fotografía. V4 y v5 confundieron los mismos dos retratos sintéticos fotorrealistas con fotografías. Estas mediciones cubren ejemplos concretos y dejan abierta la distinción entre fotografía y síntesis fotorrealista.

### Muestras

- Referencias de cosplay de Andrew Evans y Gage Skidmore. [FanimeCon 2009](https://commons.wikimedia.org/wiki/File:FanimeCon_2009_-_Goku_cosplay.jpg), [Phoenix Comicon 2017](https://commons.wikimedia.org/wiki/File:Phoenix_Comicon_2017_-_Goku_cosplay.jpg).
- Seis fotos de comprobación. [Eevee](https://commons.wikimedia.org/wiki/File:Japan_Expo_2013_-_Eevee_Cosplayers.jpg), [Jinx](https://commons.wikimedia.org/wiki/File:Cosplay_of_Jinx_from_League_of_Legends_at_Japan_Expo_2016_(50688932956).jpg), [Wikipe-tan](https://commons.wikimedia.org/wiki/File:Cosplay_of_Wikipe-tan_(in_maid_dress)_at_NOiZUcon_2023.jpg), [Kratos](https://commons.wikimedia.org/wiki/File:Japan_Expo_2013_-_Female_Kratos_Cosplayer.jpg), [Karlach](https://commons.wikimedia.org/wiki/File:Japan_Expo_2024_-_Cosplay_of_Karlach_2.jpg), [Naruto](https://commons.wikimedia.org/wiki/File:Japan_Expo_2013_-_Naruto_Cosplayer.jpg).
- Ilustraciones de vestuario y retratos sintéticos de control. [Halloween](https://commons.wikimedia.org/wiki/File:Wikipe-tan_dressed_in_a_Halloween_costume.png), [Joker](https://commons.wikimedia.org/wiki/File:Wikipe-tan_Joker_cosplay.png), [StyleGAN2 de NVlabs](https://github.com/NVlabs/stylegan2).
- Fotos, arte, bocetos y renders de comparaciones anteriores. Se añadieron una ilustración desaturada, otra reducida sobre fondo neutro, una interfaz simulada con anime y un retrato fotográfico con color estilizado. [Validación de v4](validacion-siglip-3.3.1.7.md), [reanálisis de 3.3.1.8](validacion-etiquetas-3.3.1.8.md).

## Diagnósticos comunicados

**Enji.** Los pares compartidos de fotografía son débiles incluso en el encuadre sin estirar. El mejor de los pares compartidos en ese encuadre tiene media aproximada de −11,79. El prefijo `aspect:` indica que la primera vista ganó como fotografía, pasó el margen principal y falló por evidencia débil. Faltan los demás logits para identificar el rival y comprobar el efecto de las nuevas descripciones en los originales. En las fotos públicas de cosplay, las descripciones de convención o retrato con maquillaje aportaron una señal fotográfica más fuerte.

**Dragon Ball.** La media del par `anime` es −10,015 con los valores mostrados. Queda 0,015 por debajo del mínimo excepcional de v4 y también por debajo de −8. Si ese par gana el tipo visual, la aceptación excepcional requiere acuerdo de ambas descripciones, un margen de 2,5 sobre el siguiente tipo o medio y 1,25 entre la puntuación menor del par y la mejor descripción rival. Con los valores comunicados, el siguiente promedio debería ser como máximo −12,515 y el mayor logit individual rival como máximo −11,71. Los dos valores disponibles no determinan esas condiciones.

Una simulación con los demás logits suficientemente bajos pasó al bajar el mínimo excepcional a −10,10. En controles simulados con desacuerdo o separación insuficiente, siguió pendiente. Otro control desplazó todos los logits de cada retrato sintético por una constante hasta −10,015 para conservar sus márgenes y su orden. Con ese desplazamiento, −10 dejó ambos pendientes y −10,10 los aceptó erróneamente como Vida real. Ninguna imagen de la comparación real mejoró al bajar el mínimo excepcional. Se conservó el valor de −10.

## Integración

El cargador integrado reprodujo las 40 decisiones de la variante seleccionada. El reanálisis global, iniciado explícitamente en SQLite temporal, recuperó dos fotos de cosplay en origen y destino y conservó un render en revisión. Guardó los diagnósticos anteriores y respetó un tipo y una etiqueta manuales. Se verificaron las huellas de los originales. La validación de las 14 imágenes del usuario queda pendiente de su revisión manual.
