#pragma once
#include <charconv>
#include <cmath>
#include <cstdint>
#include <map>
#include <stdexcept>
#include <string>
#include <string_view>
#include <variant>
#include <vector>

namespace mini {

struct Json {
    using Object = std::map<std::string, Json, std::less<>>;
    using Array = std::vector<Json>;
    std::variant<std::nullptr_t, bool, int64_t, double, std::string, Array, Object> value;

    Json() : value(nullptr) {}
    Json(std::nullptr_t) : Json() {}
    Json(bool x) : value(x) {}
    template<class I> requires (std::is_integral_v<I> && !std::is_same_v<I, bool>)
    Json(I x) : value(static_cast<int64_t>(x)) {}
    Json(double x) : value(x) {}
    Json(const char* x) : value(std::string(x)) {}
    Json(std::string x) : value(std::move(x)) {}
    Json(std::string_view x) : value(std::string(x)) {}
    Json(Array x) : value(std::move(x)) {}
    Json(Object x) : value(std::move(x)) {}
    Json(std::initializer_list<Object::value_type> fields) : value(Object(fields)) {}

    bool null() const { return std::holds_alternative<std::nullptr_t>(value); }
    bool boolean() const { return std::holds_alternative<bool>(value); }
    bool integer() const { return std::holds_alternative<int64_t>(value); }
    bool number() const { return integer() || std::holds_alternative<double>(value); }
    bool string() const { return std::holds_alternative<std::string>(value); }
    bool array() const { return std::holds_alternative<Array>(value); }
    bool object() const { return std::holds_alternative<Object>(value); }
    bool flag() const { const auto p = std::get_if<bool>(&value); return p && *p; }
    int64_t i64(int64_t fallback = 0) const {
        const auto p = std::get_if<int64_t>(&value); return p ? *p : fallback;
    }
    double real() const {
        const auto p = std::get_if<double>(&value); return p ? *p : static_cast<double>(i64());
    }
    const std::string& str() const {
        static const std::string empty;
        const auto p = std::get_if<std::string>(&value); return p ? *p : empty;
    }
    const Array& arr() const {
        static const Array empty;
        const auto p = std::get_if<Array>(&value); return p ? *p : empty;
    }
    const Object& obj() const {
        static const Object empty;
        const auto p = std::get_if<Object>(&value); return p ? *p : empty;
    }
    bool has(std::string_view key) const { return obj().contains(key); }
    const Json& get(std::string_view key) const {
        static const Json empty;
        const auto it = obj().find(key); return it == obj().end() ? empty : it->second;
    }
    Json& operator[](std::string key) { return std::get<Object>(value)[std::move(key)]; }
    bool operator==(const Json&) const = default;
};

inline void append_utf8(std::string& out, unsigned cp) {
    if (cp < 0x80) out += static_cast<char>(cp);
    else if (cp < 0x800) {
        out += static_cast<char>(0xc0 | (cp >> 6));
        out += static_cast<char>(0x80 | (cp & 63));
    } else {
        if (cp > 0xffff) out += static_cast<char>(0xf0 | (cp >> 18));
        out += static_cast<char>((cp > 0xffff ? 0x80 : 0xe0) |
                                 ((cp >> 12) & (cp > 0xffff ? 63 : 15)));
        out += static_cast<char>(0x80 | ((cp >> 6) & 63));
        out += static_cast<char>(0x80 | (cp & 63));
    }
}

inline size_t utf8_width(std::string_view s) {
    const auto first = static_cast<unsigned char>(s.front());
    if (first < 0x80) return 1;
    const size_t length = first < 0xe0 ? 2 : first < 0xf0 ? 3 : 4;
    if (first < 0xc2 || first > 0xf4 || s.size() < length) return 0;
    unsigned cp = first & (0x7f >> length);
    for (size_t n = 1; n < length; ++n) {
        const auto next = static_cast<unsigned char>(s[n]);
        if ((next & 0xc0) != 0x80) return 0;
        cp = (cp << 6) | (next & 63);
    }
    if ((length == 3 && cp < 0x800) || (length == 4 && cp < 0x10000) ||
        (cp >= 0xd800 && cp <= 0xdfff) || cp > 0x10ffff) return 0;
    return length;
}

class Parser {
    std::string_view s;
    size_t pos = 0;
    [[noreturn]] void bad() const {
        throw std::invalid_argument("Invalid JSON at byte " + std::to_string(pos));
    }
    char peek() const { return pos < s.size() ? s[pos] : '\0'; }
    bool take(char c) {
        if (pos == s.size() || s[pos] != c) return false;
        ++pos;
        return true;
    }
    void expect(char c) { if (!take(c)) bad(); }
    void space() {
        while (peek() == ' ' || peek() == '\t' || peek() == '\r' || peek() == '\n') ++pos;
    }
    unsigned hex4() {
        unsigned u = 0;
        for (int n = 0; n < 4; ++n) {
            const char c = peek();
            ++pos;
            if (c >= '0' && c <= '9') u = (u << 4) | (c - '0');
            else if (c >= 'a' && c <= 'f') u = (u << 4) | (c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') u = (u << 4) | (c - 'A' + 10);
            else bad();
        }
        return u;
    }
    std::string read_string() {
        expect('"');
        std::string out;
        while (!take('"')) {
            if (static_cast<unsigned char>(peek()) < 0x20) bad();
            if (!take('\\')) {
                const auto width = utf8_width(s.substr(pos));
                if (!width) bad();
                out += s.substr(pos, width);
                pos += width;
                continue;
            }
            const char c = peek();
            ++pos;
            switch (c) {
            case '"': case '\\': case '/': out += c; break;
            case 'b': out += '\b'; break;
            case 'f': out += '\f'; break;
            case 'n': out += '\n'; break;
            case 'r': out += '\r'; break;
            case 't': out += '\t'; break;
            case 'u': {
                unsigned cp = hex4();
                if (cp >= 0xd800 && cp <= 0xdbff) {
                    expect('\\'); expect('u');
                    const unsigned low = hex4();
                    if (low < 0xdc00 || low > 0xdfff) bad();
                    cp = 0x10000 + ((cp - 0xd800) << 10) + (low - 0xdc00);
                } else if (cp >= 0xdc00 && cp <= 0xdfff) bad();
                append_utf8(out, cp);
                break;
            }
            default: bad();
            }
        }
        return out;
    }
    void digits() {
        const auto start = pos;
        while (peek() >= '0' && peek() <= '9') ++pos;
        if (pos == start) bad();
    }
    Json read_number() {
        const auto start = pos;
        take('-');
        if (!take('0')) digits();
        bool integral = true;
        if (take('.')) { integral = false; digits(); }
        if (take('e') || take('E')) {
            integral = false;
            if (!take('+')) take('-');
            digits();
        }
        const auto begin = s.data() + start;
        const auto end = s.data() + pos;
        if (integral) {
            int64_t n{};
            const auto [ptr, ec] = std::from_chars(begin, end, n);
            if (ptr == end && ec == std::errc{}) return n;
        }
        double d{};
        const auto [ptr, ec] = std::from_chars(begin, end, d);
        if (ptr != end || ec != std::errc{} || !std::isfinite(d)) bad();
        return d;
    }
    Json read_value(unsigned depth) {
        if (depth >= 64) bad();
        space();
        if (take('{')) {
            Json::Object result;
            space();
            if (take('}')) return result;
            do {
                space();
                auto key = read_string();
                space(); expect(':');
                if (!result.emplace(std::move(key), read_value(depth + 1)).second) bad();
                space();
            } while (take(','));
            expect('}');
            return result;
        }
        if (take('[')) {
            Json::Array result;
            space();
            if (take(']')) return result;
            do { result.push_back(read_value(depth + 1)); space(); } while (take(','));
            expect(']');
            return result;
        }
        if (peek() == '"') return read_string();
        if (s.substr(pos).starts_with("true")) { pos += 4; return true; }
        if (s.substr(pos).starts_with("false")) { pos += 5; return false; }
        if (s.substr(pos).starts_with("null")) { pos += 4; return {}; }
        return read_number();
    }
public:
    explicit Parser(std::string_view input) : s(input) {}
    Json parse() {
        auto result = read_value(0);
        space();
        if (pos != s.size()) bad();
        return result;
    }
};

inline Json parse(std::string_view s) { return Parser(s).parse(); }

inline void quote(std::string& out, std::string_view s) {
    constexpr char hex[] = "0123456789abcdef";
    out += '"';
    while (!s.empty()) {
        const auto c = static_cast<unsigned char>(s.front());
        if (c == '\\' || c == '"') { out += '\\'; out += static_cast<char>(c); }
        else if (c < 0x20) { out += "\\u00"; out += hex[c >> 4]; out += hex[c & 15]; }
        else {
            const auto width = utf8_width(s);
            if (width) { out += s.substr(0, width); s.remove_prefix(width); continue; }
            out += "\\ufffd";
        }
        s.remove_prefix(1);
    }
    out += '"';
}

inline void serialize(std::string& out, const Json& j) {
    if (j.object()) {
        out += '{';
        bool first = true;
        for (const auto& [key, value] : j.obj()) {
            if (!first) out += ',';
            first = false;
            quote(out, key); out += ':'; serialize(out, value);
        }
        out += '}';
    } else if (j.array()) {
        out += '[';
        bool first = true;
        for (const auto& value : j.arr()) {
            if (!first) out += ',';
            first = false;
            serialize(out, value);
        }
        out += ']';
    } else if (j.string()) quote(out, j.str());
    else if (j.integer()) out += std::to_string(j.i64());
    else if (j.number() && std::isfinite(j.real())) {
        char buf[64];
        const auto [end, ec] = std::to_chars(buf, buf + sizeof(buf), j.real());
        if (ec == std::errc{}) out.append(buf, end);
        else out += "null";
    } else if (j.boolean()) out += j.flag() ? "true" : "false";
    else out += "null";
}

inline std::string dump(const Json& j) {
    std::string out;
    serialize(out, j);
    return out;
}

} // namespace mini
