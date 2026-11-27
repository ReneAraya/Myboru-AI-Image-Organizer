# Preparación del instalador offline de Myboru

## Prototipo Windows x64

`Myboru.spec` prepara un paquete PyInstaller **onedir** de CPU. Empaqueta un ejecutable, la biblioteca Python, complementos Qt, decodificadores, migraciones y un conjunto explícito de archivos de modelos. Los archivos se verifican antes de empaquetar y al aprovisionar. El paquete conserva el canal de comunicación local con el trabajador de PixAI mediante tuberías del proceso. Usa el arrancador con consola para esta primera comprobación. El instalador gráfico posterior podrá usar un lanzador de interfaz y un ejecutable de consola solo para el trabajador. [PyInstaller onedir](https://pyinstaller.org/en/stable/operating-mode.html#bundling-to-one-folder)

## Insumos para quien prepara la edición

- CPython 3.14 x64 estándar de Windows y PyInstaller 6.22.3, con el entorno CPU aislado. Usar PySide6 Essentials y Shiboken 6.12.0, OpenCV headless 4.14.0.94, NumPy 2.4 o posterior dentro de 2.x, y el entorno de IA CPU. Se verificó la coexistencia del runtime de OpenCV con NumPy 2.5.5, Qt 6.12.0, PyTorch 2.10.0 y ONNX Runtime 1.30.0 en el entorno de desarrollo. La compilación requiere las distribuciones CPU de PyTorch y ONNX Runtime. [Soporte Python 3.14](https://pyinstaller.org/en/stable/CHANGES.html) · [Ruedas CPU OpenCV](https://pypi.org/project/opencv-python-headless/4.14.0.94/)
- Versiones de referencia de las demás dependencias probadas en el proyecto. Pillow 13.0.0 (MIT-CMU), pyvips 3.2.0 (MIT), pyvips-binary 8.18.7 (LGPL 3 o posterior), NumPy 2.5.5 (BSD 3 y avisos de sus componentes), ONNX Runtime 1.30.0 (MIT), PyTorch 2.10.0 y torchvision 0.25.0 (BSD), Transformers 4.57.6 y timm 1.0.31 (Apache 2.0), safetensors 0.8.0 y tokenizers 0.22.2 (Apache 2.0). PySide6/Shiboken y Qt se distribuyen con las licencias de sus módulos. PyInstaller tiene una excepción de distribución para el ejecutable empaquetado. El spec captura versión, expresión de licencia y clasificadores de todas las distribuciones presentes en el entorno de compilación. La licencia y avisos de cada biblioteca nativa y dependencia transitiva se revisan sobre los binarios compilados. [Qt for Python](https://doc.qt.io/qtforpython-6/licenses.html) · [Licencia de PyInstaller](https://pyinstaller.org/en/stable/license.html)
- Entregar los avisos y textos de licencias en una carpeta revisada que contenga `THIRD_PARTY_NOTICES.txt`. Incluir los avisos de los modelos y sus atribuciones. Para Qt, libvips y los componentes LGPL de las ruedas, conservar los avisos, las bibliotecas separadas y cumplir las condiciones de redistribución de cada binario. La firma y el inventario de la compilación final quedan pendientes hasta verificar el paquete concreto.
- Proveer una carpeta local con los cuatro conjuntos de modelos de la tabla. El spec incluye solo los archivos verificados indicados en el código de aprovisionamiento. Las configuraciones, catálogos y recibos de otra instalación quedan fuera de ese conjunto. Los hashes de SigLIP 2 incluyen hashes de blobs Git para archivos de texto y SHA-256 para los pesos y tokenizadores binarios.

| Modelo | Revisión de origen | Licencia publicada | Tamaño de los archivos |
| --- | --- | --- | --- |
| YuNet + SFace | [YuNet 2023mar y SFace 2021dec](reconocimiento-facial.md#modelos-y-entorno) | MIT + Apache 2.0 | 39 MB |
| SigLIP 2 Base 224 | [Google, revisión 75de2d5](https://huggingface.co/google/siglip2-base-patch16-224/tree/75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2) | Apache 2.0 | 1,54 GB |
| WD SwinV2 v3 | [SmilingWolf, revisión 627aef9](https://huggingface.co/SmilingWolf/wd-swinv2-tagger-v3/tree/627aef95638667ddcaa3ac8ae625e88ea5b02f51) | Apache 2.0 | 467 MB |
| PixAI v1.0 | [PixAI Labs, revisión 9fe10ad](https://huggingface.co/pixai-labs/pixai-tagger-v1.0/tree/9fe10addf9326e292da8a85a98ea74cd91b41771) | Apache 2.0 | 1,95 GB |

Las versiones fijadas publican licencias permisivas para redistribuir los archivos con sus textos y avisos. La parte de modelos suma unos **4 GB**. Se estima **4,3–5 GB** para el directorio CPU antes de compresión. Reservar alrededor de **9 GB** mientras coexistan el contenido de instalación y las copias de modelos en el perfil de usuario. Confirmar tamaño y licencias sobre el conjunto construido.

Desde un entorno de compilación dedicado, con los paquetes, los modelos permitidos ya presentes y los avisos revisados:

```powershell
python -m PyInstaller --distpath dist --workpath build Myboru.spec -- --models C:\ruta\modelos --notices C:\ruta\licencias
```

## Instalación, datos y mantenimiento

1. El futuro instalador gráfico copiará el programa y sus bibliotecas. Ejecutará **Myboru.exe --install-bundled-models** en el contexto del usuario para verificar y copiar los modelos locales. El catálogo usa **%LOCALAPPDATA%\Myboru**, con modelos en **models** y respaldos en **backups**. El aprovisionamiento conserva las instalaciones ya verificadas y bloquea la carpeta de datos mientras está activo.
2. El usuario abre **Myboru.exe** desde el acceso directo. La edición final incluirá el runtime de Visual C++ que requieran los binarios. La edición CPU funcionará sin Python, pip, Git, variables manuales ni CUDA Toolkit. Una edición GPU se verificará aparte con controladores, bibliotecas CUDA redistribuibles y una alternativa CPU.
3. Las actualizaciones usarán un instalador firmado que reemplaza archivos de programa. Se comprobará la versión de SQLite y se conservará un respaldo antes de migrar. Las bibliotecas de imágenes se mantienen en sus ubicaciones. La desinstalación retirará el programa y dejará el catálogo local, configuraciones, respaldos y originales. La eliminación de datos personales se hará mediante una acción separada.

La verificación de esta etapa cubre la lista de archivos permitidos, el rechazo de archivos alterados y la instalación local de un paquete de prueba. Queda por construir el directorio completo con los pesos oficiales, cerrar el inventario de licencias, medir el tamaño real y verificar arranque, inferencia CPU, respaldo y restauración, actualización y desinstalación en instalaciones limpias de Windows 10 y 11.
