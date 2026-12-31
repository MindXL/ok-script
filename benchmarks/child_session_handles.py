"""Handle type counts for the isolated Windows x64 benchmark Agent."""

import ctypes as ct
import os
import struct
from collections import Counter
from functools import lru_cache

import win32api
import win32con


def _query(function, handle, info):
    size = ct.c_ulong()
    capacity = 65536
    while True:
        buffer = ct.create_string_buffer(capacity)
        status = function(ct.c_void_p(handle), info, buffer, capacity, ct.byref(size))
        if not status:
            return buffer, size.value
        if size.value <= capacity:
            raise ct.WinError(ct.windll.ntdll.RtlNtStatusToDosError(status))
        capacity = size.value * 2


@lru_cache(maxsize=1)
def _type_names():
    # ObjectTypesInformation on x64. Type indices can change across boots.
    if ct.sizeof(ct.c_void_p) != 8:
        raise RuntimeError('handle diagnostics require 64-bit Windows')
    data, size = _query(ct.windll.ntdll.NtQueryObject, None, 3)
    names = {}
    offset = 8
    for _ in range(struct.unpack_from('I', data)[0]):
        length, capacity, address = struct.unpack_from('HH4xQ', data, offset)
        start = address - ct.addressof(data)
        if not (offset + 104 <= start <= start + length <= size and length <= capacity):
            raise ValueError('unexpected OBJECT_TYPE_INFORMATION layout')
        names[data[offset + 90][0]] = data[start:start + length].decode('utf-16-le')
        offset = (offset + 104 + capacity + 7) & ~7
    return names


def handle_table(pid):
    # ProcessHandleInformation only needs query access. Nothing is duplicated
    # into the sampler and no object names or application data are requested.
    names = _type_names()
    if pid == os.getpid():
        data, size = _query(ct.windll.ntdll.NtQueryInformationProcess, -1, 51)
    else:
        process = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION, False, pid)
        try:
            data, size = _query(ct.windll.ntdll.NtQueryInformationProcess, int(process), 51)
        finally:
            process.Close()
    count, = struct.unpack_from('Q', data)
    entry = struct.Struct('QQQIIII')
    if size != 16 + count * entry.size:
        raise ValueError('unexpected PROCESS_HANDLE_SNAPSHOT_INFORMATION layout')
    return {value: (names[kind], access) for value, _, _, access, kind, _, _ in
            entry.iter_unpack(data[16:size])}


def census(pid):
    return dict(Counter(kind for kind, _ in handle_table(pid).values()))
