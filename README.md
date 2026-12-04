# Myboru – AI Image Organizer

Biblioteca local con visor, búsqueda y etiquetas. El catálogo conserva las etiquetas, confirmaciones y sesiones de inferencia, además de los registros históricos de comparación.

Indexador local de imágenes para Windows 10 (1809 o posterior) y Windows 11 de 64 bits. Requiere Python 3.14. [Compatibilidad de PySide6](https://doc.qt.io/qtforpython-6/overviews/qtdoc-supported-platforms.html).

## Abrir la aplicación

1. Abre esta carpeta en el Explorador.
2. Haz doble clic en **Myboru.bat** o **AnimeLibrary.bat**. La ventana principal se abre maximizada y puedes restaurarla o redimensionarla.
3. En **Ubicaciones**, añade una o varias carpetas de origen y configura los destinos independientes de **Arte digital** y **Vida real**. Para los orígenes, usa **Elegir carpetas…**. La aplicación avisa si dos raíces de origen se solapan.
4. En **Ubicaciones → Indexación**, pulsa **Iniciar escaneo**. Desde esa sección puedes ver el avance, pausar, cancelar y reanudar. Para incorporar imágenes que ya están en el destino, marca **Incluir las carpetas de destino** o usa **Indexar carpetas existentes** en el destino correspondiente.
5. Abre **Biblioteca** para buscar imágenes de ambos destinos disponibles. Abre **Organizar** para clasificar y mover imágenes de las carpetas de origen. Cada vista tiene su propio contador.

El orden de las pestañas es **Biblioteca**, **Organizar**, **Ubicaciones**, **Análisis**, **Estadísticas** y **Configuración**.

Para preparar una copia nueva, ejecuta estos comandos en PowerShell desde la carpeta del proyecto. La instalación inicial requiere acceso a los paquetes, incluido PySide6 Essentials. La aplicación funciona sin conexión.

~~~powershell
py -3.14 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --no-cache-dir -e .
~~~

## Versión estable y archivos locales

La etiqueta anotada `v3.2.3-anime-stable` identifica la versión estable de AnimeLibrary. Puedes abrirla con `git switch --detach v3.2.3-anime-stable` y volver a una rama con `git switch main`. La rama `feature/myboru-foundation` contiene los cambios de Myboru a partir de esa versión. El catálogo de Myboru 3.3.1 usa el esquema v10. Para abrir la versión estable con tus datos anteriores, usa un catálogo v8. Myboru puede restaurar y actualizar respaldos v8 y v9.

El repositorio incluye el código, las pruebas, el icono, las migraciones SQLite y la configuración reproducible de PixAI. El catálogo, las miniaturas, las preferencias, las colecciones, los pesos descargados y el entorno `.venv` quedan en el equipo local. Consulta las secciones de PixAI y WD SwinV2 para preparar los modelos en una instalación nueva.

## Perfil y tipo de imagen

Elige **Arte digital**, **Vida real** o **Ambos** en el desplegable **Perfil** de Biblioteca o en **Configuración → Perfil**. Ambas vistas comparten y guardan la misma selección. El perfil aplica su tema y configura las imágenes y herramientas visibles. Arte digital conserva el tema de AnimeLibrary. Vida real usa negro y gris plomo. Ambos usa grafito, azul petróleo e índigo. Las instalaciones que usaban Arte siguen en Arte digital y conservan su configuración de modelos.

En **Configuración → Modelos de IA**, SigLIP 2 aparece en todos los perfiles. Arte digital muestra PixAI y WD SwinV2. Elige el modelo principal y consulta el alternativo, sus estados, importación, pruebas y ajustes. Vida real muestra también YuNet y SFace. Ambos reúne las tres secciones según su función.

En **Filtros** de Biblioteca, **Solo este perfil** muestra los tipos clasificados del perfil elegido. **Ver todos los tipos** incluye los pendientes y los demás tipos. **Ver imágenes sin clasificar** muestra solo los pendientes. Las tres vistas están disponibles en cada perfil y conservan su tema y preferencia guardada. El filtro se combina con la búsqueda y SFW/NSFW y se aplica también en el visor y la paginación. Biblioteca sigue mostrando las imágenes en ubicaciones de destino disponibles.

Para corregir una imagen, usa **Tipo de imagen** en su menú contextual. Para cambiar varias, selecciónalas y abre el menú contextual de una de ellas. Las decisiones manuales se guardan por separado de las etiquetas y de SFW/NSFW. La actualización recupera como Arte digital las asignaciones manuales de anime acompañadas de un movimiento por anime completado y con la misma huella del archivo actual. Conserva las decisiones manuales y las revisiones vigentes de SigLIP 2. Las demás imágenes históricas sin tipo quedan accesibles en **Ver imágenes sin clasificar** y se pueden evaluar con SigLIP 2 cuando el usuario lo solicite.

**Análisis de arte** habilita el especialista elegido. La barra inferior de la selección y del visor muestra el tipo, los nombres de personas cuando corresponda y las etiquetas descriptivas.

## Analizar imágenes

En **Análisis → Analizar rutas de origen**, Myboru busca archivos en los orígenes configurados y procesa los que tengan trabajo pendiente. Marca **Incluir análisis facial** para añadir detección y reconocimiento después del análisis visual. Las fases comparten progreso, tiempo, pausa, reanudación, cancelación y el aviso sonoro de Configuración. Las estaciones indican el trabajo activo, completado u omitido. **Resumen técnico…** muestra tiempos agregados por modelo. Si hay un escaneo pendiente de otras ubicaciones, el análisis usa el índice actual de origen y conserva ese escaneo.

SigLIP 2 identifica el tipo y etiqueta las imágenes de Vida real reutilizando el mismo análisis visual. Después libera la GPU y, si corresponde, se inicia PixAI o WD para el Arte digital. Las propuestas se actualizan en Organizar mientras los archivos estén en origen. El perfil activo no limita este alcance. Al cambiar de especialista se mantienen las etiquetas históricas de ambos modelos. Las etiquetas visibles de arte usan el especialista aplicado y las confirmaciones manuales. La clasificación SFW/NSFW conserva su fuente.

El vocabulario piloto de Vida real incluye personas, animales, vehículos, objetos domésticos, comida, naturaleza, arquitectura, documentos y electrónica. Cada etiqueta requiere coincidencia con dos descripciones y compite con el resto del vocabulario. La versión `myboru-siglip2-general-v1` acepta hasta cinco etiquetas, con media de al menos −7,5 logits, cada descripción por encima de −9 logits y una diferencia de hasta 4 logits desde la mejor media. SQLite guarda los logits, la revisión, la versión del vocabulario, el dispositivo y las etiquetas aceptadas. Las puntuaciones son similitudes, y **texto visible** describe la apariencia de la imagen. El reconocimiento de personas usa referencias faciales confirmadas en Análisis.

## Modelos locales y clasificación de tipo

En **Configuración → Modelos de IA → SigLIP 2**, instala **Google SigLIP 2 Base · 224 px** mediante el botón de descarga. Los archivos oficiales (~1,54 GB) se guardan y verifican en `data/models/siglip2-base-patch16-224`. El modelo usa la licencia Apache 2.0. [Ficha de Google SigLIP 2](https://huggingface.co/google/siglip2-base-patch16-224).

Si ya usas las dependencias de PixAI de este proyecto, SigLIP 2 reutiliza PyTorch 2.10, torchvision 0.25 y Transformers 4.57.6. Para una instalación nueva con NVIDIA, instala primero las ruedas CUDA del bloque de PixAI y después el extra `.[siglip2]`. Para instalar solo el clasificador en CPU, usa las ruedas de PyTorch para CPU. [Instalación oficial de PyTorch](https://pytorch.org/get-started/previous-versions/).

Una vez instalado, el cargador abre la configuración, el tokenizador y los pesos directamente desde la carpeta local. Una instalación ausente o incompleta detiene la carga. La descarga se realiza desde la acción explícita de instalación. **Automático** intenta CUDA y pasa a CPU si no puede usar la GPU. Puedes elegir **Solo CPU**. PixAI, WD y SigLIP 2 comparten un único turno de inferencia. El selector de perfil y la instalación del modelo no inician análisis.

Para ejecutar solo la clasificación, elige **Tipo visual** en **Análisis → Reanalizar imágenes** y desmarca **Etiquetas**. El diagnóstico de tipo sigue disponible en el visor.

SigLIP 2 compara dos descripciones por categoría y agrupa la evidencia por tipo. Incluye retratos, grupos, fotografías de paisajes y calles, documentos, anime 2D, ilustración y render 3D. También puntúa capturas, páginas digitales e imágenes ambiguas. Guarda la categoría, los logits, el margen, el dispositivo, la revisión, el método, la fecha y el motivo de revisión cuando corresponde. Las decisiones manuales conservan su propia procedencia. Cuando distingue dibujo de ilustración con evidencia coincidente, también guarda esa categoría específica y la muestra al consultar la etiqueta de tipo en el visor.

### Comparación de la regla vigente

El criterio vigente `myboru-siglip2-prompts-v5` añade seis pares de descripciones fotográficas para distinguir cosplay, vestuario, pelucas, maquillaje, convenciones y edición estilizada. Conserva los umbrales de v4. La vía habitual exige acuerdo de ambas descripciones sobre el tipo, un promedio de al menos −8 y un margen de 1,25 logits sobre el siguiente tipo o medio. La vía excepcional admite promedios desde −10 con un margen de 2,5 y una separación individual de 1,25. Se conserva la separación de 2,5 para documento frente a pantalla y render fotorrealista frente a Vida real. Una segunda vista sin estirar puede corroborar ciertas fotografías con evidencia débil. Las categorías de pantalla y medios ambiguos quedan pendientes.

En 40 muestras temporales, v5 pasó de 0/8 a 8/8 fotos de cosplay reconocidas. El conjunto pasó de 20 a 29 aciertos, de 4 a 2 errores y de 16 a 9 pendientes. Las dos versiones confundieron los mismos retratos sintéticos fotorrealistas con fotografías. En la revisión manual de la colección de prueba comunicada por el usuario, el grupo de cosplay pasó de 0/4 a 3/4 y el ejemplo de anime siguió pendiente. [Evaluación y límites de v5](docs/validacion-siglip-3.3.1.9.md).

Abre una imagen de Biblioteca u Organizar y pulsa **Diagnóstico de tipo…** al pie del panel derecho del visor. Para encontrar las pendientes, activa **Ver imágenes sin clasificar** en la cuadrícula. El diálogo distingue el tipo actual de la predicción guardada, e indica la candidata, el logit medio, el margen y la versión del criterio cuando están disponibles. **Show Details…** muestra los logits por descripción o el mensaje técnico de un fallo, cuando se dispone de ellos. El botón también aparece con resultados incompletos, tipos manuales e imágenes pendientes. En **Análisis → Revisar grupos y personas…** puedes [revisar grupos y reconocer personas conocidas](docs/reconocimiento-facial.md). Biblioteca y Organizar permiten buscar por nombre. La [preparación del instalador offline](docs/distribucion-windows.md) utiliza PyInstaller en modo `onedir`.

En **Etiquetas**, **Reanalizar todas las imágenes sin clasificar** prepara una lista de archivos disponibles de origen y destino, muestra el total y pide confirmación. SigLIP 2 recorre la lista en lotes de hasta 500 con una sola carga del modelo. El progreso muestra el total y el lote actual. El reanálisis usa v5, omite los tipos fijados manualmente y conserva los diagnósticos anteriores en el historial. Las imágenes ambiguas conservan el motivo y solo vuelven a evaluarse en una nueva ejecución solicitada por el usuario.

En **Reanalizar imágenes**, combina los estados **Identificadas**, **Requiere confirmación** y **Sin clasificar**, y las ubicaciones **Rutas de origen** y **Biblioteca**. Los estados seleccionados se suman sin duplicar imágenes. **Sin clasificar** se refiere al tipo visual y **Sin identificar** al estado de organización. El diálogo informa de ambos recuentos y del total elegible antes de confirmar. Puedes repetir etiquetas, tipo visual o ambos e incluir el análisis facial. Las etiquetas solas se aplican a imágenes con tipo compatible. Los tipos confirmados manualmente y el historial se conservan.

### Etiquetas de imágenes seleccionadas

En el menú **Etiquetas de selección** de Biblioteca u Organizar:

- **Quitar etiquetas de imágenes seleccionadas…** muestra el número de imágenes, las etiquetas automáticas por modelo y las manuales que se conservarán. La retirada confirmada guarda un registro de restauración en SQLite y conserva el tipo, las asignaciones de anime, el rating y los archivos.
- **Restaurar última retirada de etiquetas…** recupera las etiquetas que falten cuando el archivo conserva su huella. Si ya existe una etiqueta del mismo origen, prevalece la versión actual.
- **Volver a etiquetar imágenes seleccionadas…** muestra el alcance y los modelos, y solicita confirmación. Reejecuta los modelos aplicables, conserva las decisiones manuales y mantiene los resultados anteriores cuando falla la nueva inferencia. Las imágenes pendientes pasan por SigLIP 2 v5 y pueden conservarse en revisión.

**Reanalizar todas las imágenes sin clasificar** sigue disponible en Etiquetas para pendientes de origen y destino. [Diagnóstico y validación de la etapa 3.3.1.8](docs/validacion-etiquetas-3.3.1.8.md).

### Regla piloto v1 e historial de validación

La regla `myboru-siglip2-prompts-v1` exige que ambas formulaciones elijan la misma categoría. El promedio ganador debe ser al menos −8 y superar al segundo por 1,25 logits. Para documentos físicos se exige un margen de 2,5. Las categorías de pantalla y medio ambiguo siempre quedan **Sin clasificar**. La regla se fijó después de medir una muestra exploratoria con la revisión `75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2`. Los casos aceptados tuvieron promedios de al menos −7,67 y márgenes de al menos 1,47. El collage obtuvo un margen de 1,15. Son criterios conservadores para esta revisión y estas descripciones. Un raster por sí solo puede ser insuficiente para distinguir un documento digital de uno escaneado o un render fotorrealista de una foto. [Documentación de SigLIP 2](https://huggingface.co/docs/transformers/model_doc/siglip2).

Se midieron 15 muestras con los pesos oficiales y la red desactivada. En la RTX 2060, la lectura y puntuación de la muestra tardó 0,75 s y PyTorch registró un pico asignado de 1448 MiB. En CPU tardó 3,39 s. Los tiempos excluyen la carga del modelo. La diferencia máxima entre logits de CPU y CUDA fue de 0,000038 y las decisiones coincidieron. Un fallo CUDA simulado activó la inferencia real por CPU.

En el catálogo temporal, se asignaron 4 imágenes de Arte digital y 4 de Vida real. Quedaron pendientes el retrato, la captura de interfaz, el collage, la página digital y dos muestras adicionales de fotografía e ilustración. La decisión manual quedó intacta. La muestra sirvió para diseñar y comprobar la regla piloto. Su tamaño y selección no permiten estimar precisión general.

Las muestras públicas incluyeron el retrato, el animal, el café y la página escaneada de scikit-image, la escena de baloncesto de OpenCV, el paisaje de Yosemite de Jon Sullivan, *Sylva* de Cyastis, *Animegirl* de j4p4n, *Sunset* de Raghukamath y renders de Psycho y KaiaVintr. La captura, el collage y la página digital fueron generados para la prueba. Los archivos de muestra quedaron fuera de Git. [scikit-image](https://github.com/scikit-image/scikit-image/tree/v0.25.2/skimage/data), [OpenCV](https://github.com/opencv/opencv/blob/4.11.0/samples/data/basketball1.png), [Yosemite](https://commons.wikimedia.org/wiki/File:Yosemite_valley.jpg), [Sylva](https://commons.wikimedia.org/wiki/File:Sylva_vector_art.svg), [Animegirl](https://commons.wikimedia.org/wiki/File:Animegirl.svg), [Sunset](https://commons.wikimedia.org/wiki/File:Sunset_-_Landscape_digital_painting_made_in_krita.png), [render estilizado](https://commons.wikimedia.org/wiki/File:Blender3D_Suzanne_Render.png), [render fotorrealista](https://commons.wikimedia.org/wiki/File:Rendering_techniques_example,_path_tracing,_realistic,_Blender_Cycles.jpg).

## Unidades y rutas

En **Ubicaciones**, **Elegir carpetas…** abre el diálogo nativo en Windows 10 y 11. Usa la barra de direcciones para navegar entre unidades y carpetas. Selecciona una carpeta, añade varias con **Ctrl** o elige un rango con **Mayús**, y pulsa **Añadir** una sola vez. Myboru vuelve a la última carpeta que visitaste en el diálogo, incluso si cancelaste. Guarda las rutas válidas e indica cuáles se rechazaron y por qué. La indexación se inicia desde su propio control.

Ubicaciones guarda las rutas de origen y destino en el catálogo. El destino anterior pasa a **Arte digital** y conserva la organización por anime y series. Para **Vida real**, elige una carpeta existente que sea distinta del destino de Arte digital y que no esté dentro de él ni lo contenga. Cada destino puede cambiarse o volver a vincularse por separado. La migración conserva los originales en sus ubicaciones actuales y mantiene las rutas históricas pendientes de confirmar.

Biblioteca y Organizar muestran las imágenes de sus ubicaciones configuradas y disponibles. Una desconexión oculta sus imágenes y conserva sus registros y miniaturas. **Ubicaciones** muestra el estado, la última ruta y el recuento de imágenes ocultas. **Comprobar conexiones** actualiza los estados en segundo plano. Si cambia la ruta, **Volver a vincular…** comprueba la identidad de la carpeta o los SHA-256 antes de reasociar los registros.

Selecciona orígenes con **Ctrl** o **Mayús** y usa **Quitar seleccionadas** para retirarlos juntos. Sus imágenes salen de las vistas activas y sus archivos se conservan. **Ubicaciones retiradas…** permite recuperar una carpeta como origen o destino, o desvincular sus registros conservando los archivos, las etiquetas y los hashes. Ambas acciones requieren confirmación. Si cambia una ruta, vuelve a revisar los movimientos pendientes que dependían de ella.

## Biblioteca y etiquetas

En Biblioteca y Organizar, la primera etiqueta de la barra inferior muestra el tipo visual en amarillo suave. Haz clic derecho para abrir **Cambiar tipo de imagen** y elegir **Arte digital**, **Vida real** o **Sin clasificar**. Si la imagen de la barra pertenece a una selección múltiple, el menú ofrece cambiar solo esa imagen o cambiar la selección completa previa confirmación del total. El menú contextual de la cuadrícula también ofrece **Tipo de N imágenes**. Myboru conserva la corrección manual durante el reanálisis. **Deshacer último cambio de tipo…** revierte el último cambio individual o el lote completo. Organizar también ofrece la opción en **Deshacer**. Las fotos conservan su ubicación, etiquetas y asociaciones faciales.

En **Organizar**, la flecha junto a **Grupos faciales** muestra u oculta los retratos en Vida real y Ambos. Apunta hacia abajo al expandir y hacia la derecha al colapsar. Myboru conserva el selector, los filtros y el estado durante la sesión.

- Selecciona una miniatura para ver su barra de etiquetas debajo de la cuadrícula. El visor tiene la misma barra debajo de la imagen. Desplázate horizontalmente si hay muchas etiquetas. En Biblioteca, pulsa una etiqueta individual para añadirla a la búsqueda. El tipo funciona como indicador. Puedes escribir términos como `1girl blue_eyes` o `naruto -sakura_haruno`. Se admiten hasta diez términos distintos, incluidas las exclusiones. Pulsa la × de un término para quitarlo y usa las flechas junto a la barra para recorrer el historial de búsqueda. Los prefijos `anime:`, `personaje:` y `general:` limitan la categoría.
- Usa los filtros y el orden de la izquierda. Una búsqueda vacía permite recorrer las imágenes disponibles del destino. En el visor, usa las flechas para avanzar por los resultados filtrados, la rueda del ratón para ampliar, arrastra para desplazarte y pulsa **Escape** para volver a tu página.
- Abre el menú **⋯** junto a una etiqueta del visor para editarla, quitarla o confirmarla. La procedencia puede consultarse al pasar el puntero. En **Configuración → Datos de la biblioteca → Administrar nombres y alias…** puedes añadir términos alternativos para animes y personajes. WD sugiere etiquetas generales y personajes. PixAI añade predicciones de anime o franquicia, estilo, metadatos y clasificación. Las franquicias salen de su categoría de origen y se guardan como sugerencias revisables.
- El control **Miniatura** de Biblioteca y Organizar muestra el nivel actual de los seis tamaños disponibles. Usa **−** o **+** para cambiar de nivel. El paginador comparte una barra compacta con el tamaño de miniaturas y, en Organizar, con **Todo el filtro**. Los controles se reacomodan cuando falta ancho y el número de imágenes por página se ajusta al espacio visible. El progreso y los avisos aparecen durante las operaciones y sus detalles siguen en **Avisos…**. La búsqueda, los filtros y la selección se conservan y el tamaño queda guardado en `data/vista.json`.
- El escaneo detecta archivos desaparecidos. Las cuadrículas también comprueban en segundo plano los archivos de la página visible antes de mostrar sus miniaturas.
- Las miniaturas se generan en segundo plano y se reutilizan en todos los tamaños desde `data/thumbnails`. La caché ocupa hasta 256 MiB y vuelve a generar archivos faltantes o dañados.
- El visor ajusta la imagen a un máximo de 1920 × 1080, conservando la proporción. Reproduce GIF y WebP animados cuando Qt admite el códec y la imagen queda dentro del presupuesto de animación. Si no puede reproducirla, intenta mostrar el primer fotograma.
- La decodificación reducida de libvips admite hasta 150 MP y archivos de hasta 256 MiB, con límites adicionales según el formato y la memoria estimada. Los formatos que requieren decodificación completa tienen un presupuesto menor.

### Filtro de contenido

En **Biblioteca**, usa **Contenido** para elegir **Todas**, **SFW**, **NSFW** o **Sin clasificar**. El filtro se combina con la búsqueda por etiquetas y también limita el recorrido del visor. **Escape** vuelve a la cuadrícula con el filtro activo. La elección dura durante la sesión.

**SFW** reúne General y Sensitive, y **NSFW** reúne Questionable y Explicit. Las predicciones `rating:*` de PixAI se conservan como metadatos. Las barras inferiores y las etiquetas descriptivas del visor muestran el tipo visual, los nombres confirmados y las etiquetas de contenido visual. Para arte se conserva el criterio de PixAI con mayor confianza y, en caso de empate, la clasificación más restrictiva. En Vida real se aplica la clasificación de contenido confirmada manualmente, si existe.

En el visor, **Cambiar clasificación…** permite elegir uno de los cuatro niveles. La corrección manual tiene prioridad sobre PixAI. **Restablecer automática** recupera la predicción guardada. Puedes seguir revisando la imagen abierta y luego continuar con las flechas o volver a la cuadrícula.

Para completar las clasificaciones faltantes, usa **Análisis → Herramientas de etiquetado → Completar clasificación de Biblioteca**. Esta acción ejecuta PixAI localmente solo sobre las imágenes ordenadas disponibles sin clasificación. Conserva las correcciones manuales, la confianza y la procedencia de las predicciones, y guarda únicamente los resultados de clasificación.

## Seleccionar y administrar archivos

- Un clic selecciona solo esa imagen y un doble clic abre el visor. **Ctrl + clic** añade o quita imágenes. **Mayús + clic** selecciona un rango dentro de la página visible. Cambiar de página conserva la selección. Haz clic en un espacio vacío para vaciarla. Biblioteca también ofrece **Limpiar** y **Toda la página**. Si una imagen deja de estar disponible, sale de la selección.
- Haz clic derecho sobre una miniatura o sobre la imagen abierta para abrirla, ubicarla en el Explorador, copiar su ruta, moverla o enviarla a la Papelera. Sobre una miniatura seleccionada, **Mover** y **Eliminar** trabajan con el conjunto seleccionado.
- En **Mover a carpeta…**, pega la ruta o usa **Examinar…**. La confirmación reúne el total, la ruta de destino y los avisos sobre conflictos o carpetas fuera de las raíces de origen. Los nombres ocupados reciben un sufijo y el informe muestra el resultado por archivo. El desplegable conserva hasta cinco destinos de movimientos completados, del más reciente al más antiguo. Si un destino está desconectado o no es accesible, elige otro en el desplegable o con **Examinar…**.
- **Deshacer** en Biblioteca revierte directamente la última operación pendiente. Para restaurar desde la Papelera, comprueba la referencia que devolvió Windows, la identidad del archivo, la huella SHA-256 y que la ruta original esté libre. Los envíos anteriores a esta versión que carecen de referencia necesitan recuperación desde la Papelera de Windows. **Herramientas → Historial de movimientos…** conserva el registro completo.
- Entre unidades, la aplicación copia a un temporal del destino, verifica tamaño y SHA-256, publica el archivo sin sobrescritura y registra la copia antes de retirar el origen. Si el retiro falla, conserva ambos archivos. La acción **Eliminar** pide una sola confirmación con el número de imágenes. Usa la Papelera de Windows mediante Qt 6.12.0 y se cancela si el sistema propone una eliminación permanente. El resultado aparece en la barra de estado y cada envío queda registrado en Historial. [Implementación de Qt para Windows](https://github.com/qt/qtbase/blob/v6.12.0/src/corelib/io/qfilesystemengine_win.cpp).
- Pulsa **Supr** en la cuadrícula para enviar la selección a la Papelera de Windows, o en el visor para enviar la imagen abierta. Este atajo ejecuta el envío directamente. El menú contextual pide confirmación. La barra de estado muestra el resultado y ofrece **Archivos sin enviar…** si hay fallos.
- Si envías la imagen abierta a la Papelera, el visor continúa con la siguiente imagen disponible de la búsqueda actual, o con la anterior si llegaste al final. Si se agotan los resultados, vuelve a la cuadrícula. Una cancelación o un error conserva la imagen abierta.

## PixAI local

PixAI v1.0 es el modelo inicial. El modelo principal se cambia en **Configuración → Modelos de IA**, sección **Arte digital**. Allí puedes ajustar el dispositivo y los umbrales, guardar los ajustes o usar **Probar una imagen…**. La acción principal **Analizar rutas de origen** guarda las etiquetas de las imágenes pendientes. Las sesiones anteriores de etiquetado se reanudan desde **Análisis → Herramientas de etiquetado**.

Para instalar PixAI, descarga manualmente el archivo oficial `model.safetensors` de 1,95 GB. En **Configuración → Modelos de IA → Importar modelo local…**, elige **PixAI v1.0**. Myboru comprueba el SHA-256 oficial y usa los archivos de configuración y el preprocesado de la revisión incluida. [Revisión oficial de PixAI](https://huggingface.co/pixai-labs/pixai-tagger-v1.0/tree/9fe10addf9326e292da8a85a98ea74cd91b41771).

Si hace falta preparar el entorno de PixAI para Windows, instala primero PyTorch desde su índice CUDA. [Paquetes oficiales de PyTorch](https://pytorch.org/get-started/previous-versions/).

~~~powershell
& .\.venv\Scripts\python.exe -m pip install --no-cache-dir torch==2.10.0 torchvision==0.25.0 --index-url https://download.pytorch.org/whl/cu128
& .\.venv\Scripts\python.exe -m pip install --no-cache-dir -e ".[pixai]"
~~~

PixAI carga el modelo una vez por lote y procesa una imagen a la vez en un proceso local independiente. Usa FP32 por defecto. En Configuración puedes elegir **FP16 mixto — Rápido (experimental)** para CUDA compatible y con margen de VRAM. Puede variar puntuaciones, orden y decisiones. Si falla FP16, PixAI reintenta una vez en FP32 y lo conserva hasta terminar esa sesión. El selector guarda la precisión al cambiarla y el próximo análisis la recoge en la misma sesión. Los resultados vigentes se mantienen. Se conservan el preprocesador oficial y el presupuesto de VRAM. Para imágenes de más de 32 MP, genera en memoria una versión reducida que mantiene la proporción. El catálogo asocia las etiquetas al original. Puedes pausar, cancelar y reanudar, y se reutilizan resultados cuando coinciden el archivo, el modelo y los ajustes de inferencia.

Si aparece un error de CUDA o de memoria, elige **Solo CPU** y ejecuta **Probar una imagen…**.

La barra de **Etiquetas** muestra el total procesado y el tiempo activo en formato HH:MM:SS para PixAI, WD SwinV2 y **Completar clasificación de Biblioteca**. El tiempo se detiene al pausar y continúa al reanudar. Al terminar o cancelar, el tiempo final permanece junto al resultado.

El etiquetado y el escaneo iniciado en **Ubicaciones** reproducen una notificación de Windows al terminar correctamente, incluso si el informe incluye errores de archivos individuales. Las pausas, cancelaciones, interrupciones y los intentos sin imágenes elegibles permanecen en silencio. En **Configuración → Perfil**, la opción **Reproducir sonido al finalizar procesos** cambia el ajuste compartido, que se guarda al cambiarlo y respeta el volumen de Windows.

## WD SwinV2 v3 como alternativa

1. Descarga manualmente `model.onnx` (467 MB) y `selected_tags.csv` y guárdalos juntos. [Archivos oficiales de WD SwinV2 Tagger v3](https://huggingface.co/SmilingWolf/wd-swinv2-tagger-v3/tree/main).
2. En **Configuración → Modelos de IA → Importar modelo local…**, elige **WD SwinV2 v3** y selecciona esa carpeta. La aplicación copia los dos archivos en `data/models`. Para usar WD en futuros etiquetados, elígelo como principal en **Configuración → Modelos de IA**.
3. En **Etiquetas**, pulsa **Analizar imágenes**. El progreso muestra el dispositivo utilizado. **Automático** usa CUDA cuando se inicializa correctamente y continúa en CPU cuando es necesario. **Solo CPU** permite forzar esa opción.
4. Usa **Pausar**, **Cancelar** o **Reanudar**. Con el mismo modelo y umbrales se reutiliza el etiquetado de archivos sin cambios. Puedes revisar las predicciones inciertas con **Pendientes de revisión** en Biblioteca.

Para instalar las dependencias de WD, elige una de las dos variantes.

~~~powershell
& .\.venv\Scripts\python.exe -m pip install --no-cache-dir -e ".[ia]"
# Alternativa con ONNX Runtime solo para CPU
& .\.venv\Scripts\python.exe -m pip install --no-cache-dir -e ".[ia-cpu]"
~~~

La instalación de dependencias y la descarga manual del modelo pueden requerir conexión. La aplicación analiza localmente y vuelve a usar los archivos importados. [Proveedor CUDA de ONNX Runtime](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html).

## Indexación en Ubicaciones y Estadísticas

- **Pausar** detiene el trabajo en el siguiente punto de control. **Cancelar** guarda el avance. Usa **Reanudar** después de cancelar, cerrar la aplicación o reiniciar Windows. Se retoman las carpetas pendientes y se revisa desde el principio la carpeta que quedó a medias.
- Un escaneo nuevo detecta altas, modificaciones y desapariciones dentro de las carpetas seleccionadas. Las carpetas solapadas se recorren una vez. Las carpetas inaccesibles se pueden reintentar. La conciliación de desapariciones solo se ejecuta cuando todas las carpetas se han recorrido correctamente.
- La barra mide las carpetas visitadas entre las descubiertas. El total aumenta a medida que aparecen subcarpetas. Las copias duplicadas son los archivos adicionales que comparten un SHA-256.
- Se catalogan JPG/JPEG, PNG/APNG, WebP, GIF, BMP, TIFF, ICO y AVIF. Un archivo legible con cabecera no reconocida o que excede el presupuesto de lectura puede conservar su SHA-256 y aparecer con dimensiones vacías y un aviso en el registro.
- El catálogo, la selección y el registro persistente de errores están en **data**. **Estadísticas** muestra formatos, tamaño, duplicados y archivos desaparecidos. El recorrido se limita a directorios locales regulares. Excluye enlaces, uniones de directorio y la carpeta de datos.
- El escaneo y la IA abren los originales en modo lectura. Windows gestiona la fecha de último acceso según la configuración del sistema de archivos. [Comportamiento de NTFS](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/fsutil-behavior).
- El indexador reutiliza la huella cuando coinciden tamaño, fechas e identidad del archivo. Lee hasta cuatro archivos nuevos o modificados en paralelo y guarda los lotes confirmados en SQLite. Los cambios en una carpeta ya visitada durante una sesión se detectan en un escaneo nuevo.
- **Registro del escaneo** se abre bajo demanda y sigue recibiendo eventos cuando está cerrado. **Resumen técnico…** reúne recuentos y tiempos sin nombres ni rutas. El banner global muestra el trabajo en curso y los avisos, que también se pueden volver a abrir desde **Avisos…**. [Diagnóstico y benchmark](docs/rendimiento-3.4.6.md).
- Organizar reúne etiquetas y propuestas en una fila desplazable. Biblioteca y Organizar comparten la navegación por números de página. [Rendimiento y controles de Myboru 3.4.6.1](docs/rendimiento-3.4.6.1.md).
- El análisis reutiliza inferencias de copias exactas verificadas y reduce el coste de cargar SigLIP 2. [Mediciones offline de Myboru 3.4.7](docs/rendimiento-3.4.7.md).
- **Resumen técnico…** en Análisis desglosa el tiempo completo, incluso al cancelar. **Guardar informe…** exporta métricas agregadas. El diagnóstico de PixAI incluye percentiles, variación por tramo, formatos, tamaño de origen, resolución de entrada, huella de configuración, categorías de errores y telemetría NVIDIA cuando está disponible. El informe omite archivos, rutas y datos personales. [Diagnóstico de Análisis 3.4.7.1](docs/diagnostico-analisis-3.4.7.1.md).
- La reconstrucción acotada de propuestas consulta las imágenes afectadas y escribe solo los cambios. [Mediciones SQLite de Myboru 3.4.7.2](docs/propuestas-sqlite-3.4.7.2.md).
- La evaluación de lotes FP32 compara rendimiento, memoria y etiquetas de PixAI en CUDA. [Benchmark de PixAI 3.4.8](docs/lotes-pixai-3.4.8.md).
- [Diagnóstico y benchmark de PixAI 3.4.9](docs/diagnostico-pixai-3.4.9.md).
- [PixAI en RTX 2060, limitación de potencia y alternativas FP32/FP16](docs/diagnostico-pixai-3.4.10.md).
- [Comparar FP32, FP16 e híbrido de PixAI con una carpeta de solo lectura](docs/comparar-precision-pixai-3.4.11.md).

La lectura de dimensiones WebP se basa en la [especificación del contenedor](https://developers.google.com/speed/webp/docs/riff_container), la [especificación WebP sin pérdida](https://developers.google.com/speed/webp/docs/webp_lossless_bitstream_specification) y el [formato VP8](https://datatracker.ietf.org/doc/html/rfc6386).

## Icono de Windows

El recurso `animelibrary/assets/AnimeLibrary.ico` contiene tamaños de 16 a 256 píxeles y se incluye con el paquete. El futuro ejecutable de Windows debe usar este mismo archivo como icono del ejecutable e incluirlo también como recurso de la aplicación.

En **Configuración → Modelos de IA**, **Verificar instalación** comprueba los archivos locales y las dependencias. WD puede consultar la revisión oficial fijada, instalarla previa confirmación y restaurar una instalación anterior verificada. Para PixAI, SigLIP 2, YuNet y SFace se muestran la procedencia y el estado local. Sus adaptadores siguen vinculados a las versiones integradas.

## Organizar por anime

El desplegable **Perfil** de Organizar comparte la preferencia y el tema con Biblioteca y Configuración. En Ambos, el selector de vista de Organizar permite acotar a Arte digital o Vida real. Las acciones se agrupan bajo el resumen de la cuadrícula. Incluyen **Detalles**, **Asignar anime…**, **Mover** y **Aprobar propuestas**. Vida real conserva las herramientas generales de consulta y movimiento. El paginador permite ir a la primera o última página junto al selector de tamaño. **Ver imágenes sin clasificar** selecciona **Todos los estados** y conserva los demás filtros compatibles.

1. Configura la carpeta raíz en **Ubicaciones**. En **Organizar** aparece el destino guardado. Si elegiste una carpeta nueva por ruta, se crea al aplicar el primer movimiento autorizado.
2. En la vista de Arte digital, pulsa **Analizar etiquetas** para recalcular las propuestas a partir de las etiquetas guardadas. Se priorizan las confirmaciones manuales y después las predicciones válidas de PixAI. Una etiqueta explícita de anime de WD puede aportar un candidato cuando falta evidencia de PixAI. Para cambiar los criterios de confianza, abre **Herramientas → Umbrales de identificación…**. Una predicción suficientemente fuerte y sin ambigüedad queda identificada. Una etiqueta exacta de franquicia principal cuenta para esa franquicia aunque exista un alias histórico. Sus obras relacionadas aportan al mismo candidato y conservan sus etiquetas originales. Una etiqueta de personaje por sí sola deja la propuesta en revisión.
3. Revisa las miniaturas y abre **Detalles** para ver el archivo, su estado y las advertencias. Pulsa un botón de candidato para confirmar el anime. Los porcentajes se ordenan de mayor a menor confianza. Usa Ctrl o Mayús para seleccionar varias imágenes y confirma el número de afectadas. Las asignaciones de anime quedan disponibles para su aprobación o movimiento según el flujo usado. El menú **Deshacer…** permite revertir la última clasificación o abrir el deshacer de movimientos.
4. Para preparar las identificadas del filtro, usa **Herramientas → Aprobar identificadas del filtro…**. Pulsa **Aprobar propuestas** para abrir la vista previa del lote aprobado. Revisa las imágenes y los nombres finales antes de confirmar. Para mover manualmente la selección a otra carpeta, usa **Mover**. **Seleccionar todos los resultados del filtro** incluye todas sus páginas. La casilla queda parcial al quitar elementos con Ctrl y se puede desmarcar para limpiar la selección. Cambiar de filtro o perfil limpia la selección masiva, y cambiar de página la conserva. Para rutas fuera de las raíces escaneadas se pide autorización adicional. Puedes mover todos los resultados seleccionados. Myboru registra la operación en bloques internos y conserva la confirmación, el avance y Deshacer. Los nombres ocupados reciben un sufijo y las carpetas de origen se conservan. La barra de movimiento se llena con los archivos completados y muestra el total, los errores y los omitidos. Durante la preparación muestra un indicador indeterminado. Al finalizar, el resultado aparece en la barra de estado o en el aviso inferior si hay incidencias. El informe por archivo se puede abrir desde el aviso o el historial.
5. En **Herramientas → Historial de movimientos…**, consulta el resultado por archivo o reanuda un lote cancelado o interrumpido. La recuperación verifica y registra el estado sin retirar archivos. **Deshacer…** ofrece revertir el último movimiento compatible.

En **Herramientas → Relaciones de franquicias…**, registra una obra o un personaje bajo su franquicia principal. Las relaciones aparecen agrupadas por franquicia. Puedes desplegar varios grupos y buscar por franquicia, obra, personaje, identificador o alias. Durante la búsqueda se despliegan las coincidencias. Al limpiar el campo, se restaura la expansión anterior. Abre **+ Nueva relación** o usa **+ Añadir relación** dentro de una franquicia. Ambos campos del formulario sugieren nombres del vocabulario local de PixAI, del catálogo de etiquetas y de sus alias. Selecciona el resultado por teclado o ratón, o escribe un nombre nuevo. La búsqueda admite variantes de escritura y la confirmación muestra los identificadores internos cuando difieren del texto escrito. Naruto Shippuden y Boruto están vinculados a Naruto. Dragon Ball Z y Super están vinculados a Dragon Ball. Las relaciones se guardan para todo el catálogo. En el formulario, selecciona varias sugerencias con Ctrl o Mayús y pulsa **Añadir a la selección**. Puedes retirar etiquetas de la lista antes de guardar el lote. En el árbol, usa Ctrl o Mayús y el menú contextual para cambiar la franquicia o quitar las relaciones visibles seleccionadas. **Deshacer relación** revierte todo el último lote. La columna **Procedencia** indica el origen cuando está respaldado por los datos originales o el historial de confirmaciones. Usa **Herramientas → Reanalizar selección o resultados del filtro…** para reevaluar el arte pendiente con sus etiquetas guardadas. La vista previa indica el alcance por estado. Puedes cancelar entre bloques y continuar en **Herramientas → Reanudar reevaluación…**. **Deshacer → Último reanálisis…** recupera las propuestas previas disponibles. **Detalles** muestra la obra cuando una etiqueta de PixAI la identifica de forma inequívoca dentro de su franquicia. Al terminar, puedes confirmar PixAI para los casos sin información suficiente y elegir por separado si quieres incluir los que aún requieren revisión. En **Análisis**, el registro muestra la precisión solicitada, los resultados guardados por precisión y las recuperaciones. Si cancelas, usa **Herramientas → Reanudar PixAI de Organizar…** para continuar el mismo alcance. Las correcciones manuales tienen prioridad y las aprobaciones vigentes conservan su destino.

En **Configuración → Umbrales**, elige **Predeterminado** o guarda un perfil propio para PixAI, WD y Organizar. Myboru conserva los valores previos como **Configuración anterior** si difieren del predeterminado. La selección se aplica al próximo análisis y el perfil activo aparece en **Análisis**.

En un cruce, una franquicia queda identificada si tiene una etiqueta de obra que alcanza el umbral de identificación y más personajes exclusivos por encima de ese umbral que cada rival. Si otra franquicia también tiene una obra candidata, si hay empate, si la predicción es incierta o si faltan evidencias, la propuesta pasa a revisión. Los umbrales de Organizar se aplican a puntuaciones del modelo.

Organizar sigue utilizando los destinos y alias que ya figuran en el catálogo. **Relaciones de franquicias…** administra las relaciones entre etiquetas.

En **Organizar**, el filtro **Sin identificar** muestra las imágenes de origen que aún carecen de una identificación. Abre una miniatura y usa las flechas para recorrer ese filtro. Selecciona una o varias imágenes y pulsa **Asignar anime…** para buscar o crear un anime. También puedes abrir **Clasificar por arrastre** y arrastrar la selección sobre un anime de la lista. La asignación confirmada queda guardada como etiqueta manual y prepara esas imágenes para la vista previa de Organizar.

**Etiqueta activa** conserva la búsqueda de anime y sus alias en la vista de arte. En Vida real abre las etiquetas descriptivas. **Ver todas las etiquetas…** permite consultar y buscar etiquetas del tipo visible en cualquier perfil. Puedes combinar un término con el filtro de estado. **Limpiar filtros** quita los filtros de etiquetas y conserva el estado de identificación. Consultar y limpiar filtros no altera las etiquetas guardadas.

En Vida real y en la vista combinada de Ambos, **Analizar etiquetas** pide confirmar la selección o las imágenes del filtro de Organizar. SigLIP 2 genera etiquetas generales para Vida real. El análisis de Arte digital usa PixAI o WD, según el modelo configurado. Al terminar, los filtros se conservan y las dos galerías se actualizan.

El clic izquierdo en un candidato clasifica. El clic derecho activa su filtro directamente. Repite el clic derecho sobre el mismo candidato para quitarlo. En la barra inferior, el clic izquierdo aplica un filtro de contenido combinable con **Etiqueta activa**. El clic derecho sobre una etiqueta del catálogo de anime abre **Aprobar propuestas** para toda la selección compatible y muestra los destinos, incluidas las agrupaciones de series. Las fotos de Vida real se excluyen y se informa el recuento. Las confirmaciones de otro anime requieren autorización. Al cancelar se conserva la selección y al aprobar se guarda la asignación completa en el historial. El traslado usa su propia vista previa y confirmación. Pulsa la × del filtro de contenido para retirarlo. El visor recorre los mismos resultados y **Escape** vuelve a la página filtrada. Organizar muestra puntos animados mientras consulta o analiza las etiquetas guardadas.

En Organizar, **Arte digital** y **Vida real** muestran su tipo clasificado. **Ambos** combina los dos y permite acotar a uno. **Ver imágenes sin clasificar** abre temporalmente los pendientes y mantiene el perfil y su tema. Los filtros conservan las selecciones que siguen coincidiendo, incluso en otras páginas.

En Vida real, **Identificadas** reúne las imágenes con tipo respaldado por SigLIP 2 o confirmado manualmente y con análisis general completado. El análisis puede terminar con cero etiquetas descriptivas aceptadas. **Requiere confirmación** reúne los resultados ambiguos y las revisiones explícitas pendientes. **Sin identificar** muestra las imágenes sin evidencia suficiente del tipo o sin análisis general válido. El tipo visual y SFW/NSFW se consultan por separado.

### Procedencia y prioridad de los modelos

PixAI y WD guardan etiquetas por imagen, etiqueta y fuente, con la confianza y la procedencia de cada modelo. El buscador puede mostrar un término compartido una vez aunque existan dos fuentes. Para proponer un anime, Organizar exige una inferencia válida para la huella actual y reúne los alias y las obras vinculadas a su franquicia. Usa una sola fuente automática por imagen y da prioridad a las confirmaciones manuales.

Antes, una etiqueta visual `crossover` de WD podía enviar a revisión una propuesta inequívoca de PixAI. La advertencia ahora se toma del mismo modelo que aporta los candidatos, junto con las marcas manuales. La prueba con un catálogo temporal reproduce el cruce de fuentes. Las imágenes que solo tienen etiquetas generales de WD, como `people`, quedan **Sin identificar**. Los modelos de arte pueden equivocarse con fotografías. Usa el perfil Vida real para impedir que se ejecuten sobre esa colección.

## Datos de la biblioteca

Abre **Configuración → Datos de la biblioteca**. Las acciones de limpieza muestran los recuentos antes de confirmar y permiten crear un respaldo. Conservan archivos originales, rutas, huellas e historial de movimientos.

- **Reanalizar con PixAI** usa la selección de Biblioteca u Organizar que indiques. Sustituye las predicciones PixAI de las imágenes procesadas correctamente y conserva las confirmaciones manuales y las predicciones de WD. Si falla una imagen, su resultado anterior se conserva y el error aparece en **Análisis**.
- **Limpiar etiquetas WD SwinV2** retira sus predicciones y el progreso de sus sesiones. **Reiniciar etiquetas automáticas** hace lo mismo con ambos modelos y conserva las decisiones manuales.
- **Reiniciar todas las etiquetas** también retira las etiquetas, clasificaciones, revisiones y ocultaciones manuales de las imágenes. Mantiene el vocabulario de nombres y alias, la configuración de series y el historial de comparaciones.
- **Crear respaldo SQLite** guarda una copia verificada en `data/backups`. **Reiniciar catálogo completo** comprueba las operaciones pendientes, exige escribir `REINICIAR`, crea un respaldo y prepara un catálogo vacío. Vuelve a abrir Myboru y configura las ubicaciones que quieras indexar.

Para restaurar, cierra Myboru y ejecuta el siguiente comando desde la carpeta del proyecto, usando el nombre real del respaldo. Myboru verifica la copia y guarda también el catálogo que reemplaza.

~~~powershell
& .\.venv\Scripts\python.exe -B -m animelibrary --restore-catalog ".\data\backups\catalogo-FECHA.sqlite3"
~~~

## Ejecutar las pruebas

~~~powershell
& .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
~~~

Las pruebas usan catálogos pequeños, imágenes sintéticas y un modelo ONNX diminuto, con archivos temporales dentro de **data**.
