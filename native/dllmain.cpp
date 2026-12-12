#include "bridge_state.h"

namespace {

class CurrentUserSecurity {
    std::vector<uint8_t> user_;
    std::vector<uint8_t> acl_;
    SECURITY_DESCRIPTOR descriptor_{};
public:
    SECURITY_ATTRIBUTES attributes{};
    bool setup() {
        HANDLE token{};
        if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return false;
        DWORD size = 0;
        GetTokenInformation(token, TokenUser, nullptr, 0, &size);
        user_.resize(size);
        const BOOL ok = size && GetTokenInformation(token, TokenUser, user_.data(), size, &size);
        CloseHandle(token);
        if (!ok) return false;
        const auto sid = reinterpret_cast<const TOKEN_USER*>(user_.data())->User.Sid;
        const auto bytes = sizeof(ACL) + sizeof(ACCESS_ALLOWED_ACE) - sizeof(DWORD) + GetLengthSid(sid);
        acl_.resize(bytes);
        const auto acl = reinterpret_cast<PACL>(acl_.data());
        if (!InitializeAcl(acl, static_cast<DWORD>(bytes), ACL_REVISION) ||
            !AddAccessAllowedAce(acl, ACL_REVISION, GENERIC_READ | GENERIC_WRITE | SYNCHRONIZE, sid) ||
            !InitializeSecurityDescriptor(&descriptor_, SECURITY_DESCRIPTOR_REVISION) ||
            !SetSecurityDescriptorDacl(&descriptor_, TRUE, acl, FALSE)) return false;
        attributes = {sizeof(attributes), &descriptor_, FALSE};
        return true;
    }
};

bool current_build() {
    wchar_t file[32768]{};
    const auto length = GetModuleFileNameW(nullptr, file, static_cast<DWORD>(std::size(file)));
    if (!length || length >= std::size(file)) return false;
    std::wstring_view name(file, length);
    const auto slash = name.find_last_of(L"\\/");
    if (_wcsicmp(file + (slash == name.npos ? 0 : slash + 1),
                 L"PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe") != 0) return false;
    WIN32_FILE_ATTRIBUTE_DATA attrs{};
    if (!GetFileAttributesExW(file, GetFileExInfoStandard, &attrs)) return false;
    const uint64_t size = (uint64_t(attrs.nFileSizeHigh) << 32) | attrs.nFileSizeLow;
    const auto time = (uint64_t(attrs.ftLastWriteTime.dwHighDateTime) << 32) |
                       attrs.ftLastWriteTime.dwLowDateTime;
    constexpr uint64_t unix_epoch = 116444736000000000;
    return size == 151385088 && time >= unix_epoch && (time - unix_epoch) / 10000000 == 1797003956;
}

std::wstring configuration(HMODULE module) {
    wchar_t file[32768]{};
    const auto length = GetModuleFileNameW(module, file, static_cast<DWORD>(std::size(file)));
    if (!length || length >= std::size(file)) return {};
    std::wstring path(file, length);
    const auto slash = path.find_last_of(L"\\/");
    if (slash == path.npos) return {};
    path.resize(slash + 1);
    return path + L"bindings.json";
}

size_t module_size(HMODULE module) {
    const auto base = reinterpret_cast<ue58::Addr>(module);
    IMAGE_DOS_HEADER dos{};
    IMAGE_NT_HEADERS64 nt{};
    if (!ue58::read_memory(base, &dos, sizeof(dos)) || dos.e_magic != IMAGE_DOS_SIGNATURE ||
        dos.e_lfanew <= 0 || dos.e_lfanew > 0x100000 ||
        !ue58::read_memory(base + dos.e_lfanew, &nt, sizeof(nt)) || nt.Signature != IMAGE_NT_SIGNATURE)
        return 0;
    return nt.OptionalHeader.SizeOfImage;
}

bool quiescent(HMODULE module) {
    const auto bytes = module_size(module);
    if (!bytes) return false;
    for (int attempt = 0; attempt < 100; ++attempt) {
        if (!hook::in_flight.load()) {
            hook::PausedThreads threads;
            if (threads.pause(reinterpret_cast<ue58::Addr>(module), bytes) && !hook::in_flight.load())
                return true;
        }
        Sleep(5);
    }
    return false;
}

DWORD WINAPI initialize(void* data) {
    const auto module = static_cast<HMODULE>(data);
    // ISSUE-10: publish the module identity and the initial lifecycle before the pipe can accept
    // anything, so shutdown/status always read one well-defined state.
    bridge::module_handle.store(module);
    bridge::lifecycle.store(static_cast<int>(bridge::BridgeLifecycle::Ready));
    HANDLE pipe = INVALID_HANDLE_VALUE;
    try {
        CurrentUserSecurity security;
        if (security.setup()) {
            const auto pid = GetCurrentProcessId();
            const auto name = std::wstring(L"\\\\.\\pipe\\pukey_bridge_") + std::to_wstring(pid);
            pipe = CreateNamedPipeW(name.c_str(),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE | FILE_FLAG_OVERLAPPED,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1, 65536, 65536, 0, &security.attributes);
        }
        if (pipe != INVALID_HANDLE_VALUE) {
            bridge::rt.epoch = std::to_string(GetCurrentProcessId()) + "-" + std::to_string(hook::now_us());
            bridge::rt.actions.epoch = bridge::rt.epoch;
            bridge::rt.default_bindings_path = configuration(module);
            const auto bindings = bridge::bindings_file(bridge::rt.default_bindings_path);
            if (!bindings.has("__error")) bridge::load_bindings(bindings, true, true);
            bridge::rt.fingerprint = current_build();
            if (bridge::rt.fingerprint) {
                ue58::image = reinterpret_cast<ue58::Addr>(GetModuleHandleW(nullptr));
                ue58::game_thread = hook::initial_thread();
                if (hook::install(ue58::image + ue58::pe_rva)) {
                    hook::run_on_gt([] {
                        bridge::run_selftest();
                        bridge::rt.next_class_refresh = hook::now_us() + 5000000;
                        return bridge::Json{};
                    });
                }
            }
            bridge::serve_pipe(pipe);
        }
    } catch (...) {}

    hook::trace_enabled.store(false);
    hook::drink_enabled.store(false);
    // ISSUE-10: serve_pipe only returns on the safe path (or when it never became usable). Close the
    // pipe first, then redeploy the image only when both hooks are restored and every thread has
    // provably left the DLL; otherwise keep the module resident but alive for diagnosis.
    if (pipe != INVALID_HANDLE_VALUE) CloseHandle(pipe);
    const bool restored_exec = !hook::had_exec();
    const bool restored_pe = !hook::installed.load();
    if (restored_exec && restored_pe) {
        bool ready = false;
        try { ready = quiescent(module); } catch (...) {}
        if (ready) {
            if (hook::trampoline) VirtualFree(hook::trampoline, 0, MEM_RELEASE);
            FreeLibraryAndExitThread(module, 0);
        }
    }
    // Keep code resident whenever a target can still reach it.
    return 0;
}

} // namespace

bool bridge::try_begin_shutdown(std::string& error_code, std::string& error_msg) {
    // ISSUE-10 step 1: stop accepting new actions before any hook is touched.
    lifecycle.store(static_cast<int>(BridgeLifecycle::ShuttingDown));
    hook::trace_enabled.store(false);
    hook::drink_enabled.store(false);
    error_code.clear();
    error_msg.clear();

    // Step 2: restore the exec hooks on the GameThread and prove none is left patched.
    if (hook::had_exec()) {
        bool restored = false;
        try {
            const auto result = hook::run_on_gt([] { return trace_stop(); });
            restored = !result.error && !result.value.has("__error") && !hook::had_exec();
        } catch (...) {}
        if (!restored) {
            // Never close the pipe: the failure must stay queryable and retryable.
            lifecycle.store(static_cast<int>(BridgeLifecycle::CleanupFailed));
            error_code = "ERR_HOOK_RESTORE_FAILED";
            error_msg = "GameThread could not restore all exec hooks; the pipe stays open for status and retry";
            return false;
        }
    }

    // Step 3: restore the ProcessEvent hook.
    if (hook::installed.load()) {
        bool restored = false;
        try { restored = hook::uninstall(); } catch (...) {}
        if (!restored) {
            lifecycle.store(static_cast<int>(BridgeLifecycle::CleanupFailed));
            error_code = "ERR_HOOK_RESTORE_FAILED";
            error_msg = "ProcessEvent hook could not be restored; the pipe stays open for status and retry";
            return false;
        }
    }

    // Step 4: prove every thread has left the DLL before the caller may end the service loop.
    Sleep(50);
    bool quiet = false;
    try { quiet = quiescent(module_handle.load()); } catch (...) {}
    if (!quiet) {
        lifecycle.store(static_cast<int>(BridgeLifecycle::CleanupFailed));
        error_code = "ERR_QUIESCE_TIMEOUT";
        error_msg = "Could not prove every thread left the bridge; the pipe stays open for status and retry";
        return false;
    }
    return true;
}

extern "C" BOOL WINAPI DllMain(HINSTANCE module, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        const auto worker = CreateThread(nullptr, 0, &initialize, module, 0, nullptr);
        if (!worker) return FALSE;
        CloseHandle(worker);
    }
    return TRUE;
}
