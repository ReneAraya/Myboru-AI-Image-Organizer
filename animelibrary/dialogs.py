"""Windows Common Item Dialog for choosing one or more source folders."""

from contextlib import contextmanager
from ctypes import POINTER, WinDLL, WINFUNCTYPE, addressof, byref, c_long, c_void_p, cast, string_at, wstring_at
from ctypes.wintypes import DWORD, HWND, LPCWSTR, UINT, ULONG
from pathlib import Path
from uuid import UUID


# GUIDs use the Windows byte order for the first three fields.
def _guid(value):
    return (DWORD * 4).from_buffer_copy(UUID(value).bytes_le)


_FILE_OPEN_DIALOG = _guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
_IID_FILE_OPEN_DIALOG = _guid("D57C7288-D4AD-4768-BE02-9D969532D960")
_SOURCE_PICKER_STATE = _guid("680C092E-3171-4F45-90FF-8B0C2B99F53E")
_IID_SHELL_ITEM = _guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")
_IID_UNKNOWN = _guid("00000000-0000-0000-C000-000000000046")
_IID_DIALOG_EVENTS = _guid("973510DB-7D7F-452B-8975-74A85828D354")
_FOS_PICKFOLDERS = 0x20
_FOS_FORCEFILESYSTEM = 0x40
_FOS_ALLOWMULTISELECT = 0x200
_SIGDN_FILESYSPATH = 0x80058000
_CANCELLED = c_long(0x800704C7).value


def _check(result, operation):
    if result < 0:
        raise OSError(f"{operation} (Windows 0x{result & 0xffffffff:08X}).")


def _method(interface, slot, result, *arguments):
    # The indices below follow the public Windows SDK interface declarations.
    table = cast(interface, POINTER(POINTER(c_void_p))).contents
    return WINFUNCTYPE(result, c_void_p, *arguments)(table[slot])


@contextmanager
def _release(interface):
    try:
        yield interface
    finally:
        _method(interface, 2, ULONG)(interface)  # IUnknown::Release


def _shell_path(item, free):
    name = c_void_p()
    get_name = _method(item, 5, c_long, UINT, POINTER(c_void_p))
    try:
        _check(get_name(item, _SIGDN_FILESYSPATH, byref(name)), "No se pudo leer la ruta de una carpeta")
        return Path(wstring_at(name))
    finally:
        free(name)


class _FolderEvents:
    """Retain the folder shown in the dialog, including when the user cancels."""

    def __init__(self, free):
        self.visited = None
        self._refs = 1
        self._free = free
        callback = WINFUNCTYPE(c_long, c_void_p, c_void_p)

        def ignore(_this, _dialog):
            return 0

        def ignore_item(_this, _dialog, _item):
            return 0

        def default_response(_this, _dialog, _item, response):
            response[0] = 0
            return 0

        item_callback = WINFUNCTYPE(c_long, c_void_p, c_void_p, c_void_p)
        response_callback = WINFUNCTYPE(c_long, c_void_p, c_void_p, c_void_p, POINTER(UINT))
        self._callbacks = (
            WINFUNCTYPE(c_long, c_void_p, c_void_p, POINTER(c_void_p))(self._query),
            WINFUNCTYPE(ULONG, c_void_p)(self._add_ref),
            WINFUNCTYPE(ULONG, c_void_p)(self._release_ref),
            callback(ignore),                     # OnFileOk
            item_callback(ignore_item),           # OnFolderChanging
            callback(self._changed),              # OnFolderChange
            callback(ignore),                     # OnSelectionChange
            response_callback(default_response),  # OnShareViolation
            callback(ignore),                     # OnTypeChange
            response_callback(default_response),  # OnOverwrite
        )
        self._table = (c_void_p * len(self._callbacks))(*(cast(fn, c_void_p).value for fn in self._callbacks))
        self.interface = c_void_p(addressof(self._table))

    def _query(self, this, iid, output):
        output[0] = None
        if string_at(iid, 16) not in (bytes(_IID_UNKNOWN), bytes(_IID_DIALOG_EVENTS)):
            return c_long(0x80004002).value  # E_NOINTERFACE
        output[0] = this
        self._add_ref(this)
        return 0

    def _add_ref(self, _):
        self._refs += 1
        return self._refs

    def _release_ref(self, _):
        self._refs -= 1
        return self._refs

    def _changed(self, _this, dialog):
        folder = c_void_p()
        get_folder = _method(dialog, 13, c_long, POINTER(c_void_p))
        if get_folder(dialog, byref(folder)) >= 0:
            with _release(folder):
                try:
                    self.visited = _shell_path(folder, self._free)
                except OSError:
                    pass  # The Shell can show virtual locations such as This PC.
        return 0


def _restore_folder(dialog, path):
    if not path.is_dir():
        return
    shell = WinDLL("shell32")
    create_item = shell.SHCreateItemFromParsingName
    create_item.argtypes = (LPCWSTR, c_void_p, c_void_p, POINTER(c_void_p))
    create_item.restype = c_long
    item = c_void_p()
    if create_item(str(path), None, byref(_IID_SHELL_ITEM), byref(item)) >= 0:
        with _release(item):
            set_folder = _method(dialog, 12, c_long, c_void_p)
            set_folder(dialog, item)  # Shell fallback applies if the folder is gone.


def _paths(dialog, free):
    items = c_void_p()
    get_results = _method(dialog, 27, c_long, POINTER(c_void_p))
    _check(get_results(dialog, byref(items)), "No se pudo obtener la selección")
    with _release(items):
        count = DWORD()
        get_count = _method(items, 7, c_long, POINTER(DWORD))
        _check(get_count(items, byref(count)), "No se pudieron contar las carpetas")
        get_item = _method(items, 8, c_long, DWORD, POINTER(c_void_p))
        paths = []
        for index in range(count.value):
            item = c_void_p()
            _check(get_item(items, index, byref(item)), "No se pudo leer una carpeta seleccionada")
            with _release(item):
                paths.append(_shell_path(item, free))
        return tuple(paths)


def choose_source_folders(owner: int, initial: Path | None) -> tuple[tuple[Path, ...], Path | None]:
    ole = WinDLL("ole32")
    ole.CoInitializeEx.argtypes = (c_void_p, DWORD)
    ole.CoInitializeEx.restype = c_long
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    ole.CoCreateInstance.argtypes = (c_void_p, c_void_p, DWORD, c_void_p, POINTER(c_void_p))
    ole.CoCreateInstance.restype = c_long
    ole.CoTaskMemFree.argtypes = (c_void_p,)
    ole.CoTaskMemFree.restype = None

    # COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE. Balance both S_OK and S_FALSE.
    _check(ole.CoInitializeEx(None, 0x2 | 0x4), "No se pudo iniciar el selector de Windows")
    try:
        dialog = c_void_p()
        result = ole.CoCreateInstance(byref(_FILE_OPEN_DIALOG), None, 1, byref(_IID_FILE_OPEN_DIALOG), byref(dialog))
        _check(result, "No se pudo crear el selector de Windows")
        with _release(dialog):
            # Windows persists this dialog's navigation state independently of other pickers.
            set_client_guid = _method(dialog, 24, c_long, c_void_p)
            _check(set_client_guid(dialog, byref(_SOURCE_PICKER_STATE)), "No se pudo recuperar la ubicación del selector")

            options = DWORD()
            get_options = _method(dialog, 10, c_long, POINTER(DWORD))
            _check(get_options(dialog, byref(options)), "No se pudo leer la configuración del selector")
            set_options = _method(dialog, 9, c_long, DWORD)
            flags = options.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM | _FOS_ALLOWMULTISELECT
            _check(set_options(dialog, flags), "No se pudo habilitar la selección de carpetas")

            set_title = _method(dialog, 17, c_long, LPCWSTR)
            _check(set_title(dialog, "Elegir carpetas de origen"), "No se pudo preparar el selector")
            set_ok = _method(dialog, 18, c_long, LPCWSTR)
            _check(set_ok(dialog, "Añadir"), "No se pudo preparar el botón del selector")

            if initial is not None:
                _restore_folder(dialog, initial)
            events = _FolderEvents(ole.CoTaskMemFree)
            cookie = DWORD()
            advise = _method(dialog, 7, c_long, POINTER(c_void_p), POINTER(DWORD))
            _check(advise(dialog, byref(events.interface), byref(cookie)), "No se pudo seguir la navegación del selector")
            try:
                show = _method(dialog, 3, c_long, HWND)
                result = show(dialog, owner)
                if result == _CANCELLED:
                    return (), events.visited
                _check(result, "No se pudo abrir el selector de Windows")
                return _paths(dialog, ole.CoTaskMemFree), events.visited
            finally:
                unadvise = _method(dialog, 8, c_long, DWORD)
                unadvise(dialog, cookie.value)
    finally:
        ole.CoUninitialize()

