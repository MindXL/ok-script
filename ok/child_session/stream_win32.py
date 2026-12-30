"""Pagefile-backed slot and synchronization objects for one stream generation."""

import ctypes
import math
import sys
from contextlib import ExitStack, closing, contextmanager
from functools import cache

from .stream import StreamBusy, StreamError, StreamLockTimeout, StreamSpec, StreamStopped

if sys.platform == 'win32':
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPHANDLE, LPVOID

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [('nLength', DWORD), ('lpSecurityDescriptor', LPVOID), ('bInheritHandle', BOOL)]


_PAGE_READWRITE = 0x04
_FILE_MAP_WRITE = 0x02
_SYNCHRONIZE = 0x00100000
_EVENT_MODIFY_STATE = 0x02
_WAIT_ABANDONED = 0x80
_WAIT_TIMEOUT = 0x102
_ERROR_ALREADY_EXISTS = 183
_ERROR_INVALID_HANDLE = 6


class StreamPermissionError(StreamError):
    """The current token cannot create or open the stream objects."""


def _object_name(spec: StreamSpec, kind: str) -> str:
    return f'Global\\ok-frame-{spec.generation.hex()}-{kind}'


def _failed(operation, code):
    # Do not include object names or token information in diagnostics.
    if code in (5, 1314):  # ERROR_ACCESS_DENIED, ERROR_PRIVILEGE_NOT_HELD
        reason = 'access denied'
        if operation == 'CreateFileMappingW':
            reason += ' (creating a Global mapping requires SeCreateGlobalPrivilege)'
        raise StreamPermissionError(f'{operation}: {reason} (WinError {code})')
    raise StreamError(f'{operation} failed (WinError {code}): {ctypes.FormatError(code).strip()}')


def _user_security():
    import win32api
    import win32con
    import win32security

    try:
        with closing(win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)) as token:
            user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, user)
        descriptor = win32security.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorOwner(user, False)
        descriptor.SetSecurityDescriptorDacl(True, dacl, False)
    except win32api.error as exc:
        _failed('stream security descriptor', exc.winerror)
    # ctypes retains the backing buffer via the cast pointer.
    buffer = ctypes.create_string_buffer(bytes(descriptor))
    return _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), ctypes.cast(buffer, LPVOID), False)


@cache
def _kernel32():
    if sys.platform != 'win32':
        raise StreamError('child session frame streaming requires Windows')
    api = ctypes.WinDLL('kernel32', use_last_error=True)

    def checked(result, function, args):
        if not result:
            _failed(function.__name__, ctypes.get_last_error())
        return result

    def declare(name, result, *args):
        function = getattr(api, name)
        function.restype = result
        function.argtypes = args
        if result is BOOL or name == 'MapViewOfFile':
            function.errcheck = checked

    security = ctypes.POINTER(_SecurityAttributes)
    declare('CreateFileMappingW', HANDLE, HANDLE, security, DWORD, DWORD, DWORD, LPCWSTR)
    declare('CreateMutexW', HANDLE, security, BOOL, LPCWSTR)
    declare('CreateEventW', HANDLE, security, BOOL, BOOL, LPCWSTR)
    for name in ('OpenFileMappingW', 'OpenMutexW', 'OpenEventW'):
        declare(name, HANDLE, DWORD, BOOL, LPCWSTR)
    declare('MapViewOfFile', LPVOID, HANDLE, DWORD, DWORD, DWORD, ctypes.c_size_t)
    declare('UnmapViewOfFile', BOOL, LPVOID)
    declare('WaitForMultipleObjects', DWORD, DWORD, LPHANDLE, BOOL, DWORD)
    declare('ReleaseMutex', BOOL, HANDLE)
    declare('SetEvent', BOOL, HANDLE)
    declare('CloseHandle', BOOL, HANDLE)
    return api


class Win32Transport:
    """FrameStream pins this endpoint during each wait and locked access."""

    def __init__(self, spec: StreamSpec, *, create: bool):
        self._api = api = _kernel32()
        with ExitStack() as resources:
            def named(kind, function, *args):
                ctypes.set_last_error(0)
                handle = function(*args, _object_name(spec, kind))
                code = ctypes.get_last_error()
                if handle:
                    resources.callback(api.CloseHandle, handle)
                # Create* can return an existing object, or fail if its type differs.
                if create and code in (_ERROR_ALREADY_EXISTS, _ERROR_INVALID_HANDLE):
                    raise StreamBusy(f'stream {kind} already exists')
                if not handle:
                    _failed(function.__name__, code)
                return handle

            if create:
                security = ctypes.byref(_user_security())
                # INVALID_HANDLE_VALUE creates a mapping backed by the paging file.
                self._mapping = named('mapping', api.CreateFileMappingW, -1, security, _PAGE_READWRITE, 0, spec.capacity)
                self._mutex = named('mutex', api.CreateMutexW, security, False)
                self._ready = named('ready', api.CreateEventW, security, False, False)
                self._stop = named('stop', api.CreateEventW, security, True, False)
            else:
                self._mapping = named('mapping', api.OpenFileMappingW, _FILE_MAP_WRITE, False)
                self._mutex = named('mutex', api.OpenMutexW, _SYNCHRONIZE, False)
                access = _SYNCHRONIZE | _EVENT_MODIFY_STATE
                self._ready = named('ready', api.OpenEventW, access, False)
                self._stop = named('stop', api.OpenEventW, access, False)

            address = api.MapViewOfFile(self._mapping, _FILE_MAP_WRITE, 0, 0, spec.capacity)
            resources.callback(api.UnmapViewOfFile, address)
            self._buffer = (ctypes.c_ubyte * spec.capacity).from_address(address)
            self._resources = resources.pop_all()

    def _wait(self, timeout: float, other=None) -> bool:
        if self._buffer is None:
            raise StreamStopped('stream closed')
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError('invalid timeout')
        # Stop wins ties. Never round up to INFINITE or wrap a DWORD.
        handles = (HANDLE * 2)(self._stop, other)
        ms = math.ceil(min(timeout, 0xfffffffe / 1000) * 1000)
        result = self._api.WaitForMultipleObjects(1 if other is None else 2, handles, False, ms)
        if result == 0:
            raise StreamStopped('stream stopped')
        if result == 1:
            return True
        if result == _WAIT_TIMEOUT:
            return False
        if result == _WAIT_ABANDONED + 1:
            # The waiter now owns the mutex. Revoke the slot before releasing it.
            try:
                self.stop()
            finally:
                self._api.ReleaseMutex(self._mutex)
            raise StreamStopped('stream mutex abandoned')
        _failed('WaitForMultipleObjects', ctypes.get_last_error())

    @contextmanager
    def locked(self, timeout: float):
        if not self._wait(timeout, self._mutex):
            raise StreamLockTimeout('stream mutex timed out')
        try:
            with memoryview(self._buffer).cast('B') as slot:
                yield slot
        finally:
            self._api.ReleaseMutex(self._mutex)

    def wait(self, timeout: float) -> bool:
        return self._wait(timeout, self._ready)

    def check_running(self) -> None:
        self._wait(0)

    def notify(self) -> None:
        if self._buffer is None:
            raise StreamStopped('stream closed')
        self._api.SetEvent(self._ready)

    def stop(self) -> None:
        if self._buffer is not None:
            self._api.SetEvent(self._stop)

    def close(self) -> None:
        self._buffer = None
        self._resources.close()
