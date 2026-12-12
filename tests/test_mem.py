# -*- coding: utf-8 -*-
import struct
import unittest

from pukey_ai import mem
from pukey_ai.mem import GameMemory, MemError


def entry(text, wide=False):
    """Encode one name entry: u16 header + characters."""
    enc = "utf-16-le" if wide else "ascii"
    raw = text.encode(enc)
    length = len(raw) // (2 if wide else 1)
    return ((length << 6) | int(wide)).to_bytes(2, "little") + raw


class FakeMem(GameMemory):
    """GameMemory with the Win32 layer replaced by a sparse address space."""

    def __init__(self):
        super().__init__()
        self.pages = {}
        self.fail = set()

    def read(self, addr, size):
        if size <= 0:
            return b""
        out = bytearray()
        for i in range(size):
            a = addr + i
            if a in self.fail:
                raise MemError("unreadable 0x%x" % a)
            out.append(self.pages.get(a, 0))
        return bytes(out)

    def regions(self):
        bases = sorted({a & ~0xFFF for a in self.pages})
        return [(b, 0x1000) for b in bases]

    def _query(self):
        # Regions are merged: a 4 KB page granularity would hide patterns
        # that straddle a boundary.
        bases = sorted({a & ~0xFFF for a in self.pages})
        merged = []
        for b in bases:
            if merged and merged[-1][0] + merged[-1][1] == b:
                merged[-1][1] += 0x1000
            else:
                merged.append([b, 0x1000])
        for base, size in merged:
            yield base, size, 0x04, 0x20000

    def scan(self, pattern, mask=None, skip_images=True):
        return GameMemory.scan(self, pattern, mask, skip_images)


def put(pages, addr, data):
    for i, b in enumerate(data):
        pages[addr + i] = b


def name_block(base, texts):
    """Pages of one 64 KB name block holding `texts` (padded by a filler entry)."""
    pages = {}
    pos = 0
    for t in texts:
        b = entry(t)
        put(pages, base + pos, b)
        pos = (pos + len(b) + 1) & ~1
    # Filler entries (<= 0x3FF characters each) fill the rest of the block.
    while mem.NAME_BLOCK_SIZE - pos > 2:
        n = min(mem.NAME_BLOCK_SIZE - pos - 2, 0x3FF)
        put(pages, base + pos, (n << 6).to_bytes(2, "little") + b"\x00" * n)
        pos += n + 2
    if pos < mem.NAME_BLOCK_SIZE:
        put(pages, base + pos, b"\x00\x00")
    return pages


class TypedReadTests(unittest.TestCase):
    def setUp(self):
        self.m = FakeMem()
        put(self.m.pages, 0x1000, b"\x01\x02\x03\x04\x05\x06\x07\x08")
        put(self.m.pages, 0x2000, struct.pack("<fiq", 1.5, -3, -2 ** 40))
        self.m.fail = {0x3000}

    def test_integers(self):
        self.assertEqual(self.m.u8(0x1000), 1)
        self.assertEqual(self.m.u16(0x1000), 0x0201)
        self.assertEqual(self.m.u32(0x1000), 0x04030201)
        self.assertEqual(self.m.ptr(0x1000), 0x0807060504030201)

    def test_signed_and_float(self):
        self.assertEqual(self.m.f32(0x2000), 1.5)
        self.assertEqual(self.m.i32(0x2004), -3)
        self.assertEqual(self.m.i64(0x2008), -2 ** 40)

    def test_read_failure_raises(self):
        with self.assertRaises(MemError):
            self.m.u32(0x3000)
        with self.assertRaises(MemError):
            self.m.read(0x3000, 4)


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.m = FakeMem()
        self.m.pages = name_block(0x200000, ["CurrentCoins", "MainGameSubsystem"])
        put(self.m.pages, 0x400000, b"zzCurrentCoinszz")

    def test_scan_finds_all(self):
        hits = list(self.m.scan(b"CurrentCoins"))
        self.assertEqual(len(hits), 2)
        self.assertIn(0x400002, hits)

    def test_scan_mask(self):
        # id bytes: 0x34 0x12 followed by anything, then 0x99
        put(self.m.pages, 0x500000, b"\x34\x12\xde\xad\x99")
        hits = list(self.m.scan(b"\x34\x12\x00\x00\x99", b"xx??x"))
        self.assertIn(0x500000, hits)

        class _NoImages(FakeMem):
            def _query(self):
                yield 0x600000, 0x1000, 0x04, mem._MEM_IMAGE

        ni = _NoImages()
        self.assertEqual(list(ni.scan(b"A")), [])

    def test_scan_skips_unreadable_pages(self):
        put(self.m.pages, 0x700000, b"needle")
        self.m.fail = {0x700003}
        self.assertEqual(list(self.m.scan(b"needle")), [])

    def test_scan_across_chunk_boundary(self):
        # Pattern straddling the 1 MB chunk boundary is still found.
        base = 0x800000
        edge = base + mem._SCAN_CHUNK
        for i in range(-0x1000, 0x2000, 0x1000):
            self.m.pages.setdefault(edge + i, 0)
        put(self.m.pages, edge - 3, b"abcd")
        self.assertIn(edge - 3, list(self.m.scan(b"abcd")))


class NameTests(unittest.TestCase):
    def setUp(self):
        self.m = FakeMem()
        self.m.pages = name_block(0x200000, ["Alpha", "CurrentCoins"])
        self.m.pages.update(name_block(0x300000, ["Class"]))
        self.m.name_blocks = [[0x200000, mem.NAME_BLOCK_SIZE],
                             [0x300000, mem.NAME_BLOCK_SIZE]]

    def test_roundtrip(self):
        for text in ("Alpha", "CurrentCoins", "Class"):
            nid = self.m.find_name_id(text)
            self.assertIsNotNone(nid)
            self.assertEqual(self.m.resolve_name(nid), text)

    def test_block_index_in_id(self):
        self.assertEqual(self.m.find_name_id("Class") >> 16, 1)

    def test_missing(self):
        self.assertIsNone(self.m.find_name_id("Nope"))
        self.assertIsNone(self.m.resolve_name(7 << 16))
        self.assertIsNone(self.m.resolve_name(0xFF << 16 | 0xFFFF))


class FindPidTests(unittest.TestCase):
    def test_not_running_returns_none(self):
        # The game is not expected to run during tests; a real find must not
        # raise either way.
        self.assertIn(type(mem.find_pid()), (type(None), int))


class AttachTests(unittest.TestCase):
    @unittest.skipIf(mem.find_pid() is not None, "game is running")
    def test_attach_without_game(self):
        gm = GameMemory()
        with self.assertRaises(MemError):
            gm.attach()
        self.assertIsNone(gm.handle)

if __name__ == "__main__":
    unittest.main()
