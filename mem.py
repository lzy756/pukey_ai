# -*- coding: utf-8 -*-
"""Read-only access to the game process memory through Win32 (ctypes only).

* attach: find the process by exe name, open it with query + read rights.
* typed reads: u8/u16/u32/i32/i64/f32/ptr, all raising MemError on failure.
* regions: committed readable blocks from VirtualQueryEx.
* scan: byte-pattern search (with wildcards) across committed private pages.
* FName: resolve_name / find_name_id over the name blocks found by locate.
"""
import ctypes
import os
import re
import struct
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_NAME = "PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe"

_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010
_TH32CS_SNAPPROCESS = 0x00000002
_TH32CS_SNAPMODULE = 0x00000008
_TH32CS_SNAPMODULE32 = 0x00000010
_MEM_COMMIT = 0x1000
_PAGE_NOACCESS = 0x01
_PAGE_GUARD = 0x100
_MEM_IMAGE = 0x1000000
_SCAN_CHUNK = 1 << 20
_INVALID_HANDLE = ctypes.c_void_p(-1).value

NAME_BLOCK_SIZE = 0x20000   # FNameEntryAllocator block, 2 MB page / 16


class MemError(Exception):
    """Any failure to read or interpret the game process memory."""


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("th32ModuleID", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("GlblcntUsage", wintypes.DWORD),
                ("ProccntUsage", wintypes.DWORD), ("modBaseAddr", ctypes.c_void_p),
                ("modBaseSize", wintypes.DWORD), ("hModule", wintypes.HMODULE),
                ("szModule", wintypes.WCHAR * 256),
                ("szExePath", wintypes.WCHAR * 260)]


class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD),
                ("PartitionId", wintypes.WORD),
                ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]


k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
k32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
k32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.OpenProcess.restype = wintypes.HANDLE
k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                              ctypes.POINTER(_MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.CloseHandle.argtypes = [wintypes.HANDLE]


def file_fingerprint(path):
    """Identity of a file on disk: size and modification time."""
    st = os.stat(path)
    return {"size": st.st_size, "mtime": int(st.st_mtime)}


def find_pid():
    """PID of the game process, or None when it is not running."""
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == _INVALID_HANDLE:
        raise MemError("CreateToolhelp32Snapshot failed: %d" % ctypes.get_last_error())
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile == PROCESS_NAME:
                return pe.th32ProcessID
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
        return None
    finally:
        k32.CloseHandle(snap)


class GameMemory:
    """Reader for one game process. Call attach() before any read."""

    def __init__(self):
        self.handle = None
        self.pid = None
        self.base = None
        self.exe_path = None
        self.name_blocks = []

    # -- lifecycle -------------------------------------------------------
    def attach(self, pid=None):
        """Open the game process read-only. Returns self, raises MemError."""
        self.detach()
        if pid is None:
            pid = find_pid()
            if pid is None:
                raise MemError("game process %s is not running" % PROCESS_NAME)
        handle = k32.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, pid)
        if not handle:
            raise MemError("OpenProcess(%d) failed: %d" % (pid, ctypes.get_last_error()))
        self.handle = handle
        self.pid = pid
        try:
            self._find_module(pid)
        except MemError:
            self.detach()
            raise
        return self

    def detach(self):
        if self.handle:
            k32.CloseHandle(self.handle)
        self.handle = None
        self.pid = None
        self.base = None
        self.image_size = 0
        self.exe_path = None
        self.name_blocks = []

    def _find_module(self, pid):
        """Locate the main module: base address and exe path on disk."""
        snap = k32.CreateToolhelp32Snapshot(
            _TH32CS_SNAPMODULE | _TH32CS_SNAPMODULE32, pid)
        if snap == _INVALID_HANDLE:
            raise MemError("CreateToolhelp32Snapshot(modules) failed: %d"
                           % ctypes.get_last_error())
        try:
            me = _MODULEENTRY32W()
            me.dwSize = ctypes.sizeof(me)
            ok = k32.Module32FirstW(snap, ctypes.byref(me))
            while ok:
                if me.szModule.lower() == PROCESS_NAME.lower():
                    self.base = me.modBaseAddr or None
                    self.image_size = me.modBaseSize
                    self.exe_path = me.szExePath or None
                    return
                ok = k32.Module32NextW(snap, ctypes.byref(me))
            raise MemError("main module not found in process %d" % pid)
        finally:
            k32.CloseHandle(snap)

    def module_fingerprint(self):
        """Exe size and modification time; identifies the game build."""
        if not self.exe_path:
            return None
        try:
            return file_fingerprint(self.exe_path)
        except OSError as exc:
            raise MemError("cannot stat %s: %s" % (self.exe_path, exc))

    # -- raw reads -------------------------------------------------------
    def read(self, addr, size):
        """size bytes at addr, or MemError when the range is not readable."""
        if not self.handle:
            raise MemError("not attached")
        if size <= 0:
            return b""
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        ok = k32.ReadProcessMemory(self.handle, addr, buf, size, ctypes.byref(got))
        if not ok or got.value != size:
            raise MemError("read 0x%x+%d failed: %d" % (addr, size, ctypes.get_last_error()))
        return buf.raw

    def _unpack(self, fmt, addr):
        return struct.unpack(fmt, self.read(addr, struct.calcsize(fmt)))[0]

    def u8(self, addr):
        return self._unpack("<B", addr)

    def u16(self, addr):
        return self._unpack("<H", addr)

    def u32(self, addr):
        return self._unpack("<I", addr)

    def i32(self, addr):
        return self._unpack("<i", addr)

    def i64(self, addr):
        return self._unpack("<q", addr)

    def f32(self, addr):
        return self._unpack("<f", addr)

    def ptr(self, addr):
        return self._unpack("<Q", addr)

    # -- regions ---------------------------------------------------------
    def _query(self):
        """Yield (addr, size, protect, type) for every committed region."""
        if not self.handle:
            raise MemError("not attached")
        mbi = _MEMORY_BASIC_INFORMATION()
        addr = 0
        max_addr = 1 << (ctypes.sizeof(ctypes.c_void_p) * 8)
        while addr < max_addr:
            got = k32.VirtualQueryEx(self.handle, addr, ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not got:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if size <= 0:
                break
            if mbi.State == _MEM_COMMIT and not mbi.Protect & (_PAGE_GUARD | _PAGE_NOACCESS):
                yield base, size, mbi.Protect, mbi.Type
            addr = base + size

    def regions(self):
        """[(addr, size)] of every committed readable region."""
        return [(a, s) for a, s, _p, _t in self._query()]

    def scan(self, pattern, mask=None, skip_images=True):
        """Yield addresses where the byte pattern occurs.

        mask: optional bytes of the pattern's length; 0x00 and ord('?') are
        wildcards. skip_images excludes MEM_IMAGE regions (exe/dll code).
        """
        pattern = bytes(pattern)
        if not pattern:
            raise ValueError("empty pattern")
        if mask is None:
            rx = re.compile(re.escape(pattern), re.DOTALL)
        else:
            mask = mask.encode("ascii") if isinstance(mask, str) else bytes(mask)
            if len(mask) != len(pattern):
                raise ValueError("mask length mismatch")
            parts = [b"." if m in (0x00, 0x3F) else re.escape(bytes([b]))
                     for m, b in zip(mask, pattern)]
            rx = re.compile(b"".join(parts), re.DOTALL)
        overlap = len(pattern) - 1
        for base, size, _prot, mtype in self._query():
            if skip_images and mtype == _MEM_IMAGE:
                continue
            pos = 0
            tail = b""          # unread-matched tail of the previous chunk
            tail_addr = base    # address of tail[0]
            while pos < size:
                want = min(_SCAN_CHUNK, size - pos)
                data, failed_pages = self._read_best_effort(base + pos, want)
                for m in rx.finditer(tail + data):
                    yield tail_addr + m.start()
                # Keep the last overlap bytes; drop them if their pages failed.
                hay = tail + data
                keep = hay[len(hay) - overlap:] if overlap else b""
                keep_addr = tail_addr + len(hay) - len(keep)
                for page in failed_pages:
                    if page < keep_addr + len(keep) and page + 0x1000 > keep_addr:
                        cut = page + 0x1000 - keep_addr
                        keep, keep_addr = keep[max(cut, 0):], max(keep_addr, page + 0x1000)
                tail, tail_addr = keep, keep_addr
                pos += want

    def _read_best_effort(self, addr, size):
        """Read a range; unreadable 4 KB pages come back as zeros.

        Returns (data, [page addresses that failed])."""
        try:
            return self.read(addr, size), []
        except MemError:
            pass
        data = b""
        failed = []
        page = addr & ~0xFFF
        end = addr + size
        while page < end:
            lo, hi = max(page, addr), min(page + 0x1000, end)
            try:
                data += self.read(lo, hi - lo)
            except MemError:
                data += b"\x00" * (hi - lo)
                failed.append(page)
            page += 0x1000
        return data, failed

    # -- FName -----------------------------------------------------------
    def _entry(self, base, size, pos):
        """(text, end) of the entry at base+pos, or (None, None) if malformed.

        end is where the entry's data stops (exclusive); the next entry starts
        at the next even address after it.  Header: length in characters is
        header >> 6, bit0 = wide chars; a zero length is free space."""
        if pos + 2 > size:
            return None, None
        header = self.u16(base + pos)
        start = pos + 2
        unit = 2 if header & 1 else 1
        codec = "utf-16-le" if unit == 2 else "ascii"
        length = header >> 6
        end = start + length * unit
        if length == 0 or end > size:
            return None, None
        try:
            raw = self.read(base + start, length * unit)
            return raw.decode(codec), end
        except (MemError, UnicodeDecodeError):
            return None, None
    @staticmethod
    def _entry_end(end):
        """Address where the entry following one whose data ends at `end` starts."""
        return (end + 1) & ~1

    def resolve_name(self, name_id):
        """Text of an FName entry id, or None when the id is not in a known block."""
        if not isinstance(name_id, int) or name_id < 0:
            return None
        block, off = name_id >> 16, (name_id & 0xFFFF) << 1
        if block >= len(self.name_blocks):
            return None
        base, size = self.name_blocks[block]
        if off + 2 > size:
            return None
        try:
            return self._entry(base, size, off)[0]
        except MemError:
            return None

    def find_name_id(self, text):
        """Entry id of the given name, or None. Reads each name block in one
        syscall instead of per-entry ReadProcessMemory calls."""
        if not text:
            return None
        for index, (base, size) in enumerate(self.name_blocks):
            data, _failed = self._read_best_effort(base, size)
            dlen = len(data)
            pos = 0
            while pos + 2 <= dlen:
                header = int.from_bytes(data[pos:pos + 2], "little")
                length = header >> 6
                if length == 0:
                    break
                unit = 2 if header & 1 else 1
                start = pos + 2
                end = start + length * unit
                if end > dlen:
                    break
                try:
                    entry = data[start:end].decode("utf-16-le" if unit == 2 else "ascii")
                except UnicodeDecodeError:
                    break
                if entry == text:
                    return (index << 16) | (pos >> 1)
                pos = self._entry_end(end)
        return None
