# -*- coding: utf-8 -*-
"""Runtime location of the name pool, UClass objects, properties and instances.

Design §4. No version offsets are hard-coded: every step self-validates, and a
failed check makes the step yield nothing (L0/L1 downstream).

locate() result:
    fingerprint   {size, mtime} | None        exe identity
    name_blocks   [[addr, size], ...]         sorted by address; index = FName block
    classes       {name: {addr, props}}       props: {prop: {offset, size}}
    instances     {name: [addr, ...]}
    phase_reader  None                       filled by slice B
"""
import json
import os
import re
import struct

from .mem import _MEM_IMAGE, NAME_BLOCK_SIZE, MemError

OFFSETS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "offsets.json")

ANCHOR_NAMES = ("CurrentCoins", "MainGameSubsystem", "BlueprintGeneratedClass")
META_CLASS_NAMES = ("Class", "BlueprintGeneratedClass", "WidgetBlueprintGeneratedClass")
BCS_PREFIX = "BCS_"
TARGET_CLASSES = ("MainGameSubsystem", "PlayerProgressSubsystem", "MainGameDirector",
                  "MainGamePlayerState", "MainGamePlayer",
                  # Blueprint gameplay classes, keyed by their full names.
                  "BCS_Board", "BCS_Glass", "BCS_Drink", "BCS_Drinker", "BCS_Bartender",
                  "BCS_GamePhaseSubsystem", "BCS_MainGameRule", "BCS_Trick")
DRINKER_SUBSTR = "DrinkerStatus"
MAX_PROPERTIES = 512
MAX_CANDIDATES = 256
MAX_INSTANCES = 64
# UObject layout (64-bit): vtable, ObjectFlags, InternalIndex (+8),
# ClassPrivate (+0x10), NamePrivate (+0x18), OuterPrivate.
# FField (FProperty): vtable, ClassPrivate (+8, owner UClass | flag bits),
# OwnerVariant (+0x10), NamePrivate (+0x18).
PTR_SIZE = 8
CLASS_PRIVATE = 0x10
NAME_PRIVATE = 0x18
FFIELD_NAME_PRIVATE = 0x18
FPROP_ELEMENT_SIZE = 0x2C
FPROP_OFFSET = 0x3C
SUPER_STRUCT = 0x40       # UStruct.SuperStruct
OUTER_PRIVATE = 0x20
MAX_PROPERTY_OFFSET = 0x10000


def _ptr(mem, addr):
    try:
        return mem.ptr(addr)
    except MemError:
        return None


def _read(mem, addr, size):
    try:
        return mem.read(addr, size)
    except MemError:
        return None
def entry_span(data, pos, size=None):
    """(text, end) of the name entry at `pos` of `data`, or (None, None).

    Header is a u16: length in characters is header >> 6, bit 0 = wide
    characters.  A header of 0 is free space.  `end` is the exclusive end
    of the entry data; the next entry starts at end rounded up to 2."""
    size = len(data) if size is None else size
    if pos + 2 > size:
        return None, None
    header = int.from_bytes(data[pos:pos + 2], "little")
    start = pos + 2
    if header & 1:
        unit, codec = 2, "utf-16-le"
    else:
        unit, codec = 1, "ascii"
    length = header >> 6
    if length == 0:
        return None, None
    end = start + length * unit
    if end > size:
        return None, None
    try:
        return data[start:end].decode(codec), end
    except UnicodeDecodeError:
        return None, None


def parse_name_block(data):
    """True when `data` is a run of well-formed name entries that either
    ends in free space (zero bytes) or is cut inside an entry, which happens
    when the pool block was committed up to a page boundary."""
    pos, size = 0, len(data)
    while pos + 2 <= size:
        text, end = entry_span(data, pos)
        if text is None:
            break
        pos = (end + 1) & ~1
    if pos == 0:
        return False
    if pos + 2 > size:
        # Entries ran right up to the end of the block.
        return True
    header = int.from_bytes(data[pos:pos + 2], "little")
    length = (header >> 6) * (2 if header & 1 else 1)
    if length and pos + 2 + length > size:
        return True
    return not any(data[pos:])


def name_entries(data):
    """[(offset, text)] for every complete entry of a name block."""
    out, pos, size = [], 0, len(data)
    while pos + 2 <= size:
        text, end = entry_span(data, pos)
        if text is None:
            break
        out.append((pos, text))
        pos = (end + 1) & ~1
    return out



# ------------------------------------------------------------ name blocks
def _is_name_block(mem, base):
    """True when the 128 KB block at `base` parses as name entries.

    The pool is committed page by page, so unreadable trailing pages read
    as free space."""
    if hasattr(mem, "_read_best_effort"):
        data, failed = mem._read_best_effort(base, NAME_BLOCK_SIZE)
        if failed and failed[0] == base:
            return False
    else:
        data = _read(mem, base, NAME_BLOCK_SIZE)
        if data is None:
            return False
    return parse_name_block(data)


MIN_POOL_BLOCKS = 8
NAME_BLOCK_ALIGN = 0x10000   # block addresses are 64 KB-aligned, blocks are 128 KB


def _is_block_slot(mem, addr):
    """True when the pointer at `addr` heads a parsable name block."""
    target = _ptr(mem, addr)
    return (target is not None and not target & (NAME_BLOCK_ALIGN - 1)
            and _plausible_addr(target) and _is_name_block(mem, target))


def _blocks_table_candidate(mem, addr, limit=1 << 16):
    """[[addr, size], ...] for a block table at `addr`, or [].

    Reads consecutive 64 KB-aligned pointers that each head a parsable name
    block, stopping at the first slot that does not.  Fewer than
    MIN_POOL_BLOCKS blocks is not the pool."""
    blocks = []
    for index in range(limit):
        if not _is_block_slot(mem, addr + index * PTR_SIZE):
            break
        target = _ptr(mem, addr + index * PTR_SIZE)
        blocks.append([target, NAME_BLOCK_SIZE])
    return blocks if len(blocks) >= MIN_POOL_BLOCKS else []


def find_name_blocks(mem, hint_rva=None):
    """The 128 KB name blocks of the live FName pool, in FName block order.

    UE allocates pool blocks one by one, so they are not adjacent in memory
    and an entry id's block index cannot be derived from the address.  The
    allocator's Blocks[] pointer array sits in the exe image (.data).  A
    name block that holds an anchor name is found by its bytes; the image
    slot holding that block's address is one entry of Blocks[], and the run
    of 64 KB-aligned pointers around it is the table.
    Returns [[addr, size], ...]; [] when nothing was found."""
    base_img = getattr(mem, "base", None)
    if hint_rva is not None and base_img:
        blocks = _blocks_table_candidate(mem, base_img + hint_rva)
        if blocks:
            mem.name_blocks = blocks
            if _anchors_match(mem, blocks):
                mem._name_table_rva = hint_rva
                return blocks
    known = set()
    for anchor in ANCHOR_NAMES:
        for hit in mem.scan(anchor.encode("ascii")):
            base = hit & ~(NAME_BLOCK_ALIGN - 1)
            if base not in known and _is_name_block(mem, base):
                known.add(base)
        if known:
            break
    if not known:
        return []
    heads = set()
    for block in known:
        pattern = block.to_bytes(PTR_SIZE, "little")
        for base, size, _p, mtype in mem._query():
            if mtype != _MEM_IMAGE:
                continue
            data, _failed = mem._read_best_effort(base, size)
            pos = data.find(pattern)
            while pos != -1:
                addr = base + pos
                if not addr & (PTR_SIZE - 1):
                    while _is_block_slot(mem, addr - PTR_SIZE):
                        addr -= PTR_SIZE
                    heads.add(addr)
                pos = data.find(pattern, pos + 1)
    for addr in sorted(heads):
        blocks = _blocks_table_candidate(mem, addr)
        if blocks:
            mem.name_blocks = blocks
            if _anchors_match(mem, blocks):
                lo, hi = _image_range(mem)
                if lo <= addr < hi:
                    mem._name_table_rva = addr - lo
                return blocks
    return []


def _anchors_match(mem, blocks):
    """True when every anchor name is an entry of one of the blocks."""
    texts = set()
    for base, size in blocks:
        data = _read(mem, base, size)
        if data:
            texts.update(text for _off, text in name_entries(data))
    return all(a in texts for a in ANCHOR_NAMES)
# -------------------------------------------------------------- name lookup
def _name_of(mem, obj, name_offset=NAME_PRIVATE):
    if obj is None:
        return None
    name_id = _ptr(mem, obj + name_offset)
    if name_id is None:
        return None
    return mem.resolve_name(name_id)


def _class_of(mem, obj, class_offset=CLASS_PRIVATE):
    if obj is None:
        return None
    return _ptr(mem, obj + class_offset)


def _plausible_addr(v):
    return 0x10000 < v < 0x7FFFFFFFFFFF


def _image_range(mem):
    """(lo, hi) addresses of the main module image, or (0, 0)."""
    base, size = getattr(mem, "base", None), getattr(mem, "image_size", 0)
    if not base or not size:
        return 0, 0
    return base, base + size


def uobject_slots(mem, check):
    """Addresses of 8-byte aligned UObjects for which check(obj, cls) is True.

    A UObject has a vtable inside the module image, a 32-bit
    InternalIndex at +8 and ClassPrivate at +0x10.  Uses C-speed bytes/regex
    pre-filtering on the upper bytes of the vtable so a 1-2 GB heap scans in
    ~1-2 seconds instead of ~40 seconds."""
    lo, hi = _image_range(mem)
    if not lo or hi <= lo:
        return []
    hi_lo, hi_hi = lo >> 32, (hi - 1) >> 32
    use_hi32 = hi_lo > 0 and (hi_hi - hi_lo) <= 4
    if use_hi32:
        rx = re.compile(
            b"|".join(re.escape(struct.pack("<I", v)) for v in range(hi_lo, hi_hi + 1)),
            re.DOTALL,
        )
    else:
        rx = None
    out = []
    for base, size, _p, mtype in mem._query():
        if mtype == _MEM_IMAGE or size > 1 << 28:
            continue
        data, _failed = mem._read_best_effort(base, size)
        dlen = len(data)
        if dlen < 24:
            continue
        if rx is not None:
            for m in rx.finditer(data):
                pos = m.start()
                if (pos & 7) != 4:
                    continue
                off = pos - 4
                if off + 24 > dlen:
                    continue
                vtable = int.from_bytes(data[off:off + PTR_SIZE], "little")
                if not lo <= vtable < hi:
                    continue
                index = int.from_bytes(data[off + 8:off + 12], "little")
                if index >= 1 << 24:
                    continue
                obj = base + off
                cls = int.from_bytes(data[off + CLASS_PRIVATE:off + CLASS_PRIVATE + PTR_SIZE], "little")
                if check(obj, cls):
                    out.append(obj)
        else:
            for off in range(0, dlen - PTR_SIZE * 2, PTR_SIZE):
                vtable = int.from_bytes(data[off:off + PTR_SIZE], "little")
                if not lo <= vtable < hi:
                    continue
                index = int.from_bytes(data[off + 8:off + 12], "little")
                if index >= 1 << 24:
                    continue
                obj = base + off
                cls = int.from_bytes(data[off + CLASS_PRIVATE:off + CLASS_PRIVATE + PTR_SIZE], "little")
                if check(obj, cls):
                    out.append(obj)
    return out


def _scan_by_ptrs(mem, ptrs, field_offset):
    """Yield (obj_addr, matched_ptr) for 8-byte aligned UObjects whose
    pointer at `field_offset` is in `ptrs` and whose vtable is in image."""
    lo, hi = _image_range(mem)
    if not lo or not ptrs:
        return
    ptr_set = set(ptrs)
    rx = re.compile(
        b"|".join(re.escape(struct.pack("<Q", p)) for p in ptr_set),
        re.DOTALL,
    )
    for base, size, _p, mtype in mem._query():
        if mtype == _MEM_IMAGE or size > 1 << 28:
            continue
        data, _failed = mem._read_best_effort(base, size)
        dlen = len(data)
        for m in rx.finditer(data):
            pos = m.start()
            off = pos - field_offset
            if off < 0 or (off & 7) != 0 or off + 24 > dlen:
                continue
            vtable = int.from_bytes(data[off:off + PTR_SIZE], "little")
            if not lo <= vtable < hi:
                continue
            index = int.from_bytes(data[off + 8:off + 12], "little")
            if index >= 1 << 24:
                continue
            matched = int.from_bytes(data[pos:pos + PTR_SIZE], "little")
            yield base + off, matched


def find_meta_classes(mem):
    """Addresses of the Class / BlueprintGeneratedClass UClass objects.

    The Class object is the one whose ClassPrivate points at itself; the
    BlueprintGeneratedClass object has Class as its own class."""
    out = set()
    for obj in uobject_slots(mem, lambda obj, cls: cls == obj and _name_of(mem, obj) in META_CLASS_NAMES):
        out.add(obj)
    if not out:
        return out
    for obj, _ in _scan_by_ptrs(mem, out, CLASS_PRIVATE):
        if _name_of(mem, obj) in META_CLASS_NAMES:
            out.add(obj)
    return out


def _wanted_class_names(mem, names):
    """Short names wanted, plus their BCS_ forms and every name that
    mentions DrinkerStatus."""
    wanted = set(names) | {BCS_PREFIX + n for n in names}
    for base, size in mem.name_blocks:
        data = _read(mem, base, size)
        if data:
            wanted.update(text for _off, text in name_entries(data) if DRINKER_SUBSTR in text)
    return wanted


def _short_class_name(name, names):
    """`names` entry for a class name: Blueprint classes carry a BCS_ prefix
    and state.py keys them by short name."""
    if name.startswith(BCS_PREFIX) and name[len(BCS_PREFIX):] in names:
        return name[len(BCS_PREFIX):]
    return name


def find_classes(mem, names=TARGET_CLASSES):
    """{class name: UClass addr} for the wanted classes.

    A UClass is an object whose ClassPrivate is the Class or
    BlueprintGeneratedClass object.  One C-speed scan over the heap keeps every
    object whose class is a meta class and whose name is wanted."""
    meta = find_meta_classes(mem)
    if not meta:
        return {}
    wanted = _wanted_class_names(mem, names)
    found = {}
    for obj, _ in _scan_by_ptrs(mem, meta, CLASS_PRIVATE):
        name = _name_of(mem, obj)
        if name in wanted:
            found.setdefault(_short_class_name(name, names), obj)
    return found



LIVE_OWNER_CLASSES = ("Level", "World", "GameInstance", "PersistentLevel")


def is_live_object(mem, obj, depth=6):
    """True when `obj` belongs to the running game rather than a template.

    Decided by the Outer chain: an object owned (directly or through its
    actor) by the running level, world or game instance is live.  Class
    default objects (Default__...), blueprint templates (owned by a
    Default__ object or a package) and native class objects (owned by
    something inside the module image) are not."""
    cur, seen = obj, set()
    while cur is not None and _plausible_addr(cur) and cur not in seen and len(seen) < depth:
        name = _name_of(mem, cur)
        if name and name.startswith("Default__"):
            return False
        outer = _ptr(mem, cur + OUTER_PRIVATE)
        if outer is None:
            return False
        if not _plausible_addr(outer):
            return False
        owner_class = _name_of(mem, _class_of(mem, outer))
        if owner_class in LIVE_OWNER_CLASSES:
            return True
        if name and name.startswith("/"):
            return False
        seen.add(cur)
        cur = outer
    return False


def _class_chain(mem, cls, cache, limit=16):
    """[cls, SuperStruct, SuperStruct's SuperStruct, ...] up to `limit`."""
    if cls in cache:
        return cache[cls]
    chain, seen, cur = [], set(), cls
    while cur is not None and _plausible_addr(cur) and cur not in seen and len(chain) < limit:
        chain.append(cur)
        seen.add(cur)
        cur = _ptr(mem, cur + SUPER_STRUCT)
    cache[cls] = chain
    return chain


def find_instances(mem, classes, limit=MAX_INSTANCES):
    """{class name: [live object addr, ...]} for every class in `classes`.

    One pass over the heap: an instance is an 8-byte aligned live object
    (vtable inside the module image) whose class is, or derives from, one of
    the wanted UClasses.  Class default objects, blueprint templates and
    the serialized class tables in the heap (same class pointers, no image
    vtable) are not instances.  A Blueprint actor such as BP_Board_C counts
    as an instance of its native base BCS_Board."""
    by_addr = {addr: name for name, addr in classes.items()}
    buckets = {name: [] for name in classes}
    cache = {}

    def wanted_base(cls):
        for base in _class_chain(mem, cls, cache):
            if base in by_addr:
                return base
        return None

    for obj in uobject_slots(mem, lambda obj, cls: wanted_base(cls) is not None
                             and is_live_object(mem, obj)):
        base = wanted_base(_class_of(mem, obj))
        bucket = buckets[by_addr[base]]
        if len(bucket) < limit:
            bucket.append(obj)
    return buckets


def _valid_prop_name(name):
    """Filter out FName misreads (wide garbage, 'None', or control chars)."""
    return (isinstance(name, str) and bool(name) and name != "None"
            and len(name) <= 128 and all(32 <= ord(c) < 127 for c in name))


def property_chain(mem, cls, limit=MAX_PROPERTIES):
    """[(name, offset, size)] for the FProperty objects owned by `cls`.

    UE 5.5 FField layout (x64): vtable, ClassPrivate (+8, the owner UClass
    with low flag bits set), OwnerVariant (+0x10), NamePrivate (+0x18);
    FProperty: ArrayDim (+0x28 u32), ElementSize (+0x2c u32),
    PropertyFlags (+0x30 u64), Offset_Internal (+0x3c u32).

    Owner pointers carry flag bits, so an exact scan runs for `cls | 1` and
    `cls` and every hit is checked by name: a hit at +8 with a resolvable
    name is an FProperty of the class."""
    out = []
    for owner in (cls | 1, cls):
        for hit in mem.scan(owner.to_bytes(PTR_SIZE, "little")):
            node = hit - 8
            name = _name_of(mem, node, FFIELD_NAME_PRIVATE)
            if not _valid_prop_name(name):
                # a hit that is not an FProperty: its +0x18 is not a valid name
                continue
            size = _u32(mem, node + FPROP_ELEMENT_SIZE)
            offset = _u32(mem, node + FPROP_OFFSET)
            if not size or offset >= MAX_PROPERTY_OFFSET:
                continue
            out.append((name, offset, size))
            if len(out) >= limit:
                return out
    return out


def _u32(mem, addr):
    try:
        return int.from_bytes(mem.read(addr, 4), "little")
    except MemError:
        return None

def build_offsets(result):
    """The part of a locate result that goes into offsets.json."""
    out = {
        "fingerprint": result["fingerprint"],
        "classes": {name: {"addr": c["addr"], "props": c["props"]}
                    for name, c in result["classes"].items()},
    }
    if result.get("name_table_rva") is not None:
        out["name_table_rva"] = result["name_table_rva"]
    return out


def save_offsets(result, path=None):
    path = path or OFFSETS_FILE
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(build_offsets(result), fh, indent=2, sort_keys=True)
    except OSError:
        pass


def load_offsets(mem, path=None):
    """Cached offsets whose fingerprint matches the running exe, else {}."""
    path = path or OFFSETS_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("fingerprint") != mem.module_fingerprint():
        return {}
    return data


def find_roles(mem, classes, instances):
    """{"player": addr, "fam": addr} of the two drinker status components.

    The main game subsystem names both drinker actors (Player, Bartender);
    each actor owns its status component (DrinkerStatus)."""
    try:
        sub = classes["MainGameSubsystem"]["props"]
        drinker = classes["BCS_Drinker"]["props"]["DrinkerStatus"]["offset"]
        mgs = instances["MainGameSubsystem"][0]
    except (KeyError, IndexError, TypeError):
        return {}
    roles = {}
    for role, prop in (("player", "Player"), ("fam", "Bartender")):
        actor = _ptr(mem, mgs + sub[prop]["offset"])
        status = _ptr(mem, actor + drinker) if _plausible_addr(actor) else None
        if _plausible_addr(status):
            roles[role] = status
    return roles


def _cached_classes_live(mem, cached_classes):
    """Quick O(1) sanity check: True if cached UClass heap addresses still
    resolve to their class names in the live process (same process run)."""
    checked = 0
    for name in ("MainGameSubsystem", "PlayerProgressSubsystem", "BCS_Board"):
        info = cached_classes.get(name)
        if not info:
            continue
        addr = info.get("addr")
        if not _plausible_addr(addr):
            continue
        cname = _class_name(mem, addr)
        if cname in (name, BCS_PREFIX + name):
            return True
        checked += 1
    # If none of the anchor classes were in cache (e.g. minimal unit test), let
    # caller fall through to instance check.
    return checked == 0


def _class_entry(mem, cls):
    props = {name: {"offset": off, "size": size}
             for name, off, size in property_chain(mem, cls) if name is not None}
    return {"addr": cls, "props": props}


def _refresh_classes(mem, classes):
    """Addresses change on restart. Reuse property offsets for the same build."""
    targets = find_classes(mem)
    for name, cls in targets.items():
        if name in classes:
            classes[name]["addr"] = cls
        else:
            classes[name] = _class_entry(mem, cls)
    return targets


def refresh_instances(mem, result):
    """Fast refresh (~1-2s) of level-scoped live instances, roles, glasses
    config, ability system and main game rule using existing UClass addresses.

    Safe to call when transitioning from lobby/bar into a roulette match or
    across round reloads without rescanning name blocks or property tables."""
    if not result or not result.get("classes"):
        return result
    wanted = _target_names(mem)
    targets = {name: c["addr"] for name, c in result["classes"].items()
               if name in wanted and _plausible_addr(c.get("addr"))}
    if not targets:
        return result
    result["instances"] = find_instances(mem, targets)
    return _populate_live_state(mem, result)


def _populate_live_state(mem, result):
    _add_live_classes(mem, result)
    result["glasses"] = find_glasses_config(mem, result)
    add_ability_system_classes(mem, result)
    add_skill_item_class(mem, result)
    add_main_game_rule_class(mem, result)
    result["roles"] = find_roles(mem, result["classes"], result["instances"])
    return result


def locate(mem):
    """Locate name blocks, classes, property offsets, live instances and roles.

    Name blocks and instances change between runs and are always located
    live.  The class table (class addresses and property offsets) depends
    only on the exe build and is cached in offsets.json by fingerprint."""
    try:
        fingerprint = mem.module_fingerprint()
    except MemError:
        fingerprint = None
    result = {"fingerprint": fingerprint, "name_blocks": [], "classes": {},
              "instances": {}, "phase_reader": None}
    cached = load_offsets(mem)
    hint_rva = cached.get("name_table_rva") if cached else None
    try:
        blocks = find_name_blocks(mem, hint_rva=hint_rva)
    except MemError:
        blocks = []
    if not blocks:
        return result
    mem.name_blocks = blocks
    result["name_blocks"] = [list(b) for b in blocks]
    if getattr(mem, "_name_table_rva", None) is not None:
        result["name_table_rva"] = mem._name_table_rva
    if cached:
        result["classes"] = {
            name: {"addr": c["addr"], "props": dict(c["props"])}
            for name, c in cached["classes"].items()
        }
        wanted = _target_names(mem)
        targets = {name: c["addr"] for name, c in result["classes"].items()
                   if name in wanted}
        if not _cached_classes_live(mem, result["classes"]):
            targets = _refresh_classes(mem, result["classes"]) or targets
        instances = find_instances(mem, targets)
        if not any(instances.values()):
            live_targets = _refresh_classes(mem, result["classes"])
            if live_targets:
                targets = live_targets
                instances = find_instances(mem, targets)
        result["instances"] = instances
    else:
        targets = _refresh_classes(mem, result["classes"])
        result["instances"] = find_instances(mem, targets)
    _populate_live_state(mem, result)
    save_offsets(result)
    return result


def add_ability_system_classes(mem, result):
    """Store the property tables of the ability system component's class and
    of its native base in the class table.

    The director owns a BCS_AbilitySystemComponent; the fields state.py
    needs (UserAbilityActivationInhibited, GameplayTagCountContainer) are
    declared on the base class AbilitySystemComponent."""
    try:
        director = result["instances"]["MainGameDirector"][0]
        asc = _ptr(mem, director + result["classes"]["MainGameDirector"]["props"]["AbilitySystem"]["offset"])
    except (KeyError, IndexError, TypeError):
        return
    cls = _ptr(mem, asc + CLASS_PRIVATE) if _plausible_addr(asc) else None
    seen = 0
    while _plausible_addr(cls) and seen < 4:
        name = _class_name(mem, cls)
        if name is None or name in result["classes"]:
            break
        props = {}
        for pname, off, size in property_chain(mem, cls):
            props[pname] = {"offset": off, "size": size}
        result["classes"][name] = {"addr": cls, "props": props}
        cls = _ptr(mem, cls + SUPER_STRUCT)
        seen += 1
    result["ability_system"] = asc

def _target_names(mem):
    """Names under which the wanted classes are stored in the class table:
    the short TARGET_CLASSES names plus the DrinkerStatus classes."""
    names = set(TARGET_CLASSES)
    for base, size in mem.name_blocks:
        data = _read(mem, base, size)
        if data:
            names.update(text for _off, text in name_entries(data) if DRINKER_SUBSTR in text)
    return names


def _cached_glasses_config(classes):
    """Fallback glasses config when all required classes/props are already in
    the cached class table (e.g. located during lobby or play_board before
    glasses are populated on the board)."""
    if ("BP_Board_C" in classes and "Glasses" in classes["BP_Board_C"].get("props", {})
            and "BCS_Glass" in classes and "DrinkData" in classes["BCS_Glass"].get("props", {})
            and "BCS_DrinkDataAsset" in classes
            and "Alcohol" in classes["BCS_DrinkDataAsset"].get("props", {})):
        return {
            "class": "BCS_Board",
            "board_class": "BP_Board_C",
            "prop": "Glasses",
            "glass_class": "BP_Glass_C",
            "drink_prop": "DrinkData",
            "drink_class": "BCS_DrinkDataAsset",
            "degree_prop": "Alcohol",
        }
    return None


def find_glasses_config(mem, result):
    """Where the glasses and their degrees live, or None.

    Follows board -> Glasses[0] -> DrinkData once to learn the live class
    names and records them with the property names state.py needs.  The
    drink data class is added to the class table on the way.  If the board
    has no glasses yet (e.g. lobby or play_board), falls back to the cached
    class table when all required classes are already known."""
    classes, instances = result["classes"], result["instances"]
    try:
        board = instances["BCS_Board"][0]
        board_class = _class_name(mem, _ptr(mem, board + CLASS_PRIVATE))
        gprop = classes[board_class]["props"]["Glasses"]
        drink_prop = classes["BCS_Glass"]["props"]["DrinkData"]["offset"]
    except (KeyError, IndexError, TypeError):
        return _cached_glasses_config(classes)
    # Glasses is a TArray: the property holds the buffer address, and the
    # buffer holds the glass pointers.
    try:
        buffer = _ptr(mem, board + gprop["offset"])
        if not _plausible_addr(buffer):
            return _cached_glasses_config(classes)
        first = _ptr(mem, buffer)
    except MemError:
        return _cached_glasses_config(classes)
    if not _plausible_addr(first):
        return _cached_glasses_config(classes)
    glass_class = _class_name(mem, _ptr(mem, first + CLASS_PRIVATE))
    drink = _ptr(mem, first + drink_prop)
    if not _plausible_addr(drink):
        return _cached_glasses_config(classes)
    drink_cls = _ptr(mem, drink + CLASS_PRIVATE)
    drink_class = _class_name(mem, drink_cls)
    if not board_class or not glass_class or not drink_class:
        return _cached_glasses_config(classes)
    if drink_class not in classes:
        props = {}
        for pname, off, size in property_chain(mem, drink_cls):
            if pname is not None:
                props[pname] = {"offset": off, "size": size}
        classes[drink_class] = {"addr": drink_cls, "props": props}
    return {"class": "BCS_Board", "board_class": board_class, "prop": "Glasses",
            "glass_class": glass_class, "drink_prop": "DrinkData",
            "drink_class": drink_class, "degree_prop": "Alcohol"}


def _class_name(mem, cls):
    """Name of the class object at `cls`, or None when it does not resolve.

    The name pool contains a literal entry named None; an object whose class
    pointer is stale reads as that name and must not become a class key."""
    if cls is None or not _plausible_addr(cls):
        return None
    name = _name_of(mem, cls)
    return name if isinstance(name, str) and name and name != "None" else None


def _add_live_classes(mem, result):
    """Add the property tables of the classes of the live instances.

    Live actors are usually Blueprint-generated subclasses (BP_Board_C) of
    the located native classes; their own properties (e.g. the board's
    Glasses array) exist only on the subclass.  The table is stored under
    the subclass name, so state.py can address it by name."""
    known = {c["addr"] for c in result["classes"].values()}
    for addresses in result["instances"].values():
        for obj in addresses[:1]:
            cls = _ptr(mem, obj + CLASS_PRIVATE)
            name = _class_name(mem, cls)
            if not name or cls in known or name in result["classes"]:
                continue
            result["classes"][name] = _class_entry(mem, cls)
            known.add(cls)


def add_skill_item_class(mem, result):
    """Store the property table of the skill item data asset class.

    PlayerProgressSubsystem.CurrentSkillItems holds BCS_SkillItemDataAsset
    objects; state.py reads their SkillItemID, so the class has to be in
    the table.  It is reached through the first held item."""
    try:
        sub = result["instances"]["PlayerProgressSubsystem"][0]
        prop = result["classes"]["PlayerProgressSubsystem"]["props"]["CurrentSkillItems"]["offset"]
    except (KeyError, IndexError, TypeError):
        return
    try:
        first = _ptr(mem, _ptr(mem, sub + prop))
    except MemError:
        return
    if not _plausible_addr(first):
        return
    cls = _ptr(mem, first + CLASS_PRIVATE)
    name = _class_name(mem, cls)
    if name is None or name in result["classes"]:
        return
    props = {}
    for pname, off, size in property_chain(mem, cls):
        props[pname] = {"offset": off, "size": size}
    result["classes"][name] = {"addr": cls, "props": props}


def add_main_game_rule_class(mem, result):
    """Store BCS_MainGameRuleDataAsset's property table and live pointer.

    MainGameSubsystem.MainGameRule holds DA_MainGameRule, which supplies
    FamRuleGaugeMax and other global match rules."""
    try:
        mgs = result["instances"]["MainGameSubsystem"][0]
        off = result["classes"]["MainGameSubsystem"]["props"]["MainGameRule"]["offset"]
    except (KeyError, IndexError, TypeError):
        return
    rule = _ptr(mem, mgs + off)
    if not _plausible_addr(rule):
        return
    result["main_game_rule"] = rule
    cls = _ptr(mem, rule + CLASS_PRIVATE)
    name = _class_name(mem, cls)
    if name is None or name in result["classes"]:
        return
    props = {}
    for pname, poff, psize in property_chain(mem, cls):
        props[pname] = {"offset": poff, "size": psize}
    result["classes"][name] = {"addr": cls, "props": props}
