"""Windows onedir entry point kept outside the package's relative-import launcher."""
from pathlib import Path
import sys
from multiprocessing import freeze_support


def main():
    freeze_support()
    if sys.argv[1:2] == ["--pixai-worker"]:
        from animelibrary.pixai_worker import main as worker
        return worker()
    if sys.argv[1:2] == ["--install-bundled-models"]:
        if not getattr(sys, "frozen", False):
            print("El aprovisionamiento requiere el ejecutable empaquetado de Myboru.", file=sys.stderr)
            return 2
        from PySide6.QtCore import QLockFile
        from animelibrary.config import AppPaths
        from animelibrary.distribution import install_payload

        try:
            paths = AppPaths()
            paths.prepare()
            lock = QLockFile(str(paths.lock))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise OSError("Cierra Myboru antes de instalar sus modelos.")
            try:
                install_payload(paths, Path(sys._MEIPASS) / "model-payload")
            finally:
                lock.unlock()
        except (AttributeError, OSError, ValueError, RuntimeError) as error:
            print(f"No se pudieron instalar los modelos locales. {error}", file=sys.stderr)
            return 1
        return 0

    from animelibrary.__main__ import main as run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
