# Windows x64 CPU onedir prototype. Arguments follow the spec path after --.
import argparse
import json
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import sys
import sysconfig

from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(SPECPATH).resolve()
sys.path.insert(0, str(root))
from animelibrary.distribution import MANIFEST, dependency_inventory, verify_payload

parser = argparse.ArgumentParser()
parser.add_argument("--models", type=Path, required=True, help="Explicit local directory of permitted models")
parser.add_argument("--notices", type=Path, required=True)
args = parser.parse_args()
if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64" or sysconfig.get_config_var("Py_GIL_DISABLED"):
    raise SystemExit("El prototipo requiere CPython estándar de Windows x64.")
for distribution in ("onnxruntime", "opencv-python-headless", "PySide6-Essentials", "pyvips-binary",
                     "torch", "torchvision", "transformers", "timm", "safetensors", "tokenizers"):
    version(distribution)
try:
    version("onnxruntime-gpu")
except PackageNotFoundError:
    pass
else:
    raise SystemExit("Usa un entorno CPU aislado y sin onnxruntime-gpu para la distribución.")
import torch
import cv2
import numpy as np
if cv2.__version__ != "4.14.0" or np.lib.NumpyVersion(np.__version__) < "2.4.0":
    raise SystemExit("Verifica OpenCV 4.14 y NumPy 2.4 o posterior en el entorno de compilación.")
if torch.version.cuda is not None:
    raise SystemExit("Usa la compilación CPU de PyTorch para el instalador.")
if not (args.notices / "THIRD_PARTY_NOTICES.txt").is_file():
    raise SystemExit("Falta el inventario de licencias revisado para los paquetes y los modelos.")

files = verify_payload(args.models.resolve())
metadata_dir = Path(workpath) / "myboru-metadata"
metadata_dir.mkdir(parents=True, exist_ok=True)
manifest = metadata_dir / MANIFEST
manifest.write_text(json.dumps({"version": 1}), encoding="utf-8")
inventory = metadata_dir / "inventario-dependencias.json"
inventory.write_text(json.dumps(dependency_inventory(), indent=2, ensure_ascii=False), encoding="utf-8")
print("Tamaño de los modelos verificados en bytes", sum(size for _, _, size in files))

module = root / "animelibrary"
datas = [(str(path), "animelibrary") for path in module.glob("schema*.sql")]
datas += [(str(module / "assets" / "AnimeLibrary.ico"), "animelibrary/assets"),
          (str(manifest), "model-payload"), (str(inventory), "licenses"),
          (str(args.notices.resolve()), "licenses")]
datas += [(str(module / "pixai_official" / name), "animelibrary/pixai_official")
          for name in ("config.json", "preprocessor_config.json", "tagger_pipeline.py", "LICENSE.txt", "NOTICE.txt")]
datas += [(str(path), f"model-payload/{group}") for path, group, _ in files]
binaries = []
hidden = ["animelibrary.pixai_worker", "transformers.models.siglip2.modeling_siglip2", "sentencepiece"]
for package in ("pyvips", "pyvips_binary", "cv2", "timm"):
    info, native, imports = collect_all(package)
    datas += info
    binaries += native
    hidden += imports
datas += copy_metadata("transformers", recursive=True)
a = Analysis(
    [str(module / "frozen_entry.py")], pathex=[str(root)], binaries=binaries, datas=datas,
    hiddenimports=hidden, excludes=["PyQt5", "PyQt6", "PySide2"], noarchive=False,
)
pyz = PYZ(a.pure)
# Console bootloader keeps the redirected PixAI worker pipes available.
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Myboru", console=True, upx=False,
          icon=str(module / "assets" / "AnimeLibrary.ico"))
bundle = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="Myboru")
