"""Handle-based file layer (S2b): the file operations that run AFTER ``authorize``.

``authorize`` / ``revalidate`` (``studio.config.guard``) only CHECK. A path-based operation that follows
the check can be redirected by a folder swapped for a junction in between (docs/security-model.md
section 4, ADR-0008 U-11). This module therefore never uses a path string for an operation after
authorization. The one place a path string is used is ``open_dir``'s ``CreateFileW``, immediately after
``revalidate``; everything else is relative to an open directory handle or acts on a handle.

Protocol, for every primitive that takes an ``Authorization``:
1. ``is_issued`` and the operation are checked, then ``revalidate`` runs immediately before the syscall;
2. directories are opened WITHOUT following reparse points (``FILE_FLAG_OPEN_REPARSE_POINT``) and children
   are created or opened relative to the parent handle (``NtCreateFile`` with ``RootDirectory``,
   ``OBJ_DONT_REPARSE``), so a link below the parent is never followed;
3. the opened handle is checked: not a reparse point, the expected object type, and its final path
   (``GetFinalPathNameByHandleW``, ``FILE_NAME_NORMALIZED``, ``\\\\?\\`` stripped, compared with
   ``same_path``) equals the authorized path. A handle that THIS call created and that fails a check is
   deleted through the handle before the error is raised; a pre-existing object is only closed. That
   includes the source of a rename: when a rename succeeded but cannot be verified, the file is left where
   it is, the handle is closed and ``RenameUnverified`` is raised;
4. directory handles share read and write but never delete, so a held folder cannot be renamed or replaced
   under the handle;
5. rename, set-read-only and delete re-read the hard-link count through the handle immediately before the
   syscall and refuse a multi-link file (ADR-0008 P-2). A move needs a MOVE_SOURCE authorization for the
   source and a WRITE authorization for the target (R-67).

Backing calls (ctypes only; ``kernel32`` and ``ntdll``): ``CreateFileW`` (open_dir), ``NtCreateFile``
(create_dir, create_temp_file, reopen), ``GetFileInformationByHandleEx`` (``FileIdInfo``,
``FileAttributeTagInfo``, ``FileStandardInfo``, ``FileBasicInfo``), ``SetFileInformationByHandle``
(``FileDispositionInfo``, ``FileBasicInfo``), ``NtSetInformationFile`` (``FileRenameInformation`` with
``RootDirectory``; PD-1), ``WriteFile``,
``ReadFile``, ``SetFilePointerEx``, ``FlushFileBuffers``, ``GetFinalPathNameByHandleW``.

Scratch cleanup (R-68): ``open_child_dir`` (``NtCreateFile``), ``list_dir``
(``GetFileInformationByHandleEx(FileIdExtdDirectoryInfo)``), ``delete_child`` and ``delete_tree``.
``delete_child`` is authorized by the PARENT's DELETE authorization, a lexical policy check of the child
and checks on the child's handle, not by an ``Authorization`` for the child: the guard refuses every
reparse point, and a link inside a scratch folder must be removable as a name. ``delete_tree`` stops at the
first refusal and never forces one (no attribute is cleared, no link is followed).

There is no path-based fallback anywhere: no ``os.replace``, ``os.remove`` or ``MoveFileEx`` by path.
"""

from __future__ import annotations

import ctypes
import hashlib
import ntpath
import re
import sys
import weakref
from collections.abc import Iterable
from ctypes import wintypes
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from studio.config.guard import Authorization, authorize_child, is_issued, revalidate
from studio.config.paths import PathValidationError, same_path, validate_segment
from studio.config.scopes import AccessDenied, AccessPolicy, Actor, FsOp

__all__ = [
    "DirEntry",
    "DirHandle",
    "FileHandle",
    "FileId",
    "FileIdMismatch",
    "HandleError",
    "HandleRefused",
    "NameClash",
    "RenameUnverified",
    "SharingViolation",
    "TempFile",
    "create_dir",
    "create_temp_file",
    "delete_by_handle",
    "delete_child",
    "delete_tree",
    "file_id",
    "list_dir",
    "open_child_dir",
    "open_dir",
    "rename_by_handle",
    "reopen",
    "set_readonly",
    "sha256_by_handle",
]

# --- errors --------------------------------------------------------------------------------------------


class HandleRefused(AccessDenied):
    """A security refusal: reparse point, wrong object type, final path differs from the authorized path,
    wrong operation, wrong parent. It is an ``AccessDenied``, so existing handlers still see it."""


class FileIdMismatch(HandleRefused):
    """The reopened file's ID differs from the recorded one: another file now has the name."""


class RenameUnverified(HandleRefused):
    """The rename syscall succeeded but the result failed verification. Nothing was deleted and the handle
    is closed. ``landed`` is the final path read from the handle, or None when it could not be read."""

    def __init__(self, message: str, *, source: Path, target: Path, landed: str | None) -> None:
        super().__init__(message)
        self.source = source
        self.target = target
        self.landed = landed


class HandleError(OSError):
    """An operational failure of a handle call. ``ntstatus`` / ``win_error`` carry the raw code."""

    def __init__(
        self, message: str, *, ntstatus: int | None = None, win_error: int | None = None
    ) -> None:
        super().__init__(message)
        self.ntstatus = ntstatus
        self.win_error = win_error


class SharingViolation(HandleError):
    """Another handle holds the file in a way the requested sharing forbids (retryable)."""


class NameClash(HandleError):
    """The name already exists (create or rename with ``ReplaceIfExists = FALSE``)."""


# --- constants -----------------------------------------------------------------------------------------

_STATUS_SHARING_VIOLATION = 0xC0000043
_STATUS_NAME_COLLISION = 0xC0000035
_STATUS_REPARSE_ENCOUNTERED = 0xC000050B
_STATUS_NOT_A_DIRECTORY = 0xC0000103
_STATUS_IS_A_DIRECTORY = 0xC00000BA
_ERROR_FILE_EXISTS = 80
_ERROR_NO_MORE_FILES = 18
_ERROR_SHARING_VIOLATION = 32
_ERROR_ALREADY_EXISTS = 183

_FILE_LIST_DIRECTORY = 0x1  # = FILE_READ_DATA
_FILE_ADD_FILE = 0x2  # = FILE_WRITE_DATA
_FILE_ADD_SUBDIRECTORY = 0x4  # = FILE_APPEND_DATA
_FILE_TRAVERSE = 0x20
_FILE_READ_ATTRIBUTES = 0x80
_FILE_WRITE_ATTRIBUTES = 0x100
_DELETE = 0x10000
_SYNCHRONIZE = 0x100000

_SHARE_READ = 0x1
_SHARE_WRITE = 0x2
_OPEN_EXISTING = 3
_FLAG_BACKUP_SEMANTICS = 0x02000000
_FLAG_OPEN_REPARSE_POINT = 0x00200000

_FILE_DIRECTORY_FILE = 0x1
_FILE_NON_DIRECTORY_FILE = 0x40
_FILE_SYNCHRONOUS_IO_NONALERT = 0x20
_FILE_OPEN_REPARSE_POINT = 0x00200000
_FILE_OPEN = 1
_FILE_CREATE = 2
_FILE_OPEN_IF = 3
_FILE_CREATED = 2  # IO_STATUS_BLOCK.Information after a create disposition
_OBJ_CASE_INSENSITIVE = 0x40
_OBJ_DONT_REPARSE = 0x1000
_ATTR_NORMAL = 0x80
_ATTR_READONLY = 0x1
_ATTR_DIRECTORY = 0x10
_ATTR_REPARSE_POINT = 0x400

# FILE_INFO_BY_HANDLE_CLASS
_INFO_BASIC = 0
_INFO_STANDARD = 1
_INFO_RENAME = 3
_INFO_DISPOSITION = 4
_INFO_ATTRIBUTE_TAG = 9
_INFO_ID = 18
_INFO_ID_EXTD_DIR = 19
_INFO_ID_EXTD_DIR_RESTART = 20
_NT_FILE_RENAME_INFORMATION = 10  # FILE_INFORMATION_CLASS for NtSetInformationFile

_DIR_READ_ACCESS = _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE
_DIR_WRITE_ACCESS = _FILE_ADD_FILE | _FILE_ADD_SUBDIRECTORY | _FILE_WRITE_ATTRIBUTES
_FILE_ACCESS = (
    _FILE_LIST_DIRECTORY  # FILE_READ_DATA
    | _FILE_ADD_FILE  # FILE_WRITE_DATA
    | _FILE_READ_ATTRIBUTES
    | _FILE_WRITE_ATTRIBUTES
    | _DELETE
    | _SYNCHRONIZE
)
_REOPEN_ACCESS = (
    _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES | _FILE_WRITE_ATTRIBUTES | _DELETE | _SYNCHRONIZE
)

_MUTATING = frozenset({FsOp.WRITE, FsOp.DELETE})
_DRIVE_PATH = re.compile(r"^[A-Za-z]:\\")
_CHUNK = 1 << 20
_LIST_BUFFER = 1 << 16

# --- ctypes layer --------------------------------------------------------------------------------------


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", wintypes.LPWSTR),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", ctypes.c_void_p),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_longlong),
        ("LastAccessTime", ctypes.c_longlong),
        ("LastWriteTime", ctypes.c_longlong),
        ("ChangeTime", ctypes.c_longlong),
        ("FileAttributes", wintypes.DWORD),
    ]


class _FileStandardInfo(ctypes.Structure):
    _fields_ = [
        ("AllocationSize", ctypes.c_longlong),
        ("EndOfFile", ctypes.c_longlong),
        ("NumberOfLinks", wintypes.DWORD),
        ("DeletePending", wintypes.BOOLEAN),
        ("Directory", wintypes.BOOLEAN),
    ]


class _FileAttributeTagInfo(ctypes.Structure):
    _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("VolumeSerialNumber", ctypes.c_ulonglong), ("FileId", ctypes.c_ubyte * 16)]


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = [("DeleteFile", wintypes.BOOLEAN)]


class _Api:
    """The kernel32 / ntdll entry points, with explicit prototypes. Built once, on Windows only."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise HandleError("the handle layer needs Windows")
        k: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        n: Any = ctypes.WinDLL("ntdll")
        vp, dw = ctypes.c_void_p, wintypes.DWORD
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, dw, dw, vp, dw, dw, vp]
        k.CreateFileW.restype = vp
        k.CloseHandle.argtypes = [vp]
        k.CloseHandle.restype = wintypes.BOOL
        k.GetFileInformationByHandleEx.argtypes = [vp, ctypes.c_int, vp, dw]
        k.GetFileInformationByHandleEx.restype = wintypes.BOOL
        k.SetFileInformationByHandle.argtypes = [vp, ctypes.c_int, vp, dw]
        k.SetFileInformationByHandle.restype = wintypes.BOOL
        k.GetFinalPathNameByHandleW.argtypes = [vp, wintypes.LPWSTR, dw, dw]
        k.GetFinalPathNameByHandleW.restype = dw
        k.WriteFile.argtypes = [vp, vp, dw, ctypes.POINTER(dw), vp]
        k.WriteFile.restype = wintypes.BOOL
        k.ReadFile.argtypes = [vp, vp, dw, ctypes.POINTER(dw), vp]
        k.ReadFile.restype = wintypes.BOOL
        k.FlushFileBuffers.argtypes = [vp]
        k.FlushFileBuffers.restype = wintypes.BOOL
        k.SetFilePointerEx.argtypes = [vp, ctypes.c_longlong, vp, dw]
        k.SetFilePointerEx.restype = wintypes.BOOL
        n.NtCreateFile.argtypes = [
            ctypes.POINTER(vp),
            dw,
            ctypes.POINTER(_ObjectAttributes),
            ctypes.POINTER(_IoStatusBlock),
            vp,
            dw,
            dw,
            dw,
            dw,
            vp,
            dw,
        ]
        n.NtCreateFile.restype = ctypes.c_long
        n.NtSetInformationFile.argtypes = [vp, ctypes.POINTER(_IoStatusBlock), vp, dw, ctypes.c_int]
        n.NtSetInformationFile.restype = ctypes.c_long
        n.RtlNtStatusToDosError.argtypes = [wintypes.ULONG]
        n.RtlNtStatusToDosError.restype = wintypes.ULONG
        self.k = k
        self.n = n


@cache
def _api() -> _Api:
    return _Api()


def _last_error() -> int:
    return ctypes.get_last_error()


def _win_error(what: str, code: int | None = None) -> HandleError:
    code = _last_error() if code is None else code
    if code == _ERROR_SHARING_VIOLATION:
        return SharingViolation(f"{what}: sharing violation", win_error=code)
    if code in (_ERROR_ALREADY_EXISTS, _ERROR_FILE_EXISTS):
        return NameClash(f"{what}: the name already exists", win_error=code)
    return HandleError(f"{what}: Win32 error {code}", win_error=code)


def _nt_error(what: str, status: int) -> Exception:
    status &= 0xFFFFFFFF
    if status == _STATUS_SHARING_VIOLATION:
        return SharingViolation(f"{what}: sharing violation", ntstatus=status)
    if status == _STATUS_NAME_COLLISION:
        return NameClash(f"{what}: the name already exists", ntstatus=status)
    if status == _STATUS_REPARSE_ENCOUNTERED:
        return HandleRefused(f"{what}: a reparse point was encountered")
    if status in (_STATUS_NOT_A_DIRECTORY, _STATUS_IS_A_DIRECTORY):
        return HandleRefused(f"{what}: wrong kind of object (file versus directory)")
    dos = int(_api().n.RtlNtStatusToDosError(status))
    return HandleError(
        f"{what}: NTSTATUS 0x{status:08X} (Win32 {dos})", ntstatus=status, win_error=dos
    )


def _close_raw(raw: int) -> None:
    try:
        _api().k.CloseHandle(raw)
    except Exception:  # noqa: BLE001, S110 - a finalizer at interpreter exit must not raise
        pass


# --- handle objects ------------------------------------------------------------------------------------

_TOKEN = object()


class _Handle:
    """Owns one Win32 handle. Closing twice is a no-op; a leaked handle is closed by a finalizer."""

    path: Path
    auth: Authorization

    def __init__(self, token: object, raw: int, path: Path, auth: Authorization) -> None:
        if token is not _TOKEN:
            raise TypeError("handles are created only by studio.config.handles primitives")
        self._raw = raw
        self._finalizer = weakref.finalize(self, _close_raw, raw)
        self.path = path
        self.auth = auth

    @property
    def closed(self) -> bool:
        return not self._finalizer.alive

    def close(self) -> None:
        self._finalizer()

    def __enter__(self) -> _Handle:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _h(self) -> int:
        if self.closed:
            raise ValueError("the handle is closed")
        return self._raw


class DirHandle(_Handle):
    """An open directory (opened without following reparse points; no ``FILE_SHARE_DELETE``)."""

    def __enter__(self) -> DirHandle:
        return self


class FileHandle(_Handle):
    """An open file (share mode ``FILE_SHARE_READ`` only)."""

    def __enter__(self) -> FileHandle:
        return self


@dataclass(frozen=True, slots=True)
class FileId:
    """Volume serial number and 128-bit file ID, from ``GetFileInformationByHandleEx(FileIdInfo)``."""

    volume_serial: int
    file_id: int


@dataclass(frozen=True, slots=True)
class DirEntry:
    """One entry of a held directory, as the directory itself reports it (nothing is opened)."""

    name: str
    is_dir: bool
    is_reparse_point: bool
    reparse_tag: int
    file_id: FileId


@dataclass(frozen=True, slots=True)
class TempFile:
    handle: FileHandle
    sha256: str
    size: int
    file_id: FileId


# --- internals -----------------------------------------------------------------------------------------


def _info(h: int, cls: int, struct: Any, what: str) -> Any:
    out = struct()
    if not _api().k.GetFileInformationByHandleEx(h, cls, ctypes.byref(out), ctypes.sizeof(out)):
        raise _win_error(what)
    return out


def _final_path(h: int) -> str:
    k = _api().k
    size = 512
    while True:
        buf = ctypes.create_unicode_buffer(size)
        n = k.GetFinalPathNameByHandleW(h, buf, size, 0)  # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS
        if n == 0:
            raise _win_error("GetFinalPathNameByHandle")
        if n < size:
            return buf.value
        size = n + 1


def _normalised_final_path(h: int) -> str:
    """The final path with the ``\\\\?\\`` prefix removed. UNC, volume-GUID and other forms are refused."""
    raw = _final_path(h)
    if not raw.startswith("\\\\?\\"):
        raise HandleRefused(f"final path {raw!r} is not a Win32 file namespace path")
    plain = raw[4:]
    if not _DRIVE_PATH.match(plain):
        raise HandleRefused(f"final path {raw!r} is not on a lettered drive")
    return plain


def _discard(h: int) -> None:
    """Mark the object behind a handle created by THIS call for deletion on close (best effort)."""
    flag = _FileDispositionInfo(True)
    _api().k.SetFileInformationByHandle(
        h, _INFO_DISPOSITION, ctypes.byref(flag), ctypes.sizeof(flag)
    )


def _check_object(h: int, path: Path, *, directory: bool) -> None:
    """Reparse point, object type and final path of an opened handle. Raises ``HandleRefused``."""
    tag = _info(h, _INFO_ATTRIBUTE_TAG, _FileAttributeTagInfo, "GetFileInformationByHandleEx(tag)")
    if tag.FileAttributes & _ATTR_REPARSE_POINT:
        raise HandleRefused(f"{path}: is a reparse point")
    if bool(tag.FileAttributes & _ATTR_DIRECTORY) != directory:
        raise HandleRefused(f"{path}: expected a {'directory' if directory else 'file'}")
    final = _normalised_final_path(h)
    if not same_path(final, path):
        raise HandleRefused(f"{path}: the opened handle resolves to {final}")


def _single_link(h: int, path: Path) -> None:
    """Refuse a file with more than one hard link, as read through the handle."""
    std = _info(h, _INFO_STANDARD, _FileStandardInfo, "GetFileInformationByHandleEx(standard)")
    if std.NumberOfLinks != 1:
        raise HandleRefused(f"{path}: has {std.NumberOfLinks} hard links")


def _landed(h: int) -> str:
    """The final path of a file just renamed."""
    return _normalised_final_path(h)


def _wrap(
    raw: int, path: Path, auth: Authorization, *, directory: bool, created: bool, cls: type[Any]
) -> Any:
    """Verify a freshly opened handle and wrap it. A failed check on a handle this call created deletes
    the object through the handle; on a pre-existing object it only closes."""
    try:
        _check_object(raw, path, directory=directory)
    except BaseException:
        if created:
            _discard(raw)
        _close_raw(raw)
        raise
    return cls(_TOKEN, raw, path, auth)


def _authorize_use(policy: AccessPolicy, auth: object, ops: frozenset[FsOp]) -> Authorization:
    if not is_issued(auth):
        raise HandleRefused("not an Authorization issued by authorize")
    assert isinstance(auth, Authorization)
    if auth.op not in ops:
        raise HandleRefused(f"{auth.path}: authorized for {auth.op.value}, not for this operation")
    return revalidate(policy, auth)


def _child_name(auth: Authorization) -> str:
    try:
        return validate_segment(auth.path.name)
    except PathValidationError as exc:
        raise HandleRefused(f"{auth.path}: invalid name: {exc}") from None


def _check_parent(parent: DirHandle, auth: Authorization, *, mutating: bool = True) -> int:
    h = parent._h()
    if mutating and parent.auth.op not in _MUTATING:
        raise HandleRefused(f"{parent.path}: the directory handle was not opened for mutation")
    if not same_path(auth.path.parent, parent.path):
        raise HandleRefused(f"{auth.path}: is not a direct child of {parent.path}")
    final = _normalised_final_path(
        h
    )  # the held folder cannot move, but verify before relying on it
    if not same_path(final, parent.path):
        raise HandleRefused(f"{parent.path}: the directory handle now resolves to {final}")
    return h


def _nt_create(
    parent_raw: int,
    name: str,
    *,
    access: int,
    share: int,
    disposition: int,
    options: int,
    attributes: int,
    what: str,
) -> tuple[int, bool]:
    """``NtCreateFile`` relative to ``parent_raw``. Returns (handle, created)."""
    us = _UnicodeString()
    size = len(name.encode("utf-16-le", "surrogatepass"))  # bytes of UTF-16 units, not code points
    us.Length = size
    us.MaximumLength = size + 2
    us.Buffer = name
    oa = _ObjectAttributes()
    oa.Length = ctypes.sizeof(_ObjectAttributes)
    oa.RootDirectory = parent_raw
    oa.ObjectName = ctypes.pointer(us)
    oa.Attributes = _OBJ_CASE_INSENSITIVE | _OBJ_DONT_REPARSE
    iosb = _IoStatusBlock()
    out = ctypes.c_void_p()
    status = _api().n.NtCreateFile(
        ctypes.byref(out),
        access,
        ctypes.byref(oa),
        ctypes.byref(iosb),
        None,
        attributes,
        share,
        disposition,
        options | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT,
        None,
        0,
    )
    if status & 0xFFFFFFFF:
        if out.value:  # an informational or warning status can still return a handle
            if iosb.Information == _FILE_CREATED:
                _discard(out.value)
            _close_raw(out.value)
        raise _nt_error(what, status)
    assert out.value is not None
    return out.value, iosb.Information == _FILE_CREATED


# --- 1. open_dir ---------------------------------------------------------------------------------------


def open_dir(policy: AccessPolicy, auth: Authorization, *, delete: bool = False) -> DirHandle:
    """Open the authorized directory WITHOUT following reparse points, and check the handle.

    ``auth`` may be for READ (list and traverse only), WRITE or DELETE (also add files and
    subdirectories). ``delete=True`` adds DELETE access so the empty folder can later be removed with
    ``delete_by_handle``; it needs a WRITE or DELETE authorization.
    """
    ops = frozenset({FsOp.READ, FsOp.WRITE, FsOp.DELETE})
    fresh = _authorize_use(policy, auth, ops)
    if delete and fresh.op not in _MUTATING:
        raise HandleRefused(f"{fresh.path}: DELETE access needs a write or delete authorization")
    access = _DIR_READ_ACCESS
    if fresh.op in _MUTATING:
        access |= _DIR_WRITE_ACCESS
    if delete:
        access |= _DELETE
    win_path = "\\\\?\\" + ntpath.normpath(str(fresh.path))  # the only use of a path string
    raw = _api().k.CreateFileW(
        win_path,
        access,
        _SHARE_READ | _SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FLAG_BACKUP_SEMANTICS | _FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if raw is None or raw == ctypes.c_void_p(-1).value:
        raise _win_error(f"open {fresh.path}")
    return _wrap(raw, fresh.path, fresh, directory=True, created=False, cls=DirHandle)


# --- 2. create_dir -------------------------------------------------------------------------------------


def create_dir(
    policy: AccessPolicy,
    auth: Authorization,
    parent: DirHandle,
    *,
    exist_ok: bool = False,
) -> DirHandle:
    """Create the direct child directory named by ``auth.path`` relative to ``parent``. ``auth`` must be
    for WRITE. An existing directory raises ``NameClash`` unless ``exist_ok``."""
    fresh = _authorize_use(policy, auth, frozenset({FsOp.WRITE}))
    name = _child_name(fresh)
    parent_raw = _check_parent(parent, fresh)
    raw, created = _nt_create(
        parent_raw,
        name,
        access=_DIR_READ_ACCESS | _DIR_WRITE_ACCESS | _DELETE,
        share=_SHARE_READ | _SHARE_WRITE,
        disposition=_FILE_OPEN_IF if exist_ok else _FILE_CREATE,
        options=_FILE_DIRECTORY_FILE,
        attributes=0,
        what=f"create directory {fresh.path}",
    )
    return _wrap(raw, fresh.path, fresh, directory=True, created=created, cls=DirHandle)


# --- 4. file_id ----------------------------------------------------------------------------------------


def file_id(handle: FileHandle | DirHandle) -> FileId:
    """Volume serial number and file ID from the handle, via ``GetFileInformationByHandleEx(FileIdInfo)``
    (64-bit volume serial, 128-bit file ID; not the 32-bit ``GetFileInformationByHandle`` form)."""
    info = _info(handle._h(), _INFO_ID, _FileIdInfo, "GetFileInformationByHandleEx(FileIdInfo)")
    return FileId(info.VolumeSerialNumber, int.from_bytes(bytes(info.FileId), "little"))


# --- 3. create_temp_file -------------------------------------------------------------------------------


def create_temp_file(
    policy: AccessPolicy,
    auth: Authorization,
    parent: DirHandle,
    chunks: Iterable[bytes],
) -> TempFile:
    """Create a NEW file named by ``auth.path`` relative to ``parent`` (fails with ``NameClash`` if it
    exists), write ``chunks`` while hashing SHA-256, flush, and return the open handle, digest, size and
    file ID. ``auth`` must be for WRITE. On any failure after creation the file is deleted through the
    handle. The handle shares read only."""
    fresh = _authorize_use(policy, auth, frozenset({FsOp.WRITE}))
    name = _child_name(fresh)
    parent_raw = _check_parent(parent, fresh)
    raw, _ = _nt_create(
        parent_raw,
        name,
        access=_FILE_ACCESS,
        share=_SHARE_READ,
        disposition=_FILE_CREATE,
        options=_FILE_NON_DIRECTORY_FILE,
        attributes=_ATTR_NORMAL,
        what=f"create file {fresh.path}",
    )
    handle: FileHandle = _wrap(
        raw, fresh.path, fresh, directory=False, created=True, cls=FileHandle
    )
    try:
        digest = hashlib.sha256()
        size = 0
        k = _api().k
        for chunk in chunks:
            data = bytes(chunk)
            digest.update(data)
            for off in range(0, len(data), _CHUNK):
                piece = data[off : off + _CHUNK]
                done = wintypes.DWORD()
                if not k.WriteFile(raw, piece, len(piece), ctypes.byref(done), None):
                    raise _win_error("WriteFile")
                if done.value != len(piece):
                    raise HandleError("WriteFile: short write")
            size += len(data)
        if not k.FlushFileBuffers(raw):
            raise _win_error("FlushFileBuffers")
        return TempFile(handle, digest.hexdigest(), size, file_id(handle))
    except BaseException:
        _discard(raw)
        handle.close()
        raise


# --- 5. reopen -----------------------------------------------------------------------------------------


def reopen(
    policy: AccessPolicy,
    auth: Authorization,
    parent: DirHandle,
    expected: FileId,
) -> FileHandle:
    """Open the existing file named by ``auth.path`` relative to ``parent`` with DELETE access and
    ``FILE_SHARE_READ`` only, then verify it is a single-link file with the recorded ``expected`` ID at
    the authorized path. ``auth`` is for WRITE, DELETE or MOVE_SOURCE. A sharing violation raises ``SharingViolation``;
    a different file ID raises ``FileIdMismatch``. A failed check closes the handle and deletes nothing."""
    fresh = _authorize_use(policy, auth, _MUTATING | {FsOp.MOVE_SOURCE})
    name = _child_name(fresh)
    parent_raw = _check_parent(parent, fresh)
    raw, _ = _nt_create(
        parent_raw,
        name,
        access=_REOPEN_ACCESS,
        share=_SHARE_READ,
        disposition=_FILE_OPEN,
        options=_FILE_NON_DIRECTORY_FILE,
        attributes=0,
        what=f"reopen {fresh.path}",
    )
    handle: FileHandle = _wrap(
        raw, fresh.path, fresh, directory=False, created=False, cls=FileHandle
    )
    try:
        _single_link(raw, fresh.path)
        if file_id(handle) != expected:
            raise FileIdMismatch(f"{fresh.path}: the file ID differs from the recorded one")
    except BaseException:
        handle.close()
        raise
    return handle


# --- 6. rename_by_handle -------------------------------------------------------------------------------


def rename_by_handle(
    policy: AccessPolicy,
    handle: FileHandle,
    source_auth: Authorization,
    target_auth: Authorization,
    target_dir: DirHandle,
) -> None:
    """Rename the open file into ``target_dir`` under the name in ``target_auth.path`` with
    ``NtSetInformationFile(FileRenameInformation)`` on the handle (PD-1: kernel32's ``FileRenameInfo``
    refuses a ``RootDirectory`` on this machine): ``RootDirectory`` = ``target_dir``, a relative name,
    ``ReplaceIfExists = FALSE``. A name clash raises ``NameClash`` and leaves both files unchanged.
    The handle needs DELETE access (``create_temp_file`` and ``reopen`` give it). ``source_auth`` must be
    a MOVE_SOURCE authorization for ``handle.path`` (R-67) and ``target_auth`` a WRITE authorization.

    On success ``handle.path`` and ``handle.auth`` become the target's. If the rename succeeded but the
    landing path or link count cannot be verified, nothing is deleted, the handle is closed,
    ``handle.path`` names the landing path when it could be read (else the target) and
    ``RenameUnverified`` is raised."""
    raw = handle._h()
    source = _authorize_use(policy, source_auth, frozenset({FsOp.MOVE_SOURCE}))
    if not same_path(source.path, handle.path):
        raise HandleRefused(f"{source.path}: is not the object behind the handle ({handle.path})")
    fresh = _authorize_use(policy, target_auth, frozenset({FsOp.WRITE}))
    name = _child_name(fresh)
    dir_raw = _check_parent(target_dir, fresh)
    final = _normalised_final_path(raw)
    if not same_path(final, handle.path):
        raise HandleRefused(f"{handle.path}: the file handle now resolves to {final}")
    encoded = name.encode("utf-16-le")
    buf = ctypes.create_string_buffer(20 + len(encoded) + 2)
    ctypes.c_ubyte.from_buffer(buf, 0).value = 0  # ReplaceIfExists = FALSE
    ctypes.c_void_p.from_buffer(buf, 8).value = dir_raw  # RootDirectory
    ctypes.c_uint32.from_buffer(buf, 16).value = len(encoded)  # FileNameLength, in bytes
    ctypes.memmove(ctypes.addressof(buf) + 20, encoded, len(encoded))
    # PD-1: kernel32 SetFileInformationByHandle(FileRenameInfo) answers ERROR_INVALID_PARAMETER (87) when
    # RootDirectory is set, on this machine. The same operation one layer down, on the same handle with the
    # same buffer, is the handle-based fallback pre-approved by R-56.
    iosb = _IoStatusBlock()
    _single_link(raw, handle.path)
    status = _api().n.NtSetInformationFile(
        raw, ctypes.byref(iosb), buf, ctypes.sizeof(buf), _NT_FILE_RENAME_INFORMATION
    )
    if status & 0xFFFFFFFF:
        raise _nt_error(f"rename {handle.path} to {fresh.path}", status)
    old = handle.path
    handle.path = fresh.path  # the file has moved, whatever the checks below say
    handle.auth = fresh
    landed: str | None = None
    try:
        landed = _landed(raw)
        if not same_path(landed, fresh.path):
            handle.path = Path(landed)
            raise HandleRefused(f"the renamed file resolves to {landed}")
        _single_link(raw, fresh.path)
    except BaseException as exc:
        handle.close()  # never delete: the file existed before this call
        if not isinstance(exc, Exception):
            raise
        raise RenameUnverified(
            f"{old} renamed to {fresh.path} but not verified: {exc}",
            source=old,
            target=fresh.path,
            landed=landed,
        ) from exc


# --- 7. delete_by_handle -------------------------------------------------------------------------------


def delete_by_handle(
    policy: AccessPolicy, handle: FileHandle | DirHandle, auth: Authorization
) -> None:
    """Mark the object for deletion with ``SetFileInformationByHandle(FileDispositionInfo)``; it is
    removed when the last handle closes. ``auth`` must be a DELETE authorization for ``handle.path``, and
    the handle must have DELETE access. A read-only file or a non-empty directory is not removed."""
    raw = handle._h()
    fresh = _authorize_use(policy, auth, frozenset({FsOp.DELETE}))
    if not same_path(fresh.path, handle.path):
        raise HandleRefused(f"{fresh.path}: is not the object behind the handle ({handle.path})")
    final = _normalised_final_path(raw)
    if not same_path(final, handle.path):
        raise HandleRefused(f"{handle.path}: the handle now resolves to {final}")
    _single_link(raw, handle.path)
    flag = _FileDispositionInfo(True)
    if not _api().k.SetFileInformationByHandle(
        raw, _INFO_DISPOSITION, ctypes.byref(flag), ctypes.sizeof(flag)
    ):
        raise _win_error(f"delete {handle.path}")


# --- 8. set_readonly -----------------------------------------------------------------------------------


def set_readonly(policy: AccessPolicy, handle: FileHandle) -> None:
    """Set the read-only attribute with ``SetFileInformationByHandle(FileBasicInfo)`` on the same handle
    (the times are left at 0, which means unchanged; other attributes are kept)."""
    raw = handle._h()
    _authorize_use(policy, handle.auth, _MUTATING)
    final = _normalised_final_path(raw)
    if not same_path(final, handle.path):
        raise HandleRefused(f"{handle.path}: the file handle now resolves to {final}")
    current = _info(raw, _INFO_BASIC, _FileBasicInfo, "GetFileInformationByHandleEx(basic)")
    new = _FileBasicInfo()
    new.FileAttributes = (current.FileAttributes | _ATTR_READONLY) & ~_ATTR_NORMAL
    _single_link(raw, handle.path)
    if not _api().k.SetFileInformationByHandle(
        raw, _INFO_BASIC, ctypes.byref(new), ctypes.sizeof(new)
    ):
        raise _win_error(f"set read-only on {handle.path}")


# --- re-hash helper ------------------------------------------------------------------------------------


def sha256_by_handle(handle: FileHandle) -> str:
    """SHA-256 of the whole file, read through the handle from offset 0 (S5's verify and re-hash)."""
    raw = handle._h()
    k = _api().k
    if not k.SetFilePointerEx(raw, 0, None, 0):
        raise _win_error("SetFilePointerEx")
    digest = hashlib.sha256()
    buf = ctypes.create_string_buffer(_CHUNK)
    while True:
        got = wintypes.DWORD()
        if not k.ReadFile(raw, buf, _CHUNK, ctypes.byref(got), None):
            raise _win_error("ReadFile")
        if got.value == 0:
            return digest.hexdigest()
        digest.update(buf.raw[: got.value])


# --- 9. scratch cleanup (R-68) -------------------------------------------------------------------------


def open_child_dir(policy: AccessPolicy, auth: Authorization, parent: DirHandle) -> DirHandle:
    """Open the EXISTING direct child directory named by ``auth.path`` relative to ``parent``, without
    following a reparse point, and check the handle (a junction is refused). ``auth`` may be for READ,
    WRITE or DELETE, with the access of ``open_dir``; a mutating one needs a mutating parent handle."""
    fresh = _authorize_use(policy, auth, frozenset({FsOp.READ, FsOp.WRITE, FsOp.DELETE}))
    name = _child_name(fresh)
    mutating = fresh.op in _MUTATING
    parent_raw = _check_parent(parent, fresh, mutating=mutating)
    raw, _ = _nt_create(
        parent_raw,
        name,
        access=_DIR_READ_ACCESS | (_DIR_WRITE_ACCESS if mutating else 0),
        share=_SHARE_READ | _SHARE_WRITE,
        disposition=_FILE_OPEN,
        options=_FILE_DIRECTORY_FILE,
        attributes=0,
        what=f"open directory {fresh.path}",
    )
    return _wrap(raw, fresh.path, fresh, directory=True, created=False, cls=DirHandle)


def list_dir(handle: DirHandle) -> tuple[DirEntry, ...]:
    """The entries of a held directory, read through its handle (``.`` and ``..`` omitted). Reparse points
    are reported, never followed."""
    raw = handle._h()
    final = _normalised_final_path(raw)
    if not same_path(final, handle.path):
        raise HandleRefused(f"{handle.path}: the directory handle now resolves to {final}")
    volume = file_id(handle).volume_serial
    k = _api().k
    buf = ctypes.create_string_buffer(_LIST_BUFFER)
    entries: list[DirEntry] = []
    cls = _INFO_ID_EXTD_DIR_RESTART
    while True:
        if not k.GetFileInformationByHandleEx(raw, cls, buf, _LIST_BUFFER):
            code = _last_error()
            if code == _ERROR_NO_MORE_FILES:
                return tuple(entries)
            raise _win_error(f"list {handle.path}", code)
        cls = _INFO_ID_EXTD_DIR
        data = buf.raw
        offset = 0
        while True:  # FILE_ID_EXTD_DIR_INFO records
            step = int.from_bytes(data[offset : offset + 4], "little")
            attributes = int.from_bytes(data[offset + 56 : offset + 60], "little")
            length = int.from_bytes(data[offset + 60 : offset + 64], "little")
            tag = int.from_bytes(data[offset + 68 : offset + 72], "little")
            ident = int.from_bytes(data[offset + 72 : offset + 88], "little")
            name = data[offset + 88 : offset + 88 + length].decode("utf-16-le", "surrogatepass")
            if name not in (".", ".."):
                reparse = bool(attributes & _ATTR_REPARSE_POINT)
                entries.append(
                    DirEntry(
                        name,
                        bool(attributes & _ATTR_DIRECTORY),
                        reparse,
                        tag if reparse else 0,
                        FileId(volume, ident),
                    )
                )
            if step == 0:
                break
            offset += step


def delete_child(policy: AccessPolicy, auth: Authorization, parent: DirHandle, name: str) -> None:
    """Delete one entry of ``parent``: a file, an EMPTY directory, or a reparse point (removed as a name;
    its target is never opened). ``auth`` is the DELETE authorization of ``parent`` itself. A multi-link
    file raises ``HandleRefused``; a read-only file or non-empty directory raises ``HandleError``; another
    holder raises ``SharingViolation``. Nothing is ever forced."""
    fresh = _authorize_use(policy, auth, frozenset({FsOp.DELETE}))
    if not same_path(fresh.path, parent.path):
        raise HandleRefused(f"{fresh.path}: is not the folder behind the handle ({parent.path})")
    try:
        validate_segment(name)
    except PathValidationError as exc:
        raise HandleRefused(f"{parent.path}: invalid name {name!r}: {exc}") from None
    path = parent.path / name
    decision = policy.check(path, Actor.STUDIO, FsOp.DELETE)
    if not decision.allowed or decision.scope is None or decision.scope.name != fresh.scope_name:
        raise HandleRefused(f"{path}: not deletable in scope {fresh.scope_name!r}")
    parent_raw = parent._h()
    if parent.auth.op not in _MUTATING:
        raise HandleRefused(f"{parent.path}: the directory handle was not opened for mutation")
    final = _normalised_final_path(parent_raw)
    if not same_path(final, parent.path):
        raise HandleRefused(f"{parent.path}: the directory handle now resolves to {final}")
    raw, _ = _nt_create(
        parent_raw,
        name,
        access=_DELETE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
        share=_SHARE_READ | _SHARE_WRITE,
        disposition=_FILE_OPEN,
        options=0,  # a file, a directory or a reparse point itself
        attributes=0,
        what=f"open {path} for delete",
    )
    try:
        landed = _normalised_final_path(raw)
        if not same_path(landed, path):
            raise HandleRefused(f"{path}: the opened handle resolves to {landed}")
        tag = _info(
            raw, _INFO_ATTRIBUTE_TAG, _FileAttributeTagInfo, "GetFileInformationByHandleEx(tag)"
        )
        if not tag.FileAttributes & _ATTR_DIRECTORY:
            _single_link(raw, path)
        flag = _FileDispositionInfo(True)
        if not _api().k.SetFileInformationByHandle(
            raw, _INFO_DISPOSITION, ctypes.byref(flag), ctypes.sizeof(flag)
        ):
            raise _win_error(f"delete {path}")
    finally:
        _close_raw(raw)


def delete_tree(policy: AccessPolicy, auth: Authorization, dir_handle: DirHandle) -> int:
    """Delete everything UNDER the held directory, bottom-up, and return the number of entries deleted.
    The directory itself is kept. ``auth`` is its DELETE authorization. Entries are taken in name order and
    the first refusal or failure propagates (what was already deleted stays deleted). A reparse point is
    deleted as a name and never entered."""
    _authorize_use(policy, auth, frozenset({FsOp.DELETE}))
    if not same_path(auth.path, dir_handle.path):
        raise HandleRefused(f"{auth.path}: is not the folder behind the handle ({dir_handle.path})")
    deleted = 0
    for entry in sorted(list_dir(dir_handle), key=lambda e: (e.name.casefold(), e.name)):
        if entry.is_dir and not entry.is_reparse_point:
            child_auth = authorize_child(policy, auth, entry.name, FsOp.DELETE)
            with open_child_dir(policy, child_auth, dir_handle) as child:
                deleted += delete_tree(policy, child_auth, child)
        delete_child(policy, auth, dir_handle, entry.name)
        deleted += 1
    return deleted
