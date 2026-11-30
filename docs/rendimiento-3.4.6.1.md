# Myboru 3.4.6.1

## Rendimiento de Organizar

En 3.4.6, alternar imágenes con y sin propuestas cambiaba la altura reservada debajo de la cuadrícula. Cuando ese cambio alteraba su capacidad, Organizar lanzaba otro refresco de página y volvía a mostrar «Consultando etiquetas». Biblioteca reservaba espacio y no hacía esas consultas al seleccionar. En ambas pestañas, abrir el visor consultaba SQLite y construía el editor en el hilo de interfaz antes de presentar la imagen. Tras mover, el refresco forzado de Ubicaciones emitía otro cambio incluso cuando sus raíces seguían disponibles.

La selección usa las etiquetas de la página. El visor las presenta junto a la vista previa y carga los detalles del editor por separado, con una conexión SQLite por trabajador, una caché de 16 entradas por editor y un identificador de solicitud que descarta resultados anteriores. Los cambios de etiquetas, tipos y análisis invalidan la caché correspondiente. Organizar agrupa las consultas de destinos por página y reutiliza las miniaturas y etiquetas de las filas vigentes después de mover o eliminar. SQLite sigue reconciliando filtros, disponibilidad y contadores.

### Comparación reproducible

```powershell
.\.venv\Scripts\python.exe -B tests\benchmark_organization_ui.py --baseline bb74595
```

4.400 imágenes indexadas, 132.000 vínculos de etiquetas y 400 BMP pequeños. Qt offscreen. Se mide el tiempo hasta actualizar el estado visible, o hasta el primer fotograma del visor. La selección y sus etiquetas se miden con la mediana de diez cambios. El refresco tras mover o eliminar empieza con SQLite ya confirmado. Las lecturas SQL incluyen actividad asociada durante 260 ms adicionales. La pausa del hilo de interfaz se estima con el mayor intervalo de un temporizador de 5 ms.

| Acción | Organizar ms | Organizar SQL | Biblioteca ms | Biblioteca SQL |
| --- | ---: | ---: | ---: | ---: |
| Selección visible | 5,38 → 4,99 | 339 → 2 | 3,63 → 4,91 | 0 → 2 |
| Etiquetas de la selección | 5,38 → 4,99 | incluidas | 3,63 → 4,91 | incluidas |
| Vista previa del visor | 65,88 → 42,59 | 4 → 3 | 72,86 → 38,17 | 4 → 4 |
| Etiquetas del visor | 53,23 → 9,56 | incluidas | 56,97 → 9,48 | incluidas |
| Refrescar tras mover | 117,93 → 58,98 | 79 → 16 | 75,24 → 54,38 | 21 → 13 |
| Refrescar tras eliminar | 59,79 → 59,49 | 40 → 16 | 51,05 → 52,44 | 12 → 12 |
| Aplicar filtro | 57,11 → 55,58 | 34 → 10 | 35,84 → 38,48 | 5 → 5 |

En la comparación, el mayor intervalo del temporizador fue de 53,27 → 22,43 ms en Organizar y 57,20 → 24,89 ms en Biblioteca. Las acciones medidas del bloque A no ejecutaron lecturas SQLite en el hilo principal tras el cambio. Los datos caracterizan el catálogo temporal y no representan una medición de la colección real ni del escritorio de Windows.

## Etiquetas de la imagen

En Organizar, la cuadrícula y el visor muestran el tipo visual amarillo, las personas, las etiquetas y las propuestas en una sola fila. Las propuestas pendientes tienen borde discontinuo. Su puntuación se consulta en la descripción emergente. Si una propuesta coincide con una etiqueta, el clic izquierdo conserva el filtro de la etiqueta y el clic derecho ofrece confirmar la propuesta, filtrar por anime o asignarlo cuando corresponda. En una propuesta que aparece por separado, el clic izquierdo inicia la confirmación y el derecho activa o quita su filtro. El editor del visor conserva las acciones para confirmar, editar y quitar etiquetas.

Cuando la fila desborda, la barra horizontal dispone de su propia altura. Se puede arrastrar o usar Mayús más la rueda para recorrer etiquetas largas.

## Paginación y herramientas

Biblioteca y Organizar comparten un paginador con primera, anterior, siguiente y última. Los números permiten saltar hasta dos páginas hacia atrás y cinco hacia delante. La página activa se marca. El total está disponible en la ayuda emergente y en el nombre accesible del paginador. Con poco ancho se reducen los números intermedios. Los saltos aplican el filtro vigente y conservan las selecciones compatibles.

La barra de Organizar toma la altura de sus controles. **Más acciones** muestra los botones que no caben y reutiliza sus menús. Las acciones que el perfil oculta no se ofrecen en ese menú. En la comparación offscreen de 1.180 × 826, la barra pasó de 72 a 26 px y la cuadrícula, con la fila de etiquetas unificada, de 408 a 496 px de alto.

## Validación manual pendiente

- Etapas visuales de Análisis.
- Movimiento sin ventana final de resultados.
- Vista previa y Deshacer tras mover.
- Opción «Cambiar persona…».
- Reconocimiento automático con fotografías nuevas.
- Selector de grupos establecidos y detectados.
- Navegación, etiquetas y densidad visual en el escritorio de Windows.
