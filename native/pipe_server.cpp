#include "bridge_state.h"

namespace bridge {
namespace {

struct Session {
    bool hello = false;
    bool dev = false;
    bool spend = false;
    int64_t prior_ping = 0;
    uint64_t prior_calls = 0;
};

Json status(bool dev) {
    auto fallback = [&] {
        Json::Array checks{
            Json{{"field", "build_fingerprint"}, {"offset", 0}, {"ok", rt.fingerprint},
                 {"evidence", build_id}},
            Json{{"field", "ProcessEvent"}, {"offset", ue58::pe_rva}, {"ok", false},
                 {"evidence", hook::installed.load() ? "Awaiting GameThread self-test" :
                                                       "Bootstrap prologue check or hook installation failed"}}
        };
        return Json{{"level", hook::installed.load() ? "L1" : "L0"}, {"mode", dev ? "dev" : "play"},
                    {"bridge_epoch", rt.epoch}, {"selftest", std::move(checks)},
                    {"guobjectarray", {{"rva", ue58::hex(ue58::objects_rva)}, {"num", 0}}},
                    {"pe", {{"vt_index", -1}, {"rva", ue58::hex(ue58::pe_rva)},
                            {"hooked", hook::installed.load()}}},
                    {"ready", {{"snapshot", false}, {"actions", false}}},
                    {"bindings_count", 0},
                    {"lifecycle", std::string(lifecycle_name(lifecycle.load()))}};
    };
    if (!hook::installed.load()) return fallback();
    auto fetched = hook::run_on_gt([dev] {
        if (!rt.selftested || (!rt.l2 && hook::now_us() >= rt.next_class_refresh)) {
            rt.next_class_refresh = hook::now_us() + 5000000;
            run_selftest();
        }
        return Json{{"level", rt.l2 ? "L2" : "L1"}, {"mode", dev ? "dev" : "play"},
                    {"bridge_epoch", rt.epoch}, {"selftest", rt.selftest},
                    {"guobjectarray", {{"rva", ue58::hex(ue58::objects_rva)}, {"num", rt.object_count}}},
                    {"pe", {{"vt_index", rt.pe_index}, {"rva", ue58::hex(ue58::pe_rva)},
                            {"hooked", hook::installed.load()}}},
                    {"ready", {{"snapshot", ue58::reflection_ready && rt.pe_index >= 0},
                                {"actions", rt.l2}, {"drink_events", hook::drink_enabled.load()}}},
                    {"bindings_count", rt.bindings.values.size()}};
    });
    if (fetched.error) return fallback();
    fetched.value["lifecycle"] = std::string(lifecycle_name(lifecycle.load()));
    return fetched.value;
}

Json ping(Session& session) {
    const auto now = hook::now_us();
    const auto last = hook::last_pe_us.load();
    const auto calls = hook::pe_calls.load();
    const auto elapsed = now - session.prior_ping;
    const auto rate = session.prior_ping && elapsed > 0
        ? static_cast<int64_t>((calls - session.prior_calls) * 1000000.0 / elapsed) : 0;
    session.prior_calls = calls;
    session.prior_ping = now;
    return {{"pong", true}, {"gt_alive", last > 0 && now - last < 500000},
            {"pe_calls", calls}, {"pe_rate_hz", rate}};
}

bool disable_trace() {
    hook::trace_enabled.store(false);
    if (!hook::had_exec()) return true;
    const auto result = hook::run_on_gt([] { return trace_stop(); });
    return !result.error && !result.value.has("__error");
}

std::wstring read_path(const Json& value) {
    const auto& bytes = value.str();
    if (bytes.empty() || bytes.size() >= 4096 || bytes.find('\0') != std::string::npos) return {};
    const auto length = static_cast<int>(bytes.size());
    const auto n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, bytes.data(), length, nullptr, 0);
    if (n <= 0) return {};
    std::wstring path(n, L'\0');
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, bytes.data(), length,
                            path.data(), n) != n) return {};
    wchar_t full[MAX_PATH]{};
    const auto chars = GetFullPathNameW(path.c_str(), MAX_PATH, full, nullptr);
    if (!chars || chars >= MAX_PATH || chars < 4 || full[1] != L':' || full[2] != L'\\') return {};
    wchar_t drive[]{full[0], L':', L'\\', L'\0'};
    if (GetDriveTypeW(drive) != DRIVE_FIXED) return {};
    const auto attributes = GetFileAttributesW(full);
    if (attributes == INVALID_FILE_ATTRIBUTES ||
        (attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT))) return {};
    return full;
}

Json dispatch(Session& session, std::string_view method, const Json& params, bool& quit) {
    if (method == "hello") {
        const auto mode = params.has("mode") ? params.get("mode") : Json("play");
        if ((mode != Json("play") && mode != Json("dev")) ||
            (params.has("allow_spend") && !params.get("allow_spend").boolean()))
            return error("ERR_PROTO", "Invalid hello arguments");
        if (session.dev && mode == Json("play")) {
            if (!disable_trace()) return error("ERR_HOOK_RESTORE_FAILED", "Could not stop dev tracing");
            hook::poll_trace(0, 0);
            hook::trace_history.clear();
        }
        session.hello = true;
        session.dev = mode == Json("dev");
        session.spend = params.get("allow_spend").flag();
        const auto s = status(session.dev);
        return {{"pid", GetCurrentProcessId()}, {"build_id", build_id}, {"bridge_epoch", rt.epoch},
                {"snapshot_schema", 2}, {"mode", mode}, {"level", s.get("level")},
                {"capabilities", capabilities}, {"selftest", s.get("selftest")},
                {"lifecycle", std::string(lifecycle_name(lifecycle.load()))}};
    }
    if (method == "ping") return ping(session);
    if (method == "status") return status(session.dev);
    if (method == "shutdown") {
        std::string error_code, error_msg;
        const bool safe = try_begin_shutdown(error_code, error_msg);
        if (!safe)
            return error(error_code, error_msg, Json{{"lifecycle", "cleanup_failed"}});
        quit = true;
        return {{"shutting_down", true}, {"unloading", true}, {"lifecycle", "shutting_down"}};
    }
    // ISSUE-10: once shutdown started, only the query/retry surface stays open. New actions are
    // rejected until a later bootstrap starts from a Ready lifecycle again.
    if (lifecycle.load() != static_cast<int>(BridgeLifecycle::Ready) &&
        (method == "execute" || method == "invoke" || method == "snapshot" ||
         method == "trace_start" || method == "trace_stop" || method == "load_bindings")) {
        return error(lifecycle.load() == static_cast<int>(BridgeLifecycle::CleanupFailed)
                         ? "ERR_CLEANUP_FAILED" : "ERR_SHUTTING_DOWN",
                     "Bridge is not accepting new actions");
    }
    if (!session.hello) return error("ERR_PROTO", "Call hello before accessing game RPC methods");
    if (!session.dev && (method == "invoke" || method.starts_with("trace_") ||
        (method == "inspect" && params.get("what") != Json("widgets") &&
                                params.get("what") != Json("bindings"))))
        return error("ERR_FORBIDDEN", "Method requires dev mode");
    if (!hook::installed.load() &&
        (method == "execute" || method == "invoke" || method == "snapshot" || method == "trace_start"))
        return error("ERR_SELFTEST_FAILED", "Target build or ProcessEvent bootstrap check failed");

    if (method == "snapshot") {
        const auto& after = params.get("after_event_id");
        if (!after.null() && (!after.integer() || after.i64() < 0))
            return error("ERR_PROTO", "Invalid event cursor");
        return task_result(hook::run_on_gt([after] { return snapshot(after.i64(-1)).value; }));
    }
    if (method == "execute")
        return task_result(hook::run_on_gt([params, spend = session.spend, dev = session.dev] {
            return execute(params, spend, dev);
        }));
    if (method == "action_status")
        return task_result(hook::run_on_gt([params] { return action_status(params); }));
    if (method == "inspect")
        return task_result(hook::run_on_gt([params, dev = session.dev] { return inspect(params, dev); }));
    if (method == "invoke")
        return task_result(hook::run_on_gt([params] { return invoke(params); }));
    if (method == "load_bindings") {
        const bool by_path = params.has("path");
        if (by_path == params.has("bindings"))
            return error("ERR_PROTO", "Supply either a local path or inline bindings");
        Json body;
        if (by_path) {
            const auto path = read_path(params.get("path"));
            if (path.empty()) return error("ERR_NOT_FOUND", "Bindings path is not a local file");
            body = bindings_file(path);
            if (body.has("__error")) return body;
        } else body = params.get("bindings");
        return task_result(hook::run_on_gt([body = std::move(body), dev = session.dev] {
            return load_bindings(body, dev);
        }));
    }
    if (method == "trace_start")
        return task_result(hook::run_on_gt([params] { return trace_start(params); }));
    if (method == "trace_stop")
        return task_result(hook::run_on_gt([] { return trace_stop(); }));
    if (method == "trace_poll") {
        const auto& since = params.get("since");
        const auto& limit = params.get("max");
        if ((!since.null() && (!since.integer() || since.i64() < 0)) ||
            (!limit.null() && (!limit.integer() || limit.i64() <= 0)))
            return error("ERR_PROTO", "Invalid trace cursor or limit");
        return hook::poll_trace(since.i64(), std::clamp<int64_t>(limit.i64(256), 1, 2048));
    }
    return error("ERR_PROTO", "Unknown RPC method");
}

Json envelope(const Json& id, Json body) {
    Json response{{"v", 1}, {"id", id}, {"t_us", hook::now_us()}, {"ok", !body.has("__error")}};
    if (body.has("__error"))
        response["error"] = Json{{"code", body.get("__error")}, {"msg", body.get("message")},
                                 {"detail", body.has("detail") ? body.get("detail") : empty_object}};
    else response["result"] = std::move(body);
    return response;
}

Json process(Session& session, std::string_view line, bool& quit) {
    Json id;
    try {
        const auto req = mini::parse(line);
        if (req.get("id").string() || req.get("id").integer()) id = req.get("id");
        const auto& method = req.get("method");
        const auto& params = req.has("params") ? req.get("params") : empty_object;
        if (!req.object() || req.get("v") != Json(1) || id.null() ||
            (id.string() && id.str().size() > 256) || !method.string() ||
            method.str().empty() || method.str().size() > 64 || !params.object())
            return envelope(id, error("ERR_PROTO", "Invalid JSON-RPC v1 envelope"));
        return envelope(id, dispatch(session, method.str(), params, quit));
    } catch (const std::invalid_argument&) {
        return envelope(id, error("ERR_PROTO", "Invalid JSON request"));
    } catch (...) {
        return envelope(id, error("ERR_INTERNAL", "RPC dispatch failed"));
    }
}

class PipeIO {
    HANDLE pipe_;
    HANDLE event_;
public:
    // ISSUE-12: a long-lived but idle client (REPL) must not pin the single
    // pipe instance forever.  A read that sees no request for this bound is
    // cancelled, serve_pipe() disconnects and the instance becomes available
    // to the next status/observe/act client immediately.
    static constexpr DWORD idle_read_timeout_ms = 15000;
    explicit PipeIO(HANDLE pipe) : pipe_(pipe), event_(CreateEventW(nullptr, TRUE, FALSE, nullptr)) {}
    ~PipeIO() { if (event_) CloseHandle(event_); }
    bool available() const { return event_ != nullptr; }
    OVERLAPPED operation() const {
        ResetEvent(event_);
        OVERLAPPED o{};
        o.hEvent = event_;
        return o;
    }
    bool finish(OVERLAPPED& o, DWORD& count, DWORD timeout) const {
        if (WaitForSingleObject(event_, timeout) != WAIT_OBJECT_0) {
            CancelIoEx(pipe_, &o);
            GetOverlappedResult(pipe_, &o, &count, TRUE);
            return false;
        }
        return GetOverlappedResult(pipe_, &o, &count, FALSE) != FALSE;
    }
    bool connect() const {
        auto o = operation();
        if (ConnectNamedPipe(pipe_, &o)) return true;
        const auto last = GetLastError();
        if (last == ERROR_PIPE_CONNECTED) return true;
        DWORD count = 0;
        return last == ERROR_IO_PENDING && finish(o, count, INFINITE);
    }
    bool read(char* bytes, DWORD len, DWORD& count, DWORD timeout = idle_read_timeout_ms) const {
        auto o = operation();
        if (ReadFile(pipe_, bytes, len, &count, &o)) return true;
        return GetLastError() == ERROR_IO_PENDING && finish(o, count, timeout);
    }
    bool write(Json response) const {
        auto line = mini::dump(response);
        if (line.size() > max_frame)
            line = mini::dump(envelope(response.get("id"), error("ERR_FRAME_TOO_LARGE", "Response exceeds 4 MiB")));
        line += '\n';
        size_t offset = 0;
        while (offset < line.size()) {
            auto o = operation();
            DWORD count = 0;
            const auto len = static_cast<DWORD>(std::min<size_t>(65536, line.size() - offset));
            if (!WriteFile(pipe_, line.data() + offset, len, &count, &o)) {
                if (GetLastError() != ERROR_IO_PENDING || !finish(o, count, 3000)) return false;
            }
            if (!count) return false;
            offset += count;
        }
        return true;
    }
};

} // namespace

void serve_pipe(HANDLE pipe) {
    const PipeIO channel(pipe);
    if (!channel.available()) return;
    std::array<char, 8192> chunk{};
    bool quit = false;
    while (!quit) {
        if (!channel.connect()) {
            DisconnectNamedPipe(pipe);
            Sleep(25);
            continue;
        }
        Session session;
        std::string pending;
        bool open = true;
        bool oversized = false;
        while (open && !quit) {
            DWORD count = 0;
            // ISSUE-12: this read is bounded by PipeIO::idle_read_timeout_ms.
            // An idle client breaks out below, tears down any dev trace and
            // DisconnectNamedPipe() frees the instance for the next client.
            if (!channel.read(chunk.data(), static_cast<DWORD>(chunk.size()), count) || !count) break;
            auto unread = std::string_view(chunk.data(), count);
            while (!unread.empty() && open && !quit) {
                const auto newline = unread.find('\n');
                const auto fragment = unread.substr(0, newline);
                if (fragment.size() > max_frame - pending.size()) {
                    oversized = true;
                    pending.clear();
                }
                if (!oversized) pending.append(fragment);
                if (newline == std::string_view::npos) break;
                if (oversized)
                    open = channel.write(envelope({}, error("ERR_FRAME_TOO_LARGE", "Request exceeds 4 MiB")));
                else open = channel.write(process(session, pending, quit));
                oversized = false;
                pending.clear();
                unread.remove_prefix(newline + 1);
            }
        }
        if (!quit) {
            if (session.dev) {
                disable_trace();
                hook::poll_trace(0, 0);
                hook::trace_history.clear();
            }
            DisconnectNamedPipe(pipe);
        }
    }
}
} // namespace bridge
