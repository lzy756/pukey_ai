# -*- coding: utf-8 -*-
import json
import os
import shutil
import struct
import tempfile
import unittest

from pukey_ai import locate as L
from pukey_ai.mem import GameMemory

IMAGE_BASE = 0x7FF00000
VTABLE = IMAGE_BASE + 0x1000
BLOCKS_TABLE = IMAGE_BASE + 0x2000
META = 0x1000000
BPGC = 0x1000100
CLS = 0x1003000
INST = 0x2000000
INST2 = 0x2001000


class FakeMem(GameMemory):
    """Sparse address space: an image region holding the pool block table
    and private regions holding the name blocks, classes and instances."""

    def __init__(self):
        super().__init__()
        self.pages = {}
        self.base = IMAGE_BASE
        self.image_size = 0x10000

    def read(self, addr, size):
        return bytes(self.pages.get(addr + i, 0) for i in range(size))

    def _read_best_effort(self, addr, size):
        return self.read(addr, size), []

    def regions(self):
        return [(b, 0x1000) for b in sorted({a & ~0xFFF for a in self.pages})]

    def _query(self):
        for base, size in self.regions():
            in_image = IMAGE_BASE <= base < IMAGE_BASE + 0x10000
            yield base, size, 0x04, (0x1000000 if in_image else 0x20000)

    def scan(self, pattern, mask=None, skip_images=True):
        return GameMemory.scan(self, pattern, mask, skip_images)

    def module_fingerprint(self):
        return {"size": 1, "mtime": 2}


def put(pages, addr, data):
    for i, b in enumerate(data):
        pages[addr + i] = b


def entry(text):
    raw = text.encode("ascii")
    return (len(raw) << 6).to_bytes(2, "little") + raw


def add_block(m, base, texts, start=0, block_index=0):
    """Lay `texts` in a name block from `start`; returns {text: entry_id}.
    `block_index` is the entry id's block number for this block."""
    pos, ids = start, {}
    for t in texts:
        b = entry(t)
        put(m.pages, base + pos, b)
        ids[t] = (block_index << 16) | (pos >> 1)
        pos = (pos + len(b) + 1) & ~1
    return ids


def ptr(v):
    return struct.pack("<Q", v)


def add_obj(m, addr, cls, name_id):
    put(m.pages, addr, ptr(VTABLE))
    put(m.pages, addr + L.CLASS_PRIVATE, ptr(cls))
    put(m.pages, addr + L.NAME_PRIVATE, ptr(name_id))


def build_world():
    m = FakeMem()
    texts = ["Class", "BlueprintGeneratedClass", "MainGameSubsystem", "BCS_MainGameSubsystem", "CurrentCoins",
             "bIsGamePhase", "DrinkerStatusComponent", "Level", "Default__BCS_MainGameSubsystem"]
    ids = add_block(m, 0x200000, texts)
    # The allocator's block table in the image: block 0 is the name block,
    # the other blocks sit at unrelated addresses.
    put(m.pages, BLOCKS_TABLE, ptr(0x200000))
    for i in range(1, L.MIN_POOL_BLOCKS):
        filler_base = 0x300000 + (i - 1) * 0x70000
        put(m.pages, BLOCKS_TABLE + i * 8, ptr(filler_base))
        add_block(m, filler_base, ["Filler%d" % i])
    put(m.pages, BLOCKS_TABLE + L.MIN_POOL_BLOCKS * 8, ptr(0))
    # Class is its own class; BlueprintGeneratedClass and every generated
    # class have Class as their class, as in the live process.
    add_obj(m, META, META, ids["Class"])
    add_obj(m, BPGC, META, ids["BlueprintGeneratedClass"])
    add_obj(m, CLS, META, ids["BCS_MainGameSubsystem"])
    # Two FProperty objects owned by CLS (ClassPrivate = owner | 1,
    # NamePrivate at +0x18, ElementSize at +0x2c, Offset_Internal at +0x3c).
    for i, (pname, offset, size) in enumerate((("CurrentCoins", 0x2C, 4), ("bIsGamePhase", 0x30, 1))):
        node = CLS + 0x100 * (i + 1)
        put(m.pages, node, ptr(VTABLE))
        put(m.pages, node + 8, ptr(CLS | 1))
        put(m.pages, node + L.FFIELD_NAME_PRIVATE, ptr(ids[pname]))
        put(m.pages, node + L.FPROP_ELEMENT_SIZE, struct.pack("<I", size))
        put(m.pages, node + L.FPROP_OFFSET, struct.pack("<I", offset))
    put(m.pages, CLS + 8, struct.pack("<I", 7))           # InternalIndex
    # A level object: live instances are owned by it, class default objects
    # are named Default__... and must not count as instances.
    LEVEL_CLS = 0x1004000
    LEVEL = 0x1005000
    add_obj(m, LEVEL_CLS, META, ids["Level"])
    add_obj(m, LEVEL, LEVEL_CLS, ids["Level"])
    CDO = 0x2002000
    add_obj(m, CDO, CLS, ids["Default__BCS_MainGameSubsystem"])
    for inst in (INST, INST2):
        add_obj(m, inst, CLS, ids["BCS_MainGameSubsystem"])
        put(m.pages, inst + L.OUTER_PRIVATE, ptr(LEVEL))
        put(m.pages, inst + 8, struct.pack("<I", 9))
    return m, ids, CLS, INST, INST2, LEVEL, CDO




class NameBlockTests(unittest.TestCase):
    def test_valid_block(self):
        m = FakeMem()
        add_block(m, 0x200000, ["Class", "CurrentCoins"])
        self.assertTrue(L.parse_name_block(m.read(0x200000, 0x10000)))

    def test_full_block(self):
        # Entries that end exactly at the block end are a valid block:
        # 8192 six-character entries take 8 bytes each and fill 64 KB.
        data = entry("Abcdef") * 8192
        self.assertTrue(L.parse_name_block(data))

    def test_invalid_block(self):
        m = FakeMem()
        add_block(m, 0x200000, ["Class", "CurrentCoins"])
        # Last header claims more characters than the block holds.
        put(m.pages, 0x200000 + 0x10000 - 2, b"\xff\xff")
        self.assertFalse(L.parse_name_block(m.read(0x200000, 0x10000)))


class LocateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig_path = L.OFFSETS_FILE
        L.OFFSETS_FILE = os.path.join(self.tmp, "offsets.json")
        self.m, self.ids, self.CLS, self.INST, self.INST2, self.LEVEL, self.CDO = build_world()
        self.m.name_blocks = [[0x200000, 0x20000]]

    def tearDown(self):
        L.OFFSETS_FILE = self.orig_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_name_blocks(self):
        # Blocks come back in block-table order, not address order.
        blocks = L.find_name_blocks(self.m)
        self.assertEqual([b[0] for b in blocks],
                         [0x200000] + [0x300000 + i * 0x70000 for i in range(L.MIN_POOL_BLOCKS - 1)])
        self.assertTrue(all(b[1] == L.NAME_BLOCK_SIZE for b in blocks))

    def test_resolve_through_table(self):
        L.find_name_blocks(self.m)
        # Filler5 lives in block 5 at offset 0.
        self.assertEqual(self.m.resolve_name(5 << 16), "Filler5")

    def test_meta_classes(self):
        self.assertEqual(L.find_meta_classes(self.m), {META, BPGC})

    def test_find_classes(self):
        self.assertEqual(L.find_classes(self.m), {"MainGameSubsystem": CLS})

    def test_property_chain(self):
        nodes = L.property_chain(self.m, self.CLS)
        self.assertEqual([(n, o, s) for n, o, s in nodes], [("CurrentCoins", 0x2C, 4),
                                                           ("bIsGamePhase", 0x30, 1)])

    def test_locate_end_to_end(self):
        r = L.locate(self.m)
        self.assertEqual(len(r["name_blocks"]), L.MIN_POOL_BLOCKS)
        info = r["classes"]["MainGameSubsystem"]
        self.assertEqual(info["addr"], self.CLS)
        self.assertEqual(info["props"]["CurrentCoins"], {"offset": 0x2C, "size": 4})
        self.assertEqual(info["props"]["bIsGamePhase"], {"offset": 0x30, "size": 1})
        self.assertEqual(sorted(r["instances"]["MainGameSubsystem"]),
                         sorted([self.INST, self.INST2]))
        self.assertNotIn(self.CDO, r["instances"]["MainGameSubsystem"])
        self.assertEqual(r["fingerprint"], {"size": 1, "mtime": 2})
        self.assertTrue(os.path.exists(L.OFFSETS_FILE))

    def test_locate_without_table_yields_nothing(self):
        # No block table in the image: L0, nothing is located.
        for i in range(L.MIN_POOL_BLOCKS + 1):
            for k in range(8):
                self.m.pages.pop(BLOCKS_TABLE + i * 8 + k, None)
        self.assertEqual(L.locate(self.m)["classes"], {})

    def test_locate_writes_cache(self):
        L.locate(self.m)
        with open(L.OFFSETS_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["fingerprint"], {"size": 1, "mtime": 2})
        self.assertEqual(on_disk["classes"]["MainGameSubsystem"]["addr"], self.CLS)

    def test_locate_uses_cached_class_table(self):
        first = L.locate(self.m)
        # A second locate must not rescan classes: wipe the class objects,
        # the cached table still gives the same addresses.
        for addr in (self.CLS,):
            for k in range(0x300):
                self.m.pages.pop(addr + k, None)
        second = L.locate(self.m)
        self.assertEqual(second["classes"], first["classes"])
        self.assertEqual(sorted(second["instances"]["MainGameSubsystem"]),
                         sorted([self.INST, self.INST2]))

    def test_find_roles_through_subsystem(self):
        # MainGameSubsystem.Player / .Bartender -> actor -> DrinkerStatus.
        more = add_block(self.m, 0x200000, ["Player", "Bartender", "DrinkerStatus"], start=0x1000)
        classes = {"MainGameSubsystem": {"props": {
            "Player": {"offset": 0xB0, "size": 8}, "Bartender": {"offset": 0xB8, "size": 8}}},
            "BCS_Drinker": {"props": {"DrinkerStatus": {"offset": 0x340, "size": 8}}}}
        player, fam, status = 0x2101000, 0x2102000, {"player": 0x2103000, "fam": 0x2104000}
        put(self.m.pages, self.INST + 0xB0, ptr(player))
        put(self.m.pages, self.INST + 0xB8, ptr(fam))
        put(self.m.pages, player + 0x340, ptr(status["player"]))
        put(self.m.pages, fam + 0x340, ptr(status["fam"]))
        self.assertEqual(L.find_roles(self.m, classes, {"MainGameSubsystem": [self.INST]}), status)
        # no live subsystem -> no roles
        self.assertEqual(L.find_roles(self.m, classes, {"MainGameSubsystem": []}), {})


class OffsetFileTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.json")
            L.save_offsets({"fingerprint": {"size": 1, "mtime": 2}, "classes": {
                "C": {"addr": 5, "props": {"p": {"offset": 4, "size": 4}}}}},
                           path=path)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as fh:
                on_disk = json.load(fh)
            self.assertEqual(on_disk["classes"]["C"]["props"]["p"]["offset"], 4)
            m = FakeMem()
            self.assertEqual(L.load_offsets(m, path)["classes"]["C"]["addr"], 5)
            # mismatching fingerprint -> empty cache
            on_disk["fingerprint"] = {"size": 9, "mtime": 9}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(on_disk, fh)
            self.assertEqual(L.load_offsets(m, path), {})


class ObjectChainTests(unittest.TestCase):
    """A half-read object chain must answer None/False, never raise."""

    def test_name_and_class_of_none(self):
        mem = FakeMem()
        self.assertIsNone(L._name_of(mem, None))
        self.assertIsNone(L._class_of(mem, None))

    def test_live_object_with_unreadable_outer_class(self):
        obj, outer = 0x2000000, 0x2001000
        mem = FakeMem()
        put(mem.pages, obj + L.NAME_PRIVATE, ptr(1))    # name id 1: resolves to None
        put(mem.pages, obj + L.OUTER_PRIVATE, ptr(outer))
        put(mem.pages, outer + L.CLASS_PRIVATE, ptr(0))  # outer class unreadable
        self.assertFalse(L.is_live_object(mem, obj))


if __name__ == "__main__":
    unittest.main()
