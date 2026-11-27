# Alcance inicial del reconocimiento facial

La rama `feature/facial-recognition` parte de Myboru 3.3.1.10. En este hito se prepara el alcance. La detección, los modelos y la interfaz de reconocimiento facial quedan para el desarrollo de esa rama.

## Funciones previstas

- Detectar rostros localmente en fotografías de Vida real y en imágenes Sin clasificar, dentro del alcance que el usuario elija.
- Agrupar rostros que podrían pertenecer a una misma persona y ofrecer una revisión que permita confirmar o corregir los grupos.
- Asignar nombres manualmente y buscar por nombres confirmados desde Biblioteca y Organización.
- Conservar el vínculo entre cada resultado y la versión del archivo que se procesó.

## Límite con SigLIP 2

El reconocimiento facial será un módulo independiente de SigLIP 2. SigLIP 2 seguirá decidiendo el tipo visual y generando etiquetas fotográficas generales. Detectar un rostro o asignar un nombre no establecerá por sí solo el tipo visual de una imagen. Los cambios de tipo y los análisis de etiquetas deberán conservar los nombres confirmados.

## Protección del catálogo

El análisis se iniciará de forma explícita y se ejecutará localmente. Los nombres procederán de la intervención del usuario. Las imágenes originales se abrirán en modo de lectura. La persistencia de resultados, revisiones y nombres deberá integrarse con las transacciones y los respaldos de SQLite. Las pruebas de desarrollo usarán catálogos temporales e imágenes autorizadas.
