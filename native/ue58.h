#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <algorithm>
#include <array>
#include <bit>
#include <cstddef>
#include <cstring>
#include <limits>
#include <map>
#include <optional>
#include <unordered_map>
#include <unordered_set>
#include <utility>

#include "json_mini.h"

namespace ue58 {

using mini::Json;
using Addr = uintptr_t;
using ProcessEvent = void (*)(Addr, Addr, void*);
static_assert(sizeof(Addr) == 8);

inline constexpr Addr names_rva = 0x884fb10;
inline constexpr Addr objects_rva = 0x891db00;
inline constexpr Addr pe_rva = 0x14cf1c0;
inline constexpr std::array<uint8_t, 19> pe_prologue{
    0x40, 0x55, 0x56, 0x57, 0x41, 0x54, 0x41, 0x55, 0x41, 0x56,
    0x41, 0x57, 0x48, 0x81, 0xec, 0x00, 0x01, 0x00, 0x00
};

inline Addr image = 0;
inline bool reflection_ready = false;
inline DWORD game_thread = 0;
inline bool on_gt() { return game_thread && GetCurrentThreadId() == game_thread; }

inline bool plausible_ptr(Addr address) {
    return address >= 0x10000 && address < 0x7FFFFFFFFFFFull && (address & 7) == 0;
}
inline bool read_memory(Addr address, void* dest, size_t bytes) {
    SIZE_T got = 0;
    return bytes == 0 || (address >= 0x10000 && address <= UINTPTR_MAX - bytes &&
        ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<const void*>(address),
                          dest, bytes, &got) && got == bytes);
}
inline bool safe_read(Addr address, void* dest, size_t bytes) {
    return on_gt() && read_memory(address, dest, bytes);
}
inline bool fast_read(Addr address, void* dest, size_t bytes, size_t alignment) {
    constexpr Addr max_user_address = 0x7FFFFFFFFFFF;
    if (bytes == 0) return true;
    if (!reflection_ready || !on_gt() || address < 0x10000 ||
        address > max_user_address || bytes - 1 > max_user_address - address ||
        address % alignment) return false;
    std::memcpy(dest, reinterpret_cast<const void*>(address), bytes);
    return true;
}
inline bool read_bytes(Addr address, void* dest, size_t bytes, size_t alignment = 1) {
    return fast_read(address, dest, bytes, alignment) || safe_read(address, dest, bytes);
}
template<class T> std::optional<T> read(Addr address) {
    static_assert(std::is_trivially_copyable_v<T>);
    T out{};
    if (!read_bytes(address, &out, sizeof(out), alignof(T))) return {};
    return out;
}
template<class T> T at(Addr address) { return read<T>(address).value_or(T{}); }

inline std::string hex(Addr n) {
    char buf[2 * sizeof(n)];
    auto [end, ec] = std::to_chars(buf, buf + sizeof(buf), n, 16);
    return ec == std::errc{} ? "0x" + std::string(buf, end) : std::string{};
}
inline Addr parse_ptr(const Json& j) {
    std::string_view text = j.str();
    if (!text.starts_with("0x")) return 0;
    text.remove_prefix(2);
    Addr p{};
    auto [end, ec] = std::from_chars(text.data(), text.data() + text.size(), p, 16);
    return ec == std::errc{} && end == text.data() + text.size() ? p : 0;
}
inline std::string utf8(std::wstring_view text) {
    if (text.empty()) return {};
    const auto n = static_cast<int>(text.size());
    const int bytes = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, text.data(), n,
                                          nullptr, 0, nullptr, nullptr);
    if (!bytes) return {};
    std::string result(bytes, '\0');
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, text.data(), n,
                             result.data(), bytes, nullptr, nullptr)) return {};
    return result;
}

struct Name { uint32_t index{}, number{}; };
inline std::string name(Name id) {
    const auto block = at<Addr>(image + names_rva + sizeof(Addr) * (id.index >> 16));
    const auto offset = (id.index & 0xffffu) * 2u;
    const auto entry = block + offset;
    if (!block || (block & 0xffffu)) return {};
    const auto head = at<uint16_t>(entry);
    const unsigned len = head >> 6;
    const bool wide = head & 1;
    if (!len || offset + 2u + len * (wide ? 2u : 1u) > 0x20000) return {};
    std::string out;
    if (wide) {
        std::wstring text(len, L'\0');
        if (read_bytes(entry + 2, text.data(), len * sizeof(wchar_t))) out = utf8(text);
    } else {
        out.resize(len);
        if (!read_bytes(entry + 2, out.data(), len)) return {};
    }
    if (out.find('\0') != std::string::npos) return {};
    if (!out.empty() && id.number) out += "_" + std::to_string(id.number - 1);
    return out;
}

struct Object {
    Addr vtable;
    uint32_t flags;
    int32_t index;
    Addr klass;
    Name id;
    Addr outer;
};
struct Item { int32_t cluster, flags; Addr object; int32_t serial; };
struct ObjectArray { Addr chunks; int32_t count, capacity, used_chunks, max_chunks; };
static_assert(sizeof(Object) == 0x28 && offsetof(Object, outer) == 0x20);
static_assert(sizeof(Item) == 0x18 && offsetof(Item, serial) == 0x10);
static_assert(sizeof(ObjectArray) == 0x18);
inline constexpr int chunk_size = 65536;
inline constexpr uint32_t default_object = 0x10;
inline constexpr uint32_t archetype = 0x20;
inline constexpr uint32_t destroyed = 0x00018000;
inline constexpr uint32_t uninitialized_obj = 0x00001600; // RF_NeedInitialization | RF_NeedLoad | RF_NeedPostLoad
inline constexpr uint32_t dead_item = 0x30200000;         // Unreachable/Garbage (UE 5.8 0x02000000 is live!)

inline ObjectArray object_array() {
    const auto a = at<ObjectArray>(image + objects_rva);
    if (!a.chunks || a.count <= 0 || a.capacity < a.count || a.capacity > 0x2000000 ||
        a.max_chunks < a.used_chunks || a.max_chunks > 512 ||
        a.used_chunks < (a.count + chunk_size - 1) / chunk_size ||
        a.capacity > a.max_chunks * chunk_size) return {};
    return a;
}
inline Item item_at(const ObjectArray& a, int index) {
    if (index < 0 || index >= a.count) return {};
    const auto chunk = at<Addr>(a.chunks + sizeof(Addr) * (index / chunk_size));
    return chunk ? at<Item>(chunk + sizeof(Item) * (index % chunk_size)) : Item{};
}
inline std::optional<Object> object(Addr p) {
    const auto obj = read<Object>(p);
    if (!obj || !obj->vtable || !obj->klass || (obj->flags & destroyed)) return {};
    const auto item = item_at(object_array(), obj->index);
    if (item.object != p || (static_cast<uint32_t>(item.flags) & dead_item)) return {};
    return obj;
}
inline std::string object_name(Addr p) {
    const auto obj = object(p);
    return obj ? name(obj->id) : std::string{};
}
inline std::string class_name(Addr p) {
    const auto obj = object(p);
    return obj ? object_name(obj->klass) : std::string{};
}
inline bool walk_superclasses(Addr klass, Addr base) {
    if (!base) return false;
    for (int depth = 0; klass && depth < 64; ++depth) {
        if (klass == base) return true;
        const auto next = read<Addr>(klass + 0x40);
        if (!next || *next == klass) break;
        klass = *next;
    }
    return false;
}
inline std::unordered_map<Addr, std::unordered_map<Addr, bool>> ancestry_cache;
inline bool is_a(Addr klass, Addr base) {
    if (!klass || !base || !on_gt()) return false;
    if (klass == base) return true;
    if (!reflection_ready) return walk_superclasses(klass, base);
    auto& bases = ancestry_cache[klass];
    const auto [it, inserted] = bases.try_emplace(base);
    if (inserted) it->second = walk_superclasses(klass, base);
    return it->second;
}
struct Handle { int32_t idx, ser; Addr ptr; };
inline std::optional<Handle> handle(Addr p) {
    const auto obj = object(p);
    if (!obj) return {};
    return Handle{obj->index, item_at(object_array(), obj->index).serial, p};
}
inline Addr resolve(Handle h) {
    if (!h.ptr) return 0;
    const auto item = item_at(object_array(), h.idx);
    if (item.object != h.ptr || item.serial != h.ser ||
        (static_cast<uint32_t>(item.flags) & dead_item)) return 0;
    const auto obj = read<Object>(h.ptr);
    return obj && obj->index == h.idx && obj->vtable && obj->klass &&
        !(obj->flags & destroyed) ? h.ptr : 0;
}
inline Json handle_json(Addr p) {
    const auto h = handle(p);
    return h ? Json{{"idx", h->idx}, {"ser", h->ser}, {"ptr", hex(h->ptr)}} : Json{};
}

template<class Visitor> void visit_objects(Visitor&& visit) {
    const auto a = object_array();
    std::array<Item, 256> items{};
    for (int first = 0; first < a.count; first += static_cast<int>(items.size())) {
        const auto size = std::min<int>(a.count - first, items.size());
        const auto chunk = at<Addr>(a.chunks + sizeof(Addr) * (first / chunk_size));
        if (!chunk || !read_bytes(chunk + sizeof(Item) * (first % chunk_size),
                                 items.data(), sizeof(Item) * size)) continue;
        for (int n = 0; n < size; ++n) {
            const auto& i = items[n];
            if (i.object && !(static_cast<uint32_t>(i.flags) & dead_item) &&
                !visit(i.object, first + n)) return;
        }
    }
}

inline std::unordered_map<std::string, Handle> classes;
inline void clear_reflection_caches();
inline void index_classes() {
    const auto meta = at<Addr>(item_at(object_array(), 1).object + 0x10);
    if (object_name(meta) != "Class") return;
    std::unordered_set<Addr> class_types{meta};
    clear_reflection_caches();
    classes.clear();
    visit_objects([&](Addr p, int index) {
        const auto obj = read<Object>(p);
        if (!obj || obj->index != index || (obj->flags & (default_object | destroyed))) return true;
        if (obj->klass == meta) {
            auto h = handle(p);
            if (h) classes.try_emplace(name(obj->id), *h);
        }
        return true;
    });
    for (const auto n : {"BlueprintGeneratedClass", "WidgetBlueprintGeneratedClass",
                         "AnimBlueprintGeneratedClass", "DynamicClass"}) {
        const auto it = classes.find(n);
        if (it != classes.end() && is_a(it->second.ptr, meta)) class_types.insert(it->second.ptr);
    }
    if (class_types.size() > 1) visit_objects([&](Addr p, int index) {
        const auto obj = read<Object>(p);
        if (obj && obj->index == index && obj->klass != meta &&
            !(obj->flags & (default_object | destroyed)) && class_types.contains(obj->klass)) {
            auto h = handle(p);
            if (h) classes.try_emplace(name(obj->id), *h);
        }
        return true;
    });
}
inline Addr FindClass(std::string_view type) {
    auto lookup = [&](std::string_view t) -> Addr {
        const auto it = classes.find(std::string(t));
        if (it != classes.end()) return resolve(it->second);
        if (!t.starts_with("BCS_")) {
            const auto prefixed = classes.find(std::string("BCS_") + std::string(t));
            if (prefixed != classes.end()) return resolve(prefixed->second);
        } else {
            const auto stripped = classes.find(std::string(t.substr(4)));
            if (stripped != classes.end()) return resolve(stripped->second);
        }
        return 0;
    };
    if (classes.empty()) return 0;
    if (const auto hit = lookup(type)) return hit;
    // Dynamically loaded match blueprints (GA_MainGameState_*, WB_MainGame_*) may load after Title screen.
    static ULONGLONG last_refresh_ms = 0;
    const auto now = GetTickCount64();
    if (on_gt() && now - last_refresh_ms >= 2000) {
        last_refresh_ms = now;
        index_classes();
        return lookup(type);
    }
    return 0;
}
inline std::vector<Addr> FindLiveObjects(Addr base, size_t limit = 128, bool live = true) {
    std::vector<Addr> out;
    if (!base || !limit) return out;
    std::unordered_map<Addr, bool> matches;
    visit_objects([&](Addr p, int index) {
        const auto obj = read<Object>(p);
        const auto excluded = live ? destroyed | default_object | archetype | uninitialized_obj
                                   : destroyed | uninitialized_obj;
        if (!obj || obj->index != index || (obj->flags & excluded)) return true;
        const auto [it, inserted] = matches.try_emplace(obj->klass);
        if (inserted) it->second = is_a(obj->klass, base);
        if (it->second) out.push_back(p);
        return out.size() < limit;
    });
    return out;
}
inline bool is_instance(Addr p, Addr base) {
    const auto o = object(p);
    return o && !(o->flags & (default_object | archetype)) && is_a(o->klass, base);
}

struct Layout {
    unsigned child_props, owner, type, next, name, dim, size, flags, offset, bool_meta;
};
inline constexpr Layout preferred{0x50, 0x10, 0x08, 0x18, 0x20, 0x30, 0x34, 0x38, 0x44, 0x70};
inline Layout layout = preferred;
inline constexpr uint64_t cpf_parm = 0x80, cpf_out = 0x100, cpf_return = 0x400,
                          cpf_ref = 0x8000000, cpf_const = 0x2;
inline constexpr uint32_t native = 0x400, pure = 0x10000000, fn_const = 0x40000000,
                          net = 0x40, static_fn = 0x2000;

struct Property {
    Addr field;
    std::string key, type;
    int32_t dim, size, offset;
    uint64_t flags;
    struct Bool { uint8_t size, byte_offset, byte_mask, field_mask; } bits{};
};
inline std::optional<Property> property(Addr f, Addr owner, int bytes, const Layout& l) {
    if (!f || bytes <= 0 || bytes > 0x100000) return {};
    const auto owner_ptr = at<Addr>(f + l.owner);
    if ((owner_ptr & ~Addr{7}) != owner) return {};
    const auto type = at<Addr>(f + l.type);
    if (!type || type == owner) return {};
    Property p{f, name(at<Name>(f + l.name)), name(at<Name>(type + 8)),
               at<int32_t>(f + l.dim), at<int32_t>(f + l.size),
               at<int32_t>(f + l.offset), at<uint64_t>(f + l.flags)};
    if (p.key.empty() || !p.type.ends_with("Property") || p.dim <= 0 || p.size <= 0 ||
        p.offset < 0 || p.offset + int64_t(p.dim) * p.size > bytes) return {};
    if (p.type == "BoolProperty") {
        p.bits = at<Property::Bool>(f + l.bool_meta);
        if (!p.bits.size || p.bits.size > p.size || p.bits.byte_offset >= p.bits.size ||
            !std::has_single_bit(p.bits.byte_mask) ||
            (p.bits.field_mask != 0xff && p.bits.field_mask != p.bits.byte_mask)) return {};
    }
    return p;
}
inline std::optional<std::vector<Property>> properties(Addr owner, const Layout& l = layout) {
    const auto bytes = read<int32_t>(owner + 0x58);
    const auto head = read<Addr>(owner + l.child_props);
    if (!bytes || !head || *bytes < 0 || *bytes > 0x100000) return {};
    std::vector<Property> out;
    for (Addr f = *head; f;) {
        if (out.size() >= 2048) return {};
        auto p = property(f, owner, *bytes, l);
        if (!p) return {};
        out.push_back(std::move(*p));
        const auto next = read<Addr>(f + l.next);
        if (!next || *next == f) return {};
        f = *next;
    }
    return out;
}
inline std::optional<Property> find_property_uncached(Addr klass, std::string_view key) {
    for (int depth = 0; klass && depth < 64; ++depth) {
        const auto bytes = at<int32_t>(klass + 0x58);
        auto f = at<Addr>(klass + layout.child_props);
        for (int n = 0; f && n < 2048; ++n) {
            if ((at<Addr>(f + layout.owner) & ~Addr{7}) != klass) break;
            if (name(at<Name>(f + layout.name)) == key) return property(f, klass, bytes, layout);
            const auto next = at<Addr>(f + layout.next);
            if (next == f) break;
            f = next;
        }
        klass = at<Addr>(klass + 0x40);
    }
    return {};
}

template<class Value>
using MetadataByName = std::unordered_map<Addr, std::map<std::string, Value, std::less<>>>;
inline MetadataByName<std::optional<Property>> property_cache;

inline std::optional<Property> FindProperty(Addr klass, std::string_view key) {
    if (!on_gt()) return {};
    if (!reflection_ready) return find_property_uncached(klass, key);
    auto& keys = property_cache[klass];
    const auto found = keys.find(key);
    if (found != keys.end()) return found->second;
    return keys.emplace(key, find_property_uncached(klass, key)).first->second;
}

inline std::vector<Addr> functions(Addr klass) {
    std::vector<Addr> out;
    const auto function_class = FindClass("Function");
    if (!function_class) return out;
    auto field = at<Addr>(klass + 0x48);
    for (int n = 0; field && n < 2048; ++n) {
        const auto obj = object(field);
        if (!obj || obj->outer != klass) break;
        if (is_a(obj->klass, function_class)) out.push_back(field);
        const auto next = at<Addr>(field + 0x28);
        if (next == field) break;
        field = next;
    }
    return out;
}
inline Addr find_function_uncached(Addr klass, std::string_view key) {
    for (int depth = 0; klass && depth < 64; ++depth, klass = at<Addr>(klass + 0x40))
        for (const auto fn : functions(klass))
            if (object_name(fn) == key) return fn;
    return 0;
}

inline MetadataByName<Addr> function_cache;
inline Addr FindFunction(Addr klass, std::string_view key) {
    if (!on_gt()) return 0;
    if (!reflection_ready) return find_function_uncached(klass, key);
    if (const auto owner = function_cache.find(klass); owner != function_cache.end())
        if (const auto hit = owner->second.find(key); hit != owner->second.end()) return hit->second;
    const auto fn = find_function_uncached(klass, key);
    return function_cache[klass].emplace(key, fn).first->second;
}

struct Signature {
    uint32_t flags;
    uint16_t size, return_offset;
    std::vector<Property> params;
};
inline std::optional<Signature> signature_uncached(Addr fn) {
    const auto obj = object(fn);
    if (!obj || !is_a(obj->klass, FindClass("Function"))) return {};
    const auto flags = read<uint32_t>(fn + 0xb0);
    const auto count = read<uint8_t>(fn + 0xb4);
    const auto size = read<uint16_t>(fn + 0xb6);
    const auto ret = read<uint16_t>(fn + 0xb8);
    auto fields = properties(fn);
    if (!flags || !count || !size || *size > 0x400 || !ret || !fields) return {};
    Signature sig{*flags, *size, *ret, {}};
    std::unordered_set<std::string> keys;
    bool returned = false;
    size_t end = 0;
    for (auto& p : *fields) {
        if (!(p.flags & cpf_parm)) continue;
        const size_t past = p.offset + int64_t(p.size) * p.dim;
        if (past > sig.size || !keys.insert(p.key).second) return {};
        end = std::max(end, past);
        if (p.flags & cpf_return) {
            if (returned || p.offset != sig.return_offset) return {};
            returned = true;
        }
        sig.params.push_back(std::move(p));
    }
    if (sig.params.size() != *count || (returned != (*ret != 0xffff)) ||
        sig.size > ((end + 7) & ~size_t{7})) return {};
    return sig;
}

inline std::unordered_map<Addr, std::optional<Signature>> signature_cache;
inline std::optional<Signature> signature(Addr fn) {
    if (!on_gt()) return {};
    if (!reflection_ready) return signature_uncached(fn);
    if (const auto hit = signature_cache.find(fn); hit != signature_cache.end()) return hit->second;
    auto sig = signature_uncached(fn);
    return signature_cache.emplace(fn, std::move(sig)).first->second;
}
inline void clear_reflection_caches() {
    ancestry_cache.clear();
    property_cache.clear();
    function_cache.clear();
    signature_cache.clear();
}

struct Array { Addr data; int32_t count, capacity; };
static_assert(sizeof(Array) == 16);
inline std::optional<Array> read_array(Addr address, int limit) {
    const auto a = read<Array>(address);
    if (!a || a->count < 0 || a->count > limit || a->capacity < a->count ||
        a->capacity > 0x100000 || (a->count && !a->data)) return {};
    return a;
}
inline Addr property_address(Addr obj, std::string_view key, std::string_view type,
                             int min_size = 1) {
    const auto o = object(obj);
    const auto p = o ? FindProperty(o->klass, key) : std::nullopt;
    if (!p || p->type != type || p->dim != 1 || p->size < min_size) return 0;
    return obj + p->offset;
}
inline std::optional<std::vector<Addr>> array_objects(Addr obj, std::string_view key, int limit) {
    const auto o = object(obj);
    const auto p = o ? FindProperty(o->klass, key) : std::nullopt;
    if (!p || p->type != "ArrayProperty" || p->size != sizeof(Array) || p->dim != 1) return {};
    const auto inner = at<Addr>(p->field + 0x78); // UE 5.8 FArrayProperty::Inner
    if (!inner || name(at<Name>(at<Addr>(inner + layout.type) + 8)) != "ObjectProperty" ||
        at<int32_t>(inner + layout.size) != sizeof(Addr)) return {};
    const auto arr = read_array(obj + p->offset, limit);
    if (!arr) return {};
    std::vector<Addr> values(arr->count);
    if (!read_bytes(arr->data, values.data(), values.size() * sizeof(Addr), alignof(Addr))) return {};
    for (auto& val : values) if (val && !object(val)) val = 0;
    return values;
}
inline Addr object_property(Addr obj, std::string_view key) {
    const auto address = property_address(obj, key, "ObjectProperty", sizeof(Addr));
    const auto p = address ? at<Addr>(address) : 0;
    return object(p) ? p : 0;
}

inline bool signed_number(std::string_view type) {
    return type == "Int8Property" || type == "Int16Property" || type == "IntProperty" ||
           type == "Int64Property";
}
inline bool unsigned_number(std::string_view type) {
    return type == "ByteProperty" || type == "UInt16Property" || type == "UInt32Property" ||
           type == "UInt64Property" || type == "EnumProperty";
}
template<class T> Json number_value(Addr data) {
    const auto v = read<T>(data);
    if (!v) return {};
    if constexpr (std::is_floating_point_v<T>) return std::isfinite(*v) ? Json(*v) : Json{};
    else if constexpr (std::is_same_v<T, uint64_t>) {
        if (*v > INT64_MAX) return std::to_string(*v);
    }
    return *v;
}

inline Json read_value(Addr base, const Property& p, bool handles = false) {
    if (p.dim != 1) return {};
    const auto data = base + p.offset;
    if (p.type == "BoolProperty") {
        const auto value = read<uint8_t>(data + p.bits.byte_offset);
        return value ? Json((*value & p.bits.field_mask) != 0) : Json{};
    }
    if (signed_number(p.type)) {
        switch (p.size) {
        case 1: return number_value<int8_t>(data);
        case 2: return number_value<int16_t>(data);
        case 4: return number_value<int32_t>(data);
        case 8: return number_value<int64_t>(data);
        }
    }
    if (unsigned_number(p.type)) {
        switch (p.size) {
        case 1: return number_value<uint8_t>(data);
        case 2: return number_value<uint16_t>(data);
        case 4: return number_value<uint32_t>(data);
        case 8: return number_value<uint64_t>(data);
        }
    }
    if (p.type == "FloatProperty" && p.size == 4) return number_value<float>(data);
    if (p.type == "DoubleProperty" && p.size == 8) return number_value<double>(data);
    if (p.type == "ObjectProperty" && p.size == 8) {
        const auto other = at<Addr>(data);
        return handles ? handle_json(other) : Json(object_name(other));
    }
    if (p.type == "NameProperty" && p.size == sizeof(Name)) {
        auto s = name(at<Name>(data));
        return s.empty() ? Json{} : Json(std::move(s));
    }
    if (p.type == "StrProperty" && p.size == sizeof(Array)) {
        const auto a = read_array(data, 4096);
        if (!a) return {};
        std::wstring value(a->count, L'\0');
        if (!read_bytes(a->data, value.data(), value.size() * sizeof(wchar_t), alignof(wchar_t))) return {};
        if (!value.empty() && value.back() == L'\0') value.pop_back();
        return utf8(value);
    }
    if (p.type == "ArrayProperty" && p.size == sizeof(Array)) {
        const auto a = read_array(data, 16384);
        if (a) return Json{{"num", a->count}};
    }
    return {};
}

inline Json ReadProperty(Addr obj, std::string_view key, bool handles = false) {
    const auto o = object(obj);
    const auto p = o ? FindProperty(o->klass, key) : std::nullopt;
    return p ? read_value(obj, *p, handles) : Json{};
}

template<class T> bool write_number(std::byte* data, const Json& v) {
    T value{};
    if constexpr (std::is_floating_point_v<T>) {
        if (!v.number() || !std::isfinite(v.real()) ||
            std::abs(v.real()) > std::numeric_limits<T>::max()) return false;
        value = static_cast<T>(v.real());
    } else {
        if (!v.integer() || !std::in_range<T>(v.i64())) return false;
        value = static_cast<T>(v.i64());
    }
    std::memcpy(data, &value, sizeof(value));
    return true;
}

inline Addr resolve_json(const Json& v) {
    if (!v.object()) return 0;
    const auto ptr = parse_ptr(v.get("ptr"));
    if (!ptr) return 0;
    if (v.has("idx") || v.has("ser")) {
        const auto& idx = v.get("idx");
        const auto& ser = v.get("ser");
        if (!idx.integer() || !ser.integer() || !std::in_range<int32_t>(idx.i64()) ||
            !std::in_range<int32_t>(ser.i64())) return 0;
        return resolve({static_cast<int32_t>(idx.i64()), static_cast<int32_t>(ser.i64()), ptr});
    }
    Object probe{};
    if (!safe_read(ptr, &probe, sizeof(probe))) return 0;
    const auto item = item_at(object_array(), probe.index);
    return resolve({probe.index, item.serial, ptr});
}

inline bool scalar_parameter(const Property& p) {
    if (p.dim != 1) return false;
    if (p.type == "BoolProperty") return true;
    if (signed_number(p.type) || unsigned_number(p.type))
        return p.size == 1 || p.size == 2 || p.size == 4 || p.size == 8;
    return (p.type == "NameProperty" && p.size == sizeof(Name)) ||
           (p.type == "FloatProperty" && p.size == 4) ||
           ((p.type == "DoubleProperty" || p.type == "ObjectProperty") && p.size == 8);
}
inline bool write_parameter(std::byte* base, const Property& p, const Json& v) {
    if (!scalar_parameter(p)) return false;
    auto* data = base + p.offset;
    if (p.type == "BoolProperty") {
        if (!v.boolean()) return false;
        auto& b = data[p.bits.byte_offset];
        const auto mask = static_cast<std::byte>(p.bits.byte_mask);
        b = v.flag() ? b | mask : b & ~mask;
        return true;
    }
    if (p.type == "NameProperty") {
        const auto& idx = v.get("index");
        const auto& number = v.get("number");
        if (!idx.integer() || !std::in_range<uint32_t>(idx.i64()) ||
            (!number.null() && (!number.integer() || !std::in_range<uint32_t>(number.i64()))))
            return false;
        const Name value{static_cast<uint32_t>(idx.i64()), static_cast<uint32_t>(number.i64())};
        if (name(value).empty()) return false;
        std::memcpy(data, &value, sizeof(value));
        return true;
    }
    if (p.type == "ObjectProperty") {
        const auto value = resolve_json(v);
        const auto required = at<Addr>(p.field + layout.bool_meta);
        const auto meta = FindClass("Class");
        const auto constraint = object(required);
        if (!constraint || !is_a(constraint->klass, meta) ||
            (!v.null() && !is_instance(value, required))) return false;
        std::memcpy(data, &value, sizeof(value));
        return true;
    }
    if (p.type == "FloatProperty") return write_number<float>(data, v);
    if (p.type == "DoubleProperty") return write_number<double>(data, v);
    if (signed_number(p.type)) {
        switch (p.size) {
        case 1: return write_number<int8_t>(data, v);
        case 2: return write_number<int16_t>(data, v);
        case 4: return write_number<int32_t>(data, v);
        case 8: return write_number<int64_t>(data, v);
        }
    }
    switch (p.size) {
    case 1: return write_number<uint8_t>(data, v);
    case 2: return write_number<uint16_t>(data, v);
    case 4: return write_number<uint32_t>(data, v);
    case 8: return write_number<uint64_t>(data, v);
    default: return false;
    }
}

inline bool executable_image_address(Addr fn) {
    MEMORY_BASIC_INFORMATION m{};
    if (!fn || !VirtualQuery(reinterpret_cast<const void*>(fn), &m, sizeof(m)) ||
        reinterpret_cast<Addr>(m.AllocationBase) != image || m.State != MEM_COMMIT ||
        (m.Protect & (PAGE_GUARD | PAGE_NOACCESS))) return false;
    return (m.Protect & (PAGE_EXECUTE | PAGE_EXECUTE_READ | PAGE_EXECUTE_READWRITE |
                         PAGE_EXECUTE_WRITECOPY)) != 0;
}
inline int pe_vtable_index(Addr p, Addr installed) {
    const auto obj = object(p);
    if (!obj) return -1;
    auto matches = [&](unsigned slot) {
        const auto fn = at<Addr>(obj->vtable + slot * sizeof(Addr));
        std::array<uint8_t, pe_prologue.size()> bytes{};
        return fn && (fn == installed ||
                      (executable_image_address(fn) && safe_read(fn, &bytes, sizeof(bytes)) &&
                       bytes == pe_prologue));
    };
    if (matches(0x4a)) return 0x4a;
    for (unsigned slot = 0x40; slot <= 0x55; ++slot)
        if (slot != 0x4a && matches(slot)) return static_cast<int>(slot);
    return -1;
}

struct CallResult { const char* error; Json value; };
inline CallResult InvokeUFunction(Addr obj, Addr fn, const Json& parameters, int pe_slot,
                                 bool side_effects, bool handles = false, bool validate_only = false) {
    const auto self = object(obj);
    const auto function = object(fn);
    const auto sig = signature(fn);
    if (!self || !function || !sig || !is_a(self->klass, function->outer) ||
        pe_slot < 0 || !parameters.object()) return {"ERR_INVALID_CALL", {}};
    const auto target = at<Addr>(self->vtable + pe_slot * sizeof(Addr));
    const auto code = at<Addr>(fn + 0xd8);
    if (!executable_image_address(target) || !executable_image_address(code) ||
        (sig->flags & (net | static_fn))) return {"ERR_INVALID_CALL", {}};
    if (!side_effects && !(sig->flags & (pure | fn_const))) return {"ERR_SIDE_EFFECT_NOT_ALLOWED", {}};
    alignas(16) std::array<std::byte, 0x400> buffer{};
    std::unordered_set<std::string> inputs;
    for (const auto& p : sig->params) {
        if (!scalar_parameter(p)) return {"ERR_UNSUPPORTED_PARAM", {}};
        const bool output = (p.flags & cpf_return) || ((p.flags & cpf_out) && !(p.flags & cpf_ref));
        if (output) continue;
        if (!parameters.has(p.key) || !write_parameter(buffer.data(), p, parameters.get(p.key)))
            return {"ERR_INVALID_PARAMS", {}};
        inputs.insert(p.key);
    }
    if (inputs.size() != parameters.obj().size()) return {"ERR_INVALID_PARAMS", {}};
    if (validate_only) return {nullptr, {}};
    reinterpret_cast<ProcessEvent>(target)(obj, fn, sig->size ? buffer.data() : nullptr);
    Json ret;
    Json out = Json::Object{};
    for (const auto& p : sig->params) {
        if (p.flags & cpf_return) ret = read_value(reinterpret_cast<Addr>(buffer.data()), p, handles);
        else if (p.flags & cpf_out) out[p.key] = read_value(reinterpret_cast<Addr>(buffer.data()), p, handles);
    }
    return {nullptr, {{"ret", std::move(ret)}, {"out", std::move(out)}}};
}

} // namespace ue58
