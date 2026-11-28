# Reconocimiento facial local en Myboru

## Buscar y revisar personas

1. En **Análisis**, marca **Incluir análisis facial** al analizar rutas de origen o reanalizar imágenes. Para un conjunto concreto, selecciona fotografías en Biblioteca u Organizar y usa **Analizar rostros de una selección…**. El análisis acepta Vida real y Sin clasificar.
2. En **Organizar**, los perfiles Vida real y Ambos muestran el selector sobre los retratos circulares. **Grupos detectados** muestra grupos con al menos un rostro de origen pendiente de confirmar. **Grupos establecidos** muestra a las personas del catálogo, incluidas aquellas que solo tienen fotos en Biblioteca. Si una persona carece de un retrato disponible, aparece su inicial. El selector recuerda su opción durante la sesión.
3. En las siguientes fotografías analizadas, Myboru compara cada rostro con referencias confirmadas. **Coincidencias y rostros pendientes** permite confirmar una sugerencia, rechazarla o elegir otra persona. **Personas conocidas** muestra las fotografías y distingue identificaciones manuales y automáticas.
4. En Biblioteca, los perfiles Vida real y Ambos muestran la fila de personas confirmadas con su primer rostro manual vigente. Pulsa un retrato para filtrar y **Quitar filtro** para volver a la búsqueda anterior. El filtro se combina con las etiquetas y el ámbito de la vista, y conserva los diez espacios de etiquetas. También puedes pulsar un nombre en las etiquetas de la imagen o usar **Personas…**.

En ambas vistas, el clic izquierdo sobre un retrato o una etiqueta de persona filtra la cuadrícula actual. El clic derecho ofrece acciones de revisión y asociación. En **Organizar**, abre **Revisar grupo…** y arrastra los rostros elegidos a **Retirar del grupo**, o abre **Revisar persona…** para corregir una identidad existente.

Para asociar nuevas fotos sin filtrar por una persona, elige **Grupos establecidos** y arrastra la selección al retrato. Puedes hacerlo con **Sin grupo facial** activo. Si hay varios rostros, elige el correcto en la revisión antes de guardar. La asociación desde la fila de retratos conserva el archivo en su ruta de origen. El selector de retratos funciona de forma independiente de los filtros de la cuadrícula. Desde una etiqueta de persona en Organizar, la propuesta de traslado sigue pidiendo su propia confirmación.

En **Biblioteca**, arrastra la selección a una miniatura de persona o abre **Revisar rostros de la selección…** desde una fotografía. Elige el rostro que quieras corregir y usa **Cambiar persona…** para seleccionar o crear el nombre correcto. Myboru pide confirmación al sustituir una identidad. Las correcciones conservan las demás personas de la fotografía y los archivos en su ubicación.

En el visor o la revisión, usa **Marcar rostro manualmente…** y dibuja un rectángulo alrededor del rostro. Myboru analiza la región con YuNet y SFace. Si verifica un solo rostro, puedes asociarlo a una persona o grupo. Si la extracción falla, puedes asociar la fotografía a una persona. Ese vínculo aparece en las etiquetas y filtros y queda fuera de las referencias de reconocimiento. Desde el mismo diálogo puedes editar o retirar una región guardada. **Deshacer revisión** revierte el cambio.

Puedes abrir toda la revisión desde **Análisis → Revisar grupos y personas…**. Allí puedes renombrar, desactivar nuevas coincidencias automáticas, quitar asociaciones, separar rostros y fusionar grupos mediante confirmación. Confirmar o fusionar un grupo propaga el nombre a sus miembros. Para usar un rostro como referencia de reconocimiento, revísalo de forma individual. **Deshacer revisión** revierte la última operación disponible. Si una confirmación creó un nombre, deshacer restaura las asociaciones y deja el nombre disponible en Personas conocidas. **Diagnóstico…** muestra el modelo, la decisión, las similitudes y los tiempos por fase.

## Filtro facial en Organizar

En Vida real y Ambos, el desplegable de estado facial combina sus resultados con el tipo, las etiquetas y los demás filtros de Organizar. Las opciones faciales se aplican a imágenes de Vida real y, cuando están en la vista, a las Sin clasificar. Los contadores consultan las asociaciones vigentes de SQLite.

- **Todas las imágenes** quita únicamente el filtro facial.
- **Sin grupo facial** muestra imágenes sin grupo vigente ni persona asociada. Incluye fotos sin detecciones y rostros o regiones manuales que siguen sin grupo ni persona.
- **Con grupo pendiente** muestra imágenes de un grupo con al menos un rostro vigente sin identidad confirmada. Cuenta el estado del grupo completo, aunque la foto visible ya tenga una persona confirmada.
- **Con persona confirmada** muestra imágenes con al menos una identidad confirmada de forma manual o automática. Incluye los vínculos manuales de fotografía sin embedding.

Una foto puede aparecer en **Con grupo pendiente** y **Con persona confirmada**.

## Criterio y procesamiento

- Una asociación automática requiere dos referencias manuales de fotos distintas, confianza del detector de al menos **0,90** y un rostro de al menos **64 px** en ambos ejes de la imagen procesada. La primera similitud debe alcanzar **0,86**, la segunda **0,82** y esa segunda referencia debe superar en **0,10** a la mejor referencia de otra persona. Las personas desactivadas siguen compitiendo para evitar atribuir sus fotos a otra persona. Coincidencias desde **0,66** con evidencia insuficiente se mandan a revisión. Las similitudes son valores coseno y estos umbrales provisionales deben validarse con fotos representativas.
- El reconocimiento usa referencias confirmadas individualmente con la misma versión del modelo. Se comparan hasta ocho por persona en bloques y se descartan copias con la misma huella. Una coincidencia automática se puede confirmar explícitamente para convertirla en referencia.
- Para rostros desconocidos, el índice de proyecciones de SQLite limita la búsqueda en catálogos grandes a 24 grupos candidatos. Cada propuesta compara hasta ocho miembros activos del grupo. Conserva el umbral tentativo **0,68** y el margen **0,08**. La búsqueda aproximada puede dejar separados rostros similares. Los grupos se fusionan desde la revisión manual.
- La detección y la extracción se inician a petición, con una sesión de inferencia activa, carga diferida y reutilización de resultados SQLite. Pausa y reanudación operan entre archivos. Cancelar conserva las transacciones de imágenes completadas. La preferencia sonora se aplica al finalizar. Los tiempos de detección, extracción y comparación se guardan por archivo.
- SQLite v16 añade regiones manuales y vínculos de fotografía y conserva las ejecuciones y nombres de las versiones anteriores. Los resultados v14 carecen de tamaño de detección medido y siguen disponibles para consulta manual. Si se reindexa una foto modificada, las asociaciones de la huella anterior dejan de aparecer en los filtros y vistas activas. SigLIP 2, PixAI y WD se mantienen separados del reconocimiento facial.

## Modelos y entorno

| Componente | Procedencia | SHA-256 | Licencia |
| --- | --- | --- | --- |
| YuNet 2023mar | [ONNX oficial de OpenCV Zoo](https://github.com/opencv/opencv_zoo/blob/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx) | `8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4` | [MIT](https://github.com/opencv/opencv_zoo/blob/main/models/face_detection_yunet/LICENSE) |
| SFace 2021dec | [ONNX oficial de OpenCV Zoo](https://github.com/opencv/opencv_zoo/blob/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx) | `0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79` | [Apache 2.0](https://github.com/opencv/opencv_zoo/blob/main/models/face_recognition_sface/LICENSE) |
| OpenCV 4.14 | [Rueda CPU Windows x64](https://pypi.org/project/opencv-python-headless/4.14.0.94/) | `cbed65415b8f6a9541c705afe3e64795840524d0ff3bc58f507826284a1dc64b` | [Apache 2.0 y avisos de la rueda](https://github.com/opencv/opencv-python#licensing) |

La sección **Rostros** de **Configuración → Modelos locales** importa y verifica el par de archivos ONNX. El cargador verifica sus tamaños y SHA-256 antes de abrir los pesos en memoria. La rueda CPU se probó en un proceso temporal con CPython 3.14.3, NumPy 2.5.5, PySide6 6.12.0, PyTorch 2.10.0 y ONNX Runtime 1.30.0 mediante un búfer ONNX sintético inválido. Esta prueba comprueba la carga del entorno y la API. La opción **Preferir CUDA** usa un destino compatible si OpenCV lo ofrece. La rueda estándar funciona con CPU y la RTX 2060 sigue siendo un equipo de referencia para una futura prueba de CUDA. [OpenCV para Python](https://github.com/opencv/opencv-python)

## Privacidad y borrado

Los originales se abren en modo lectura. Las vistas previas y los recortes se usan en memoria. SQLite guarda los embeddings y las asociaciones localmente y el diagnóstico muestra datos técnicos. **Eliminar persona y rostros…** elimina su nombre, sus asociaciones y sus vectores vinculados en el catálogo activo, incluidos los históricos que correspondan. Los rostros corregidos y asignados a otra persona se conservan. La operación vacía el historial de deshacer facial y registra solo fecha y cantidad de rostros eliminados. Conserva los originales. Las copias de seguridad previas conservan la información del momento de su creación y se pueden gestionar por separado.

## Estado de validación

La etapa 3.4.2 ejecutó YuNet y SFace oficiales en CPU sin conexión sobre retratos ficticios y un catálogo temporal. Consulta los [resultados de la validación facial](validacion-facial.md) y la [preparación del instalador](distribucion-windows.md).
