import ctypes
import msvcrt
import os
from ctypes import wintypes


READ_ATTRIBUTES = 0x80
GENERIC_READ = 0x80000000
SHARE_READ_WRITE_DELETE = 0x7
SHARE_READ = 0x1
DELETE_ACCESS = 0x10000
OPEN_EXISTING = 3
OPEN_REPARSE_POINT = 0x00200000
OPEN_NO_RECALL = 0x00100000
INVALID_HANDLE = ctypes.c_void_p(-1).value

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
create_file = kernel32.CreateFileW
create_file.argtypes = (
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
)
create_file.restype = wintypes.HANDLE
close_handle = kernel32.CloseHandle
close_handle.argtypes = (wintypes.HANDLE,)
close_handle.restype = wintypes.BOOL
get_drive_type = kernel32.GetDriveTypeW
get_drive_type.argtypes = (wintypes.LPCWSTR,)
get_drive_type.restype = wintypes.UINT


def is_remote_drive(anchor: str) -> bool:
    return get_drive_type(anchor) == 4


def open_readonly(path: str, *, attributes_only: bool = False) -> int:
    return _open(path, READ_ATTRIBUTES if attributes_only else GENERIC_READ, SHARE_READ_WRITE_DELETE)


def open_locked(path: str, *, allow_delete: bool = False) -> int:
    return _open(path, GENERIC_READ | (DELETE_ACCESS if allow_delete else 0), SHARE_READ)


def copy_file_times(descriptor: int, created_ns: int | None, accessed_ns: int, modified_ns: int) -> None:
    def convert(timestamp):
        intervals = timestamp // 100 + 116444736000000000
        return wintypes.FILETIME(intervals & 0xFFFFFFFF, intervals >> 32)

    set_times = kernel32.SetFileTime
    pointer = ctypes.POINTER(wintypes.FILETIME)
    set_times.argtypes = (wintypes.HANDLE, pointer, pointer, pointer)
    set_times.restype = wintypes.BOOL
    created = convert(created_ns) if created_ns is not None else None
    if not set_times(msvcrt.get_osfhandle(descriptor), created, convert(accessed_ns), convert(modified_ns)):
        raise ctypes.WinError(ctypes.get_last_error())


def rename_locked(descriptor: int, destination: str) -> None:
    class FileRenameInfo(ctypes.Structure):
        _fields_ = (
            ("ReplaceIfExists", wintypes.BOOL), ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * 1),
        )

    name = destination.encode("utf-16-le")
    offset = FileRenameInfo.FileName.offset
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(FileRenameInfo), offset + len(name) + 2))
    info = FileRenameInfo.from_buffer(buffer)
    info.FileNameLength = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))
    rename = kernel32.SetFileInformationByHandle
    rename.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    rename.restype = wintypes.BOOL
    # FileRenameInfo and ReplaceIfExists=FALSE rename the already verified handle.
    if not rename(msvcrt.get_osfhandle(descriptor), 3, buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())


def delete_locked(descriptor: int) -> None:
    mark = kernel32.SetFileInformationByHandle
    mark.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    mark.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(descriptor)
    # FileDispositionInfoEx with DELETE and POSIX_SEMANTICS lets existing readers finish.
    flags = wintypes.DWORD(0x1 | 0x2)
    if mark(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
        return
    error = ctypes.get_last_error()
    if error not in (1, 50, 87):
        raise ctypes.WinError(error)
    disposition = ctypes.c_ubyte(1)
    if not mark(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
        raise ctypes.WinError(ctypes.get_last_error())


def _open(path: str, access: int, share: int) -> int:
    # Open the final component itself, even if it was replaced by a reparse point.
    handle = create_file(
        path, access, share, None, OPEN_EXISTING, OPEN_REPARSE_POINT | OPEN_NO_RECALL, None,
    )
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close_handle(handle)
        raise
