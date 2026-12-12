#pragma once
#include "hook.h"

#include <atomic>
#include <set>
#include <string_view>
#include <tuple>

namespace hook {
inline std::string lower(std::string_view input) {
    std::string result(input);
    for (auto& c : result) if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
    return result;
}
inline bool forbidden(std::string_view key) {
    const auto normalized = lower(key);
    if (normalized.find("drinkdeckbonus") != std::string::npos) return false;
    for (const auto pattern : {"drinkdeck", "candidateglasses", "pendingnextfamskill",
                                "bwoncoinflip", "fixresult", "bcs_bartenderselectglassalgorithm",
                                "bisknowntoplayer", "bisknowntobartender", "drinkdata",
                                "drinkhistory", "temporarilydrawabledrinkcache"}) {
        if (normalized.find(pattern) != std::string::npos) return true;
    }
    return false;
}
} // namespace hook

namespace bridge {

using ue58::Addr;
using ue58::Json;

// Match each occurrence once, even when several slots share the same item.
// A partial mapping cannot prove which cards are selected.
template <typename Indices>
inline std::optional<Indices> discard_indices(Addr selection, std::string_view property,
                                               const std::vector<Addr>& hand) {
    const auto items = ue58::array_objects(selection, property, 32);
    if (!items) return {};
    Indices indices;
    std::vector<bool> mapped(hand.size());
    for (const auto item : *items) {
        for (size_t i = 0; item && i < hand.size(); ++i) {
            if (hand[i] != item || mapped[i]) continue;
            mapped[i] = true;
            indices.emplace_back(i);
            break;
        }
    }
    if (indices.size() != items->size()) return {};
    return indices;
}
inline constexpr auto build_id = "ue58-cl58902052-151385088-1797003956";
inline constexpr size_t max_frame = 4 * 1024 * 1024;

// ISSUE-10: cross-thread lifecycle of the bridge image. ShuttingDown is published before any hook is
// touched, so a client can never observe a half-restored bridge as ready; CleanupFailed keeps the
// pipe alive for status queries and a retried shutdown instead of tearing it down.
enum class BridgeLifecycle : int { Ready = 0, ShuttingDown = 1, CleanupFailed = 2 };
inline std::atomic<int> lifecycle{static_cast<int>(BridgeLifecycle::Ready)};
inline std::atomic<HMODULE> module_handle{nullptr};
inline std::string_view lifecycle_name(int state) {
    if (state == static_cast<int>(BridgeLifecycle::ShuttingDown)) return "shutting_down";
    if (state == static_cast<int>(BridgeLifecycle::CleanupFailed)) return "cleanup_failed";
    return "ready";
}
inline const Json empty_object = Json::Object{};
inline const Json capabilities = Json::Array{"snapshot_v2", "discard", "modal",
                                              "drink_events", "semantic_actions"};
inline constexpr std::string_view action_names[]{
    "confirm_board", "reroll_board", "play_card", "skip_trick", "select_glass",
    "accept_trick", "change_trick", "discard", "confirm_discard", "dismiss_modal",
    "coin_flip", "wait", "handback"
};
inline bool known_action(std::string_view a) {
    return std::find(std::begin(action_names), std::end(action_names), a) != std::end(action_names);
}
inline Json error(std::string_view code, std::string_view msg, Json detail = Json::Object{}) {
    return {{"__error", code}, {"message", msg}, {"detail", std::move(detail)}};
}
inline Json task_result(hook::TaskResult r) {
    if (!r.error) return std::move(r.value);
    if (std::string_view(r.error) == "ERR_OUTCOME_UNKNOWN")
        return error(r.error, "GameThread task started and its completion is pending");
    return error(r.error, "GameThread did not complete the task within 2500 ms");
}

struct Binding {
    std::string klass;
    std::string function;
    std::string target;
    Json parameters = Json::Object{};
    bool verified{};
    std::string enabled_widget;
    Json json() const {
        Json result{{"class", klass}, {"func", function}, {"target", target},
                    {"params", parameters}, {"verified", verified}};
        if (!enabled_widget.empty()) result["enabled_widget"] = enabled_widget;
        return result;
    }
};
struct Bindings {
    std::map<std::string, Binding, std::less<>> values;
    Json json() const {
        Json out = Json::Object{};
        for (const auto& [action, b] : values) out[action] = b.json();
        return out;
    }
};

// ISSUE-08: one capability record for auto-closing a modal. state_reader.cpp derives the public
// "dismissable" flag from it and actions_rt.cpp executes exactly the receiver/function it names, so
// the snapshot, the gate and the real ProcessEvent call can no longer disagree.
struct ModalDismissTarget {
    Addr receiver{};
    Addr fn{};
    bool ready{};
    bool exiting{};
    bool supported{}; // 是否属于已登记且安全可自动关闭的模态类
};

struct ActionEntry {
    Json result;
    Json before;
    std::string action;
    std::string match;
    int64_t started_us{};
    uint64_t sequence{};
};
struct ActionCache {
    static constexpr size_t limit = 16384;
    std::string epoch;
    std::unordered_map<std::string, ActionEntry> values;
    // Settled IDs in submission order. Pending entries only live in values.
    std::deque<std::string> order;
    uint64_t next_sequence{};

    ActionEntry* find(std::string_view e, const std::string& id) {
        if (e != epoch) return nullptr;
        const auto it = values.find(id);
        return it == values.end() ? nullptr : &it->second;
    }
    ActionEntry* reserve(std::string_view e, const std::string& id, ActionEntry entry) {
        if (e != epoch || values.contains(id)) return nullptr;
        if (values.size() >= limit) {
            if (order.empty()) return nullptr;
            values.erase(order.front());
            order.pop_front();
        }
        entry.sequence = ++next_sequence;
        const auto [it, inserted] = values.emplace(id, std::move(entry));
        return inserted ? &it->second : nullptr;
    }
    void settle(ActionEntry& entry) {
        entry.action.clear();
        entry.before = {};
        const auto& id = entry.result.get("action_id").str();
        if (order.empty() || values.at(order.back()).sequence < entry.sequence) {
            order.push_back(id);
            return;
        }
        // A delayed action can finish after later submissions have already settled.
        const auto position = std::lower_bound(order.begin(), order.end(), entry.sequence,
            [&](const auto& key, uint64_t sequence) { return values.at(key).sequence < sequence; });
        order.insert(position, id);
    }
};

struct World {
    Addr game{}, progress{}, director{}, board{}, hand_widget{}, menu_root{}, actor_selection{};
    Addr player{}, bartender{}, active_modal{}, status_check{}, discard_selection{};
    Addr choice_widget{}, coin_flip_widget{}, drink_board{};
    // ISSUE-08: the validated dismissal capability of active_modal (see resolve_modal_dismiss).
    // It is mirrored into the internal decision interaction so a capability change advances
    // decision_revision even when the modal instance itself stays the same.
    bool modal_dismissable{};
    // ISSUE-02: the GA that owns choice_widget for the current phase (ga_play_board or
    // ga_suggest_rules). A choice widget without this owner is never pressed.
    Addr choice_owner{};
    Addr ga_play_board{}, ga_select_trick{}, ga_select_glass{}, ga_suggest_rules{};
    std::vector<Addr> glasses;
    std::vector<Addr> hand;
    bool modal_scan_complete = false;
    // ISSUE-07: several overlapping modal layers and no provable (z-order) stack top. The upper layer
    // is then never closed blindly and ordinary input keeps failing closed.
    bool modal_ambiguous = false;
    std::string modal_scan_failed_class;
    bool choice_ambiguous = false; // Several distinct live WB_Choise_C candidates in this phase.
    bool choice_exiting = false;   // The resolved choice widget is off screen or fading out.
    // ISSUE-03: tri-state readiness of the real input controls behind the five choice/coin
    // actions. std::nullopt means "not decidable" and is never treated as ready.
    std::optional<bool> choice_left_ready;  // NavButtonLeft of choice_widget (reroll/change).
    std::optional<bool> choice_right_ready; // NavButtonRight of choice_widget (confirm/accept).
    std::optional<bool> coin_flip_ready;    // The button actually pressed on WB_CoinFlip_C.
    // ISSUE-04: hand panel ownership and the real input readiness behind play_card / skip_trick.
    // A SelectTrick GA may only be dispatched against the hand panel it actually owns, and never
    // while the skill-cancel or discard sub-state is active or the panel is leaving.
    Addr trick_owner{};        // The active GA_MainGameState_SelectTrickCard_C.
    Addr hand_panel{};         // The WB Cards / BCS_HandCardsWidget instance owned by trick_owner.
    bool hand_panel_ambiguous = false; // Several distinct on-screen panels in this phase.
    bool hand_panel_exiting = false;   // The owned panel is off screen or fading out.
    bool trick_cancel_active = false;  // MainGameSubsystem.TrickCancelSkillItem != 0.
    std::optional<bool> play_card_ready;  // Tri-state pressability of the card interaction.
    std::optional<bool> skip_trick_ready; // Tri-state pressability of the skip/battle-start input.
    // ISSUE-05: select_glass is really two sub-states. "drink" is the normal drink selection while
    // "skill_target" means an active skill (TrickCancelSkillItem) is waiting for a target glass.
    std::string select_glass_mode;
    // ISSUE-05: a real input block (event scene or Bacchus.Ability.InputBlocked) is independent from
    // the skill-target convenience and must never be overridden by it.
    bool explicit_input_blocked = false;
    // ISSUE-06: the discard confirm control (the hand panel's confirm/discard button) and the raw
    // BCS_HandDiscardSelection::CanConfirm() verdict. A definite false is never overridden by a
    // matching selected count, and an undecidable button never confirms.
    std::optional<bool> discard_confirm_ready;
    std::optional<bool> discard_can_confirm_raw;
};
struct Snapshot {
    Json value;
    World world;
};
// P0-1: one GameThread-owned latch records the interaction that was last submitted to the game.
// A later request with a different action_id must not reach ProcessEvent while this interaction
// (or the UI instance it pressed) is still animating out.
struct InteractionLatch {
    bool active{};          // Set immediately before the first real ProcessEvent.
    std::string action_id;  // Request that owns the interaction; only it may be re-queried.
    std::string action;
    std::string match_id;
    std::string phase;
    ue58::Handle owner{};   // 被调用的目标 UObject 句柄 (idx, ser, ptr)
    uint64_t deal_seq{};
    uint64_t revision{};
    int64_t started_us{};
    bool terminal_unknown{}; // 若超时结果未知，禁止在旧交互退场前再对同一实例提交
};
struct Runtime {
    // All members below except epoch and initial configuration are owned by the GameThread.
    std::string epoch;
    std::wstring default_bindings_path;
    Json selftest = Json::Array{};
    int pe_index = -1;
    int object_count = 0;
    bool selftested = false;
    bool l2 = false;
    bool fingerprint = false; // Set by the initialization thread before installing the hook.
    Bindings bindings;
    ActionCache actions;
    InteractionLatch latch;
    std::map<std::string_view, ue58::Handle, std::less<>> singletons;
    ULONGLONG next_world_scan{}, next_modal_scan{};
    std::vector<ue58::Handle> modal_candidates;
    bool modal_candidates_complete = false;
    // ISSUE-02: every live phase GA, so multiple owned WB_Choise_C instances stay visible to the
    // 250 ms world scan instead of collapsing into one cached singleton.
    std::vector<ue58::Handle> ga_play_board_candidates;
    std::vector<ue58::Handle> ga_suggest_rules_candidates;
    // ISSUE-04: every live SelectTrick GA, so the hand panel owner is resolved from the phase
    // candidates instead of one cached singleton.
    std::vector<ue58::Handle> ga_select_trick_candidates;
    std::optional<std::pair<int, ue58::Handle>> selected_glass_player, selected_glass_bartender;
    std::set<std::tuple<bool, Addr, std::optional<double>>> drink_signatures;
    std::string active_drink_action_id;
    uint64_t active_drink_deal_seq{};
    bool in_game = false;
    std::deque<Json> drink_events;
    std::map<std::string, Json> consumed_degrees;
    uint64_t event_seq{}, match_seq{}, deal_seq{}, revision{};
    std::optional<ue58::Handle> board_handle;
    std::string phase;
    Json decision;
    Json public_menu;
    // ISSUE-14: the menu confirmed in play_board is handed over to the immediately following
    // shuffle batch only. The flag is cleared as soon as it is consumed, so no stale menu can
    // survive into a later round or a match without a preceding confirmation.
    bool public_menu_carry_to_shuffle = false;
    // ISSUE-14: the 750 ms callback association is per deal and owned by the GameThread. It used to
    // be a process-level static, so a new deal inherited the previous deal's timestamps.
    uint64_t last_drink_us[2]{};
    double last_drink_degree[2]{};
    std::string last_drink_key[2];
    int64_t next_class_refresh{};
};
inline Runtime rt;
bool hand_widget_on_screen(Addr widget);
// ISSUE-03: strict readiness probe for the real UMG control behind an action (enabled, hit
// testable, and reachable from a top level UserWidget that is in the viewport). std::nullopt
// means "not decidable" and must never be treated as ready.
std::optional<bool> widget_input_ready(Addr control, Addr owner_widget = 0);
// ISSUE-03: true when the widget is gone, not a UserWidget, off screen, playing its fade-out
// animation or already transparent; a widget that is leaving must never receive input.
bool widget_is_exiting(Addr widget);
// ISSUE-08: the single registry of auto-closable modal classes. Returns supported=true only for a
// tutorial/tips instance with a reflection-verified zero-argument close entry, and ready=true only
// when that entry is currently pressable and the window is not already leaving.
ModalDismissTarget resolve_modal_dismiss(Addr modal_obj, std::string_view kind);
// ISSUE-02 call sites: same probe, kept as an alias of widget_is_exiting.
bool choice_widget_exiting(Addr widget);
// Tri-state viewport probe used by the interaction latch: std::nullopt means "not a widget or
// not decidable", false means the widget has certainly left the screen.
std::optional<bool> widget_in_viewport(Addr widget);
bool run_selftest();
void receive_drink(Addr self, Addr fn, Addr params);
// ISSUE-07: refresh_modals forces a modal rescan even inside the 250 ms cache window, so execute()
// never judges a request against stale modal evidence.
Snapshot snapshot(int64_t after_event, bool refresh_modals = false);
Json inspect(const Json& params, bool dev);
Json execute(const Json& params, bool spend_session, bool dev);
Json action_status(const Json& params);
Json invoke(const Json& params);
Json load_bindings(const Json& body, bool dev, bool trusted = false);
Json trace_start(const Json& params);
Json trace_stop();
Json bindings_file(const std::wstring& path);
void serve_pipe(HANDLE pipe);
// ISSUE-10: the single shutdown entry. On failure the lifecycle becomes CleanupFailed, the pipe is
// kept open, and a later call may retry the remaining restoration steps.
bool try_begin_shutdown(std::string& error_code, std::string& error_msg);

} // namespace bridge
