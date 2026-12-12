#pragma once
#include "ue58.h"
#include <tlhelp32.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>

namespace hook {

using namespace std::chrono_literals;
using ue58::Addr;
using ue58::Json;
using Clock = std::chrono::steady_clock;

inline int64_t now_us() {
    return std::chrono::duration_cast<std::chrono::microseconds>(
        Clock::now().time_since_epoch()).count();
}

inline std::atomic<bool> installed{}, stopping{};
inline std::atomic<int64_t> last_pe_us{};
inline std::atomic<uint64_t> pe_calls{}, in_flight{};
inline Addr entry{};
inline ue58::ProcessEvent original{};
inline void* trampoline{};
inline thread_local int t_depth{};
inline thread_local bool t_in_task{};

struct Task {
    enum Phase { pending, running, cancelled, done };
    std::function<Json()> run;
    std::mutex mutex;
    std::condition_variable ready;
    Phase phase = pending;
    Json result;
};
struct TaskResult { const char* error; Json value; };
inline std::mutex task_mutex;
inline std::atomic<bool> has_pending_tasks{false};
inline std::deque<std::shared_ptr<Task>> tasks;
inline void drain() {
    if (stopping.load()) return;
    const auto deadline = Clock::now() + 2ms;
    do {
        std::shared_ptr<Task> task;
        {
            std::lock_guard guard(task_mutex);
            if (tasks.empty()) return;
            task = std::move(tasks.front());
            tasks.pop_front();
            if (tasks.empty()) has_pending_tasks.store(false, std::memory_order_relaxed);
        }
        {
            std::lock_guard guard(task->mutex);
            if (task->phase != Task::pending) continue;
            task->phase = Task::running;
        }
        t_in_task = true;
        try {
            task->result = task->run();
        } catch (...) {
            task->result = Json{{"__error", "ERR_INTERNAL"}, {"message", "GameThread task failed"}};
        }
        t_in_task = false;
        {
            std::lock_guard guard(task->mutex);
            task->phase = Task::done;
        }
        task->ready.notify_one();
    } while (Clock::now() < deadline);
}
inline TaskResult run_on_gt(std::function<Json()> fn) {
    if (!installed.load() || stopping.load()) return {"ERR_GAMETHREAD_STALLED", {}};
    if (ue58::on_gt()) return {nullptr, fn()};
    auto task = std::make_shared<Task>();
    task->run = std::move(fn);
    {
        std::lock_guard guard(task_mutex);
        if (stopping.load() || tasks.size() >= 64) return {"ERR_GAMETHREAD_STALLED", {}};
        tasks.push_back(task);
        has_pending_tasks.store(true, std::memory_order_relaxed);
    }
    std::unique_lock lock(task->mutex);
    if (!task->ready.wait_for(lock, 2500ms, [&] { return task->phase >= Task::cancelled; })) {
        if (task->phase == Task::running) return {"ERR_OUTCOME_UNKNOWN", {}};
        task->phase = Task::cancelled;
    }
    const bool done = task->phase == Task::done;
    lock.unlock();
    if (!done) {
        std::lock_guard guard(task_mutex);
        std::erase(tasks, task);
        if (tasks.empty()) has_pending_tasks.store(false, std::memory_order_relaxed);
        return {"ERR_GAMETHREAD_STALLED", {}};
    }
    return {nullptr, std::move(task->result)};
}

template<size_t Size> struct Ring {
    std::array<Json, Size> data;
    std::atomic<uint64_t> write{}, read{}, dropped{};
    bool push(Json value) {
        const auto tail = write.load(std::memory_order_relaxed);
        if (tail - read.load(std::memory_order_acquire) >= Size) {
            dropped.fetch_add(1, std::memory_order_relaxed);
            return false;
        }
        data[tail % Size] = std::move(value);
        write.store(tail + 1, std::memory_order_release);
        return true;
    }
    bool pop(Json& result) {
        const auto head = read.load(std::memory_order_relaxed);
        if (head == write.load(std::memory_order_acquire)) return false;
        result = std::move(data[head % Size]);
        read.store(head + 1, std::memory_order_release);
        return true;
    }
};
inline constexpr size_t trace_capacity = 8192;
inline Ring<trace_capacity> trace_ring;
inline std::atomic<uint64_t> trace_recorded{}, trace_seq{}, trace_muted{};
inline std::atomic<bool> trace_enabled{}, drink_enabled{};
inline std::deque<Json> trace_history;  // Pipe thread only.
inline uint64_t history_evictions{};
inline std::unordered_map<Addr, ue58::Handle> traced;
inline std::vector<Addr> drink_listeners;
using DrinkListener = void (*)(Addr, Addr, Addr);
inline DrinkListener on_drink{};

struct TraceKey {
    Addr self, fn;
    bool operator==(const TraceKey&) const = default;
};
struct TraceHash {
    size_t operator()(const TraceKey& key) const {
        return std::hash<Addr>{}(key.self) ^ std::rotl(std::hash<Addr>{}(key.fn), 11);
    }
};
inline std::unordered_map<TraceKey, unsigned, TraceHash> trace_frequency;
inline int64_t frequency_second{-1};

inline bool trace_allowed(Addr obj, Addr fn) {
    if (!trace_enabled.load(std::memory_order_relaxed) || t_in_task) return false;
    const auto second = now_us() / 1000000;
    if (second != frequency_second) {
        trace_frequency.clear();
        frequency_second = second;
    }
    const TraceKey key{obj, fn};
    if (trace_frequency.size() >= 8192 && !trace_frequency.contains(key)) {
        ++trace_muted;
        return false;
    }
    if (++trace_frequency[key] <= 50) return true;
    ++trace_muted;
    return false;
}
inline Json trace_event(Addr obj, Addr fn, const char* via) {
    const auto self = ue58::object(obj);
    return {{"t_us", now_us()}, {"depth", t_depth}, {"self_name", ue58::object_name(obj)},
            {"self_class", ue58::class_name(obj)},
            {"outer_name", self ? ue58::object_name(self->outer) : std::string{}},
            {"func", ue58::object_name(fn)}, {"flags", ue58::at<uint32_t>(fn + 0xb0)},
            {"via", via}};
}
inline bool forbidden(std::string_view key);
inline Json trace_params(const ue58::Signature& sig, Addr data, bool post) {
    Json::Array values;
    if (!data) return values;
    for (const auto& p : sig.params) {
        if (values.size() >= 32) break;
        const bool output = (p.flags & (ue58::cpf_out | ue58::cpf_return)) != 0;
        if (post ? !output : (p.flags & ue58::cpf_return) ||
                             (output && !(p.flags & ue58::cpf_ref))) continue;
        const bool redact = forbidden(p.key) || p.type == "ObjectProperty" ||
                            p.type == "StructProperty" || p.type == "ArrayProperty";
        values.push_back(Json{{"name", p.key}, {"type", p.type},
                              {"value", redact ? Json("<redacted>") : ue58::read_value(data, p)}});
    }
    return values;
}
inline void push_trace(Json event) {
    event["seq"] = ++trace_seq;
    if (trace_ring.push(std::move(event))) ++trace_recorded;
}
inline Json poll_trace(int64_t since, size_t limit) {
    Json entry;
    while (trace_ring.pop(entry)) {
        if (trace_history.size() >= trace_capacity) {
            trace_history.pop_front();
            ++history_evictions;
        }
        trace_history.push_back(std::move(entry));
    }
    Json::Array events;
    auto next = since;
    size_t bytes = 0;
    for (const auto& event : trace_history) {
        if (event.get("seq").i64() <= since) continue;
        const auto size = mini::dump(event).size() + 1;
        if (events.size() >= limit || (bytes && bytes + size > 3 * 1024 * 1024)) break;
        bytes += size;
        events.push_back(event);
        next = event.get("seq").i64();
    }
    return {{"events", std::move(events)}, {"next", next},
            {"dropped", trace_ring.dropped.load() + history_evictions}, {"muted", trace_muted.load()}};
}

using Exec = void (*)(Addr, Addr, Addr);
struct ExecSlot {
    ue58::Handle fn{};
    std::atomic<Exec> original{};
    bool patched = false;
};
inline std::array<ExecSlot, 32> exec_slots;

struct InFlight {
    InFlight() { in_flight.fetch_add(1, std::memory_order_acq_rel); }
    ~InFlight() { in_flight.fetch_sub(1, std::memory_order_acq_rel); }
};
template<size_t N> void exec_thunk(Addr obj, Addr stack, Addr result) {
    const InFlight guard;
    const auto& slot = exec_slots[N];
    const auto next = slot.original.load(std::memory_order_acquire);
    bool record = false;
    Json event;
    try {
        record = ue58::on_gt() && trace_allowed(obj, slot.fn.ptr);
        if (record) event = trace_event(obj, slot.fn.ptr, "exec");
    } catch (...) { record = false; }
    next(obj, stack, result);
    if (record) try {
        const auto sig = ue58::signature(slot.fn.ptr);
        if (sig && result) {
            for (const auto& p : sig->params) if (p.flags & ue58::cpf_return) {
                auto prop = p;
                prop.offset = 0;
                if (ue58::scalar_parameter(prop) && prop.type != "ObjectProperty" && !forbidden(prop.key))
                    event["ret"] = ue58::read_value(result, prop);
                break;
            }
        }
        push_trace(std::move(event));
    } catch (...) {}
}
template<size_t... I> constexpr auto exec_table(std::index_sequence<I...>) {
    return std::array<Exec, sizeof...(I)>{&exec_thunk<I>...};
}
inline constexpr auto thunks = exec_table(std::make_index_sequence<exec_slots.size()>{});
inline std::byte* gateways{};
inline void* volatile* gateway_targets{};
inline constexpr size_t gateway_stride = 16;

inline bool prepare_gateways() {
    if (gateways) return true;
    SYSTEM_INFO info{};
    GetSystemInfo(&info);
    const auto page = info.dwPageSize;
    if (page < gateway_stride * exec_slots.size()) return false;
    auto* memory = static_cast<std::byte*>(VirtualAlloc(nullptr, 2 * size_t(page),
        MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE));
    if (!memory) return false;
    for (size_t i = 0; i < exec_slots.size(); ++i) {
        auto* gate = memory + i * gateway_stride;
        gate[0] = std::byte{0xff};
        gate[1] = std::byte{0x25};
        const auto displacement = static_cast<int32_t>(page + i * sizeof(Addr) -
                                                        i * gateway_stride - 6);
        std::memcpy(gate + 2, &displacement, sizeof(displacement));
    }
    DWORD old = 0;
    if (!VirtualProtect(memory, page, PAGE_EXECUTE_READ, &old) ||
        !FlushInstructionCache(GetCurrentProcess(), memory, page)) {
        VirtualFree(memory, 0, MEM_RELEASE);
        return false;
    }
    gateway_targets = reinterpret_cast<void* volatile*>(memory + page);
    gateways = memory;
    return true;
}
inline Exec gateway(size_t slot) {
    return reinterpret_cast<Exec>(gateways + gateway_stride * slot);
}
inline void set_gateway(size_t slot, Exec target) {
    InterlockedExchangePointer(gateway_targets + slot, reinterpret_cast<void*>(target));
}

inline bool exchange_func(Addr field, Exec old, Exec replacement) {
    MEMORY_BASIC_INFORMATION m{};
    if ((field & (sizeof(Addr) - 1)) || !VirtualQuery(reinterpret_cast<void*>(field), &m, sizeof(m)) ||
        m.State != MEM_COMMIT || m.Protect != PAGE_READWRITE) return false;
    return InterlockedCompareExchangePointer(reinterpret_cast<void* volatile*>(field),
        reinterpret_cast<void*>(replacement), reinterpret_cast<void*>(old)) ==
        reinterpret_cast<void*>(old);
}
inline bool patch_exec(Addr fn) {
    if (!ue58::on_gt()) return false;
    const auto h = ue58::handle(fn);
    const auto sig = ue58::signature(fn);
    const auto ptr = ue58::at<Addr>(fn + 0xd8);
    if (!h || !sig || !(sig->flags & ue58::native) || !ue58::executable_image_address(ptr) ||
        !prepare_gateways()) return false;
    const auto original_exec = reinterpret_cast<Exec>(ptr);
    for (size_t i = 0; i < exec_slots.size(); ++i) {
        auto& slot = exec_slots[i];
        const auto previous = slot.original.load();
        if (previous && (slot.fn.ptr != h->ptr || slot.fn.idx != h->idx ||
                         slot.fn.ser != h->ser || previous != original_exec)) continue;
        if (slot.patched) return true;
        if (!previous) {
            slot.fn = *h;
            slot.original.store(original_exec, std::memory_order_release);
        }
        set_gateway(i, thunks[i]);
        slot.patched = exchange_func(fn + 0xd8, original_exec, gateway(i));
        if (!slot.patched) set_gateway(i, original_exec);
        return slot.patched;
    }
    return false;
}
inline bool restore_exec() {
    if (!ue58::on_gt()) return false;
    bool success = true;
    for (size_t i = 0; i < exec_slots.size(); ++i) {
        auto& slot = exec_slots[i];
        if (!slot.patched) continue;
        const auto original_exec = slot.original.load();
        // A thread may have cached the dispatch pointer before restoration. Its gateway
        // continues to forward to the original function after the DLL unloads.
        set_gateway(i, original_exec);
        const auto item = ue58::item_at(ue58::object_array(), slot.fn.idx);
        const auto fn = item.object == slot.fn.ptr && item.serial == slot.fn.ser ? item.object : 0;
        if (!fn || exchange_func(fn + 0xd8, gateway(i), original_exec)) slot.patched = false;
        else success = false;
    }
    return success;
}
inline bool had_exec() {
    for (const auto& slot : exec_slots) if (slot.original.load()) return true;
    return false;
}

inline void process_event(Addr obj, Addr fn, void* data) {
    const InFlight guard;
    if (!ue58::on_gt() || stopping.load(std::memory_order_relaxed)) {
        original(obj, fn, data);
        return;
    }
    // Sample heartbeat time while keeping an exact count of GameThread PE calls.
    const auto count = pe_calls.load(std::memory_order_relaxed) + 1;
    pe_calls.store(count, std::memory_order_relaxed);
    const bool pending = has_pending_tasks.load(std::memory_order_relaxed);
    if (pending || (count & 0xff) == 1)
        last_pe_us.store(now_us(), std::memory_order_relaxed);
    ++t_depth;
    const auto param_address = reinterpret_cast<Addr>(data);
    const bool capture_drink = drink_enabled.load(std::memory_order_relaxed) && on_drink &&
        std::find(drink_listeners.begin(), drink_listeners.end(), fn) != drink_listeners.end();
    if (trace_enabled.load(std::memory_order_relaxed)) {
        std::optional<Json> event;
        std::optional<ue58::Signature> sig;
        try {
            const auto lookup = traced.find(fn);
            if (lookup != traced.end() && trace_allowed(obj, fn) && ue58::resolve(lookup->second)) {
                event = trace_event(obj, fn, "PE");
                sig = ue58::signature(fn);
                if (sig) (*event)["params"] = trace_params(*sig, param_address, false);
            }
        } catch (...) { event.reset(); }
        original(obj, fn, data);
        if (event) try {
            if (sig) (*event)["post"] = trace_params(*sig, param_address, true);
            push_trace(std::move(*event));
        } catch (...) {}
    } else {
        original(obj, fn, data);
    }
    if (capture_drink) try {
        on_drink(obj, fn, param_address);
    } catch (...) {}
    if (--t_depth == 0 && !t_in_task && has_pending_tasks.load(std::memory_order_relaxed)) drain();
}

inline DWORD initial_thread() {
    const HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
    if (snapshot == INVALID_HANDLE_VALUE) return 0;
    THREADENTRY32 item{sizeof(item), 0, 0, 0, 0, 0, 0};
    DWORD chosen = 0;
    uint64_t oldest = UINT64_MAX;
    if (Thread32First(snapshot, &item)) do {
        if (item.th32OwnerProcessID != GetCurrentProcessId()) continue;
        const HANDLE thread = OpenThread(THREAD_QUERY_LIMITED_INFORMATION, FALSE, item.th32ThreadID);
        FILETIME time{}, exit{}, kernel{}, user{};
        if (thread && GetThreadTimes(thread, &time, &exit, &kernel, &user)) {
            const uint64_t created = (uint64_t(time.dwHighDateTime) << 32) | time.dwLowDateTime;
            if (created < oldest || (created == oldest && item.th32ThreadID < chosen)) {
                oldest = created;
                chosen = item.th32ThreadID;
            }
        }
        if (thread) CloseHandle(thread);
    } while (Thread32Next(snapshot, &item));
    CloseHandle(snapshot);
    return chosen;
}

class PausedThreads {
    struct Thread { HANDLE handle; bool frozen = false; };
    std::vector<Thread> others;
    bool complete = true;
public:
    PausedThreads() {
        const HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if (snapshot == INVALID_HANDLE_VALUE) { complete = false; return; }
        THREADENTRY32 row{sizeof(row), 0, 0, 0, 0, 0, 0};
        if (Thread32First(snapshot, &row)) do {
            if (row.th32OwnerProcessID != GetCurrentProcessId() ||
                row.th32ThreadID == GetCurrentThreadId()) continue;
            const HANDLE thread = OpenThread(THREAD_SUSPEND_RESUME | THREAD_GET_CONTEXT | SYNCHRONIZE,
                                             FALSE, row.th32ThreadID);
            if (!thread) {
                if (GetLastError() != ERROR_INVALID_PARAMETER) complete = false;
            } else others.push_back({thread});
        } while (Thread32Next(snapshot, &row));
        else complete = false;
        CloseHandle(snapshot);
    }
    ~PausedThreads() {
        for (const auto& thread : others) if (thread.frozen) ResumeThread(thread.handle);
        for (const auto& thread : others) CloseHandle(thread.handle);
    }
    bool pause(Addr address, size_t bytes) {
        if (!complete) return false;
        for (auto& thread : others) {
            if (SuspendThread(thread.handle) == DWORD(-1)) {
                if (WaitForSingleObject(thread.handle, 0) != WAIT_OBJECT_0) return false;
                continue;
            }
            thread.frozen = true;
        }
        for (const auto& thread : others) {
            if (!thread.frozen) continue;
            CONTEXT state{};
            state.ContextFlags = CONTEXT_CONTROL;
            if (!GetThreadContext(thread.handle, &state)) {
                if (WaitForSingleObject(thread.handle, 0) != WAIT_OBJECT_0) return false;
            } else if (state.Rip >= address && state.Rip - address < bytes) return false;
        }
        return true;
    }
};

inline auto abs_jump(Addr dest) {
    std::array<uint8_t, 14> bytes{0xff, 0x25, 0, 0, 0, 0};
    std::memcpy(bytes.data() + 6, &dest, sizeof(dest));
    return bytes;
}
inline auto patch_bytes() {
    std::array<uint8_t, ue58::pe_prologue.size()> code{};
    code.fill(0x90);
    const auto jump = abs_jump(reinterpret_cast<Addr>(&process_event));
    std::copy(jump.begin(), jump.end(), code.begin());
    return code;
}

template<size_t N> bool rewrite(Addr address, const std::array<uint8_t, N>& before,
                                const std::array<uint8_t, N>& after) {
    auto* memory = reinterpret_cast<void*>(address);
    SYSTEM_INFO info{};
    GetSystemInfo(&info);
    if (!info.dwPageSize || address % info.dwPageSize + N > info.dwPageSize) return false;
    for (int attempt = 0; attempt < 12; ++attempt) {
        {
            PausedThreads pause;
            if (pause.pause(address, N)) {
                std::array<uint8_t, N> actual{};
                if (!ue58::read_memory(address, actual.data(), actual.size()) || actual != before)
                    return false;
                DWORD old = 0;
                if (!VirtualProtect(memory, N, PAGE_EXECUTE_READWRITE, &old)) return false;
                std::memcpy(memory, after.data(), N);
                DWORD ignored = 0;
                if (FlushInstructionCache(GetCurrentProcess(), memory, N) &&
                    VirtualProtect(memory, N, old, &ignored)) return true;
                std::memcpy(memory, before.data(), N);
                FlushInstructionCache(GetCurrentProcess(), memory, N);
                VirtualProtect(memory, N, old, &ignored);
                return false;
            }
        }
        Sleep(1);
    }
    return false;
}

inline bool install(Addr address) {
    if (!ue58::game_thread || !ue58::executable_image_address(address)) return false;
    std::array<uint8_t, ue58::pe_prologue.size()> actual{};
    if (!ue58::read_memory(address, actual.data(), actual.size()) || actual != ue58::pe_prologue)
        return false;
    const auto jump = abs_jump(address + actual.size());
    auto* code = static_cast<uint8_t*>(VirtualAlloc(nullptr, actual.size() + jump.size(),
        MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE));
    if (!code) return false;
    std::memcpy(code, actual.data(), actual.size());
    std::memcpy(code + actual.size(), jump.data(), jump.size());
    DWORD old = 0;
    if (!FlushInstructionCache(GetCurrentProcess(), code, actual.size() + jump.size()) ||
        !VirtualProtect(code, actual.size() + jump.size(), PAGE_EXECUTE_READ, &old)) {
        VirtualFree(code, 0, MEM_RELEASE);
        return false;
    }
    entry = address;
    trampoline = code;
    original = reinterpret_cast<ue58::ProcessEvent>(code);
    if (!rewrite(address, ue58::pe_prologue, patch_bytes())) {
        VirtualFree(code, 0, MEM_RELEASE);
        original = nullptr;
        trampoline = nullptr;
        entry = 0;
        return false;
    }
    installed.store(true);
    return true;
}
inline bool uninstall() {
    stopping.store(true);
    if (!installed.load()) return true;
    if (!rewrite(entry, patch_bytes(), ue58::pe_prologue)) return false;
    installed.store(false);
    return true;
}

} // namespace hook
