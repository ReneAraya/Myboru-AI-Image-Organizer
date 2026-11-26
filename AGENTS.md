# AnimeLibrary

Reglas del proyecto

- Mantener el código, documentación, dependencias, pruebas y datos de la aplicación dentro de esta carpeta.
- Mantener los originales en solo lectura durante el escaneo, el visor y la IA. El movimiento manual requiere confirmación y la organización por anime conserva la vista previa. Supr envía la selección a la Papelera de Windows directamente y el menú contextual pide confirmación. Conservar el contenido y las etiquetas. Mantener el nombre salvo conflictos al organizar por anime. Usar la Papelera para eliminar y verificar y registrar las copias antes de retirar el origen de un movimiento entre unidades.
- Validar únicamente con imágenes y carpetas temporales creadas para las pruebas, dentro del proyecto.
- Mantener la interfaz PySide6 y separar indexación, archivos, persistencia, configuración y servicios de etiquetas.
- Mantener el funcionamiento local y sin red durante el uso. Importar modelos únicamente desde archivos elegidos por el usuario.
- Conservar el catálogo existente mediante migraciones SQLite transaccionales. Guardar etiquetas, modelos y miniaturas únicamente en los datos de AnimeLibrary.
- En las etapas 2 y 2.2, validar con conjuntos sintéticos pequeños y con una muestra mínima para CUDA. Mantener los dos modelos locales independientes y conservar las confirmaciones manuales.
- Verificar el código, la revisión y la integridad de los archivos oficiales antes de cargar PixAI. Ejecutar una sola sesión de inferencia a la vez y conservar las tablas históricas de comparación.
- Registrar por archivo los movimientos, deshacer y Papelera. Evitar sobrescrituras y cambios automáticos. Probar la Papelera solo con una muestra temporal propia.
- Biblioteca muestra ubicaciones de destino disponibles y Organización muestra ubicaciones de origen disponibles. La organización por anime requiere un destino elegido, vista previa y confirmación. Los casos ambiguos se revisan sin convertir predicciones en etiquetas manuales.
- Conservar el catálogo y la afiliación de las carpetas desconectadas, y ocultarlas en las vistas activas. Mantener los históricos de ubicaciones retiradas. Validar identidad o huellas antes de reasociar rutas. Las agrupaciones de series solo afectan al destino físico elegido.
- Ignorar en Git el entorno virtual, los datos de ejecución y los artefactos de las pruebas.
