#include "bridge_state.h"

#include <filesystem>
#include <fstream>
#include <initializer_list>
#include <span>

namespace bridge {
namespace {

namespace ue = ue58;
constexpr auto pending_confirm_us = 20000000;

// ISSUE-04: live property reads for the hand-panel sub-state. Reading through reflection keeps the
// pre-commit recheck independent from the cached snapshot.
Json read_prop(Addr p, std::string_view key) {
    if (!p || hook::forbidden(key)) return {};
    return ue::ReadProperty(p, key);
}
bool live_discard_mode(Addr hand_widget) {
    if (!hand_widget) return false;
    const auto self = ue::object(hand_widget);
    const auto p = self ? ue::FindProperty(self->klass, "bDiscardMode") : std::nullopt;
    return p && ue::read_value(hand_widget, *p).flag();
}
// ISSUE-06: read a reflected pure getter (for example CanConfirm) straight from the live object so
// the pre-commit recheck never trusts the cached snapshot.
Json read_getter(Addr p, std::string_view function) {
    const auto self = ue::object(p);
    const auto fn = self ? ue::FindFunction(self->klass, function) : 0;
    const auto sig = fn ? ue::signature(fn) : std::optional<ue::Signature>{};
    if (!sig || sig->params.size() != 1 || !(sig->params.front().flags & ue::cpf_return)) return {};
    const auto call = ue::InvokeUFunction(p, fn, empty_object, rt.pe_index, true);
    return call.error ? Json{} : call.value.get("ret");
}
std::string normalize(std::string_view a, const Json& args, std::string_view phase) {
    if (a == "change_menu") return "reroll_board";
    if (a == "card") return "play_card";
    if (a == "glass") return "select_glass";
    if (a == "skip") {
        if (phase == "play_board") return "confirm_board";
        if (phase == "select_trick") return "skip_trick";
        if (phase == "suggest_rules") return "accept_trick";
        return {};
    }
    if (a == "choose") {
        auto option = args.get("option").str();
        if (option.empty()) option = args.get("id").str();
        if (phase == "suggest_rules" && option == "accept") return "accept_trick";
        if (phase == "suggest_rules" && option == "change") return "change_trick";
        if (phase == "play_board" && option == "confirm") return "confirm_board";
        if (phase == "play_board" && (option == "reroll" || option == "change")) return "reroll_board";
        return {};
    }
    return std::string(a);
}
std::string_view phase_for(std::string_view action) {
    if (action == "reroll_board" || action == "confirm_board") return "play_board";
    if (action == "play_card" || action == "skip_trick") return "select_trick";
    if (action == "select_glass") return "select_glass";
    if (action == "accept_trick" || action == "change_trick") return "suggest_rules";
    if (action == "discard" || action == "confirm_discard") return "discard";
    if (action == "coin_flip") return "coin_flip";
    return {};
}
Json outcome(const std::string& id, const char* status, const char* confirm, Json reason = {},
             int64_t spent = 0, Json detail = Json::Object{}) {
    return {{"action_id", id}, {"status", status}, {"confirm", confirm},
            {"reason", std::move(reason)}, {"spent", spent}, {"detail", std::move(detail)}};
}

bool limited_identifier(const Json& value, size_t limit = 128) {
    return value.string() && !value.str().empty() && value.str().size() <= limit &&
           value.str().find('\0') == std::string::npos;
}
bool binding_targets(std::string_view target) {
    constexpr std::string_view targets[]{"hand_widget", "discard_selection", "actor_selection", "modal", "menu_root",
                                          "game", "director", "board", "glass",
                                          "choice_widget", "coin_flip_widget",
                                          "ga_play_board", "ga_select_trick",
                                          "ga_select_glass", "ga_suggest_rules"};
    return std::find(std::begin(targets), std::end(targets), target) != std::end(targets);
}
bool binding_placeholder(std::string_view text) {
    constexpr std::string_view supported[]{"$idx", "$slot", "$glass", "$card", "$option",
                                            "$target", "$target_glass", "$player"};
    return std::find(std::begin(supported), std::end(supported), text) != std::end(supported);
}
bool approved_play(std::string_view action, const Binding& binding) {
    // ISSUE-06: the reflected hand panel entry HandleDiscardCardSelected is whitelisted next to the
    // legacy selection-model Toggle so bindings.json can migrate without a dev recalibration. The
    // parameter name is verified by reflection at call time, so only the "$card" template matters.
    if (action == "discard")
        return (binding.klass == "BCS_HandDiscardSelection" && binding.target == "discard_selection" &&
                binding.function == "Toggle" && binding.parameters.obj().size() == 1 &&
                binding.parameters.get("Item") == Json("$card")) ||
               (binding.klass == "BCS_HandCardsWidget" && binding.target == "hand_widget" &&
                binding.function == "HandleDiscardCardSelected" &&
                binding.parameters.obj().size() == 1 &&
                binding.parameters.obj().begin()->second == Json("$card"));
    if (action == "confirm_discard")
        return binding.klass == "BCS_HandCardsWidget" && binding.target == "hand_widget" &&
               binding.function == "ConfirmDiscard" && binding.parameters.obj().empty();
    if (action == "select_glass")
        return (binding.klass == "BCS_Glass" && binding.target == "glass" &&
                binding.function == "Select" && binding.parameters.obj().size() == 1 &&
                binding.parameters.obj().begin()->second == Json("$player")) ||
               (binding.klass == "GA_MainGameState_SelectGlassPlayer_C" &&
                binding.target == "ga_select_glass" && binding.function == "OnGlassSelected" &&
                binding.parameters.obj().size() == 1 &&
                binding.parameters.obj().begin()->second == Json("$glass")) ||
               (binding.klass == "BCS_ActorSelectionSubsystem" && binding.target == "actor_selection" &&
                binding.function == "HandleActorClicked" && binding.parameters.obj().size() == 1 &&
                binding.parameters.obj().begin()->second == Json("$glass"));
    if (action == "dismiss_modal")
        return binding.klass == "WB_TutorialDialog_C" && binding.target == "modal" &&
               binding.function == "Confirm" && binding.parameters.obj().empty();
    if (action == "confirm_board")
        // ISSUE-02: only the owned WB_Choise_C right button is a normal-mode path; the drink-table
        // GA::Accept shortcut is no longer whitelisted.
        return binding.klass == "WB_Choise_C" && binding.target == "choice_widget" &&
               binding.function == "BndEvt__WB_Choise_NavButtonRight_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature" &&
               binding.parameters.obj().empty();
    if (action == "reroll_board")
        // ISSUE-02: likewise only the owned WB_Choise_C left button; GA::Reroll is rejected.
        return binding.klass == "WB_Choise_C" && binding.target == "choice_widget" &&
               binding.function == "BndEvt__WB_Choise_NavButtonLeft_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature" &&
               binding.parameters.obj().empty();
    if (action == "play_card")
        return binding.klass == "GA_MainGameState_SelectTrickCard_C" && binding.target == "ga_select_trick" &&
               binding.function == "OnSelected_Card" && binding.parameters.obj().size() == 1 &&
               binding.parameters.obj().begin()->second == Json("$card");
    if (action == "skip_trick")
        return binding.klass == "GA_MainGameState_SelectTrickCard_C" && binding.target == "ga_select_trick" &&
               binding.function == "On Battle Start" && binding.parameters.obj().empty();
    if (action == "accept_trick")
        return binding.klass == "WB_Choise_C" && binding.target == "choice_widget" &&
               binding.function == "BndEvt__WB_Choise_NavButtonRight_K2Node_ComponentBoundEvent_6_OnPressedEvent__DelegateSignature" &&
               binding.parameters.obj().empty();
    if (action == "change_trick")
        return binding.klass == "WB_Choise_C" && binding.target == "choice_widget" &&
               binding.function == "BndEvt__WB_Choise_NavButtonLeft_K2Node_ComponentBoundEvent_7_OnPressedEvent__DelegateSignature" &&
               binding.parameters.obj().empty();
    if (action == "coin_flip")
        return binding.klass == "WB_CoinFlip_C" && binding.target == "coin_flip_widget" &&
               binding.function == "BndEvt__WB_CoinFlip_Button_24_K2Node_ComponentBoundEvent_0_OnButtonPressedEvent__DelegateSignature" &&
               binding.parameters.obj().empty();
    return false;
}
std::optional<size_t> index(const Json& value, size_t limit) {
    if (!value.integer() || value.i64() < 0 || static_cast<uint64_t>(value.i64()) >= limit) return {};
    return static_cast<size_t>(value.i64());
}
bool list_contains(const Json& list, const Json& value) {
    return list.array() && std::find(list.arr().begin(), list.arr().end(), value) != list.arr().end();
}
Addr binding_object(const Binding& b, const World& w, size_t slot) {
    // ISSUE-02: a choice widget without a live, unambiguous, still-interactive owner is never a
    // valid receiver, even if it still passes the class and viewport checks.
    if (b.target == "choice_widget" &&
        (!w.choice_widget || !w.choice_owner || w.choice_ambiguous || w.choice_exiting ||
         choice_widget_exiting(w.choice_widget))) return 0;
    // ISSUE-04: the SelectTrick GA is only a valid receiver while it owns the live, unambiguous hand
    // panel and no skill-cancel sub-state has taken the input surface away.
    if (b.target == "ga_select_trick" &&
        (!w.trick_owner || !w.hand_panel || w.hand_panel_ambiguous || w.hand_panel_exiting ||
         w.trick_cancel_active || widget_is_exiting(w.hand_panel))) return 0;
    Addr obj = 0;
    if (b.target == "hand_widget") obj = w.hand_widget;
    else if (b.target == "discard_selection") obj = w.discard_selection;
    else if (b.target == "actor_selection") obj = w.actor_selection;
    else if (b.target == "modal") obj = w.active_modal;
    else if (b.target == "menu_root") obj = w.menu_root;
    else if (b.target == "game") obj = w.game;
    else if (b.target == "director") obj = w.director;
    else if (b.target == "board") obj = w.board;
    else if (b.target == "glass" && slot < w.glasses.size()) obj = w.glasses[slot];
    else if (b.target == "choice_widget") obj = w.choice_widget;
    else if (b.target == "coin_flip_widget") obj = w.coin_flip_widget;
    else if (b.target == "ga_play_board") obj = w.ga_play_board;
    else if (b.target == "ga_select_trick") obj = w.ga_select_trick;
    else if (b.target == "ga_select_glass") obj = w.ga_select_glass;
    else if (b.target == "ga_suggest_rules") obj = w.ga_suggest_rules;
    if ((b.target == "hand_widget" || b.target == "discard_selection") &&
        !hand_widget_on_screen(w.hand_widget)) return 0;
    return ue::is_instance(obj, ue::FindClass(b.klass)) ? obj : 0;
}
std::optional<Json> parameters_for(const Binding& b, const World& w, const Json& args,
                                    size_t card, size_t slot) {
    Json values = Json::Object{};
    const auto target = index(args.get("target"), w.glasses.size());
    for (const auto& [name, value] : b.parameters.obj()) {
        const auto& token = value.str();
        Json resolved = value;
        if (token == "$idx" && card < w.hand.size()) resolved = card;
        else if (token == "$card" && card < w.hand.size()) resolved = ue::handle_json(w.hand[card]);
        else if (token == "$slot" && slot < w.glasses.size()) resolved = slot;
        else if (token == "$glass" && slot < w.glasses.size()) resolved = ue::handle_json(w.glasses[slot]);
        else if (token == "$option") resolved = args.get("option");
        else if (token == "$target" && target) resolved = *target;
        else if (token == "$target_glass" && target) resolved = ue::handle_json(w.glasses[*target]);
        else if (token == "$player" && w.player) resolved = ue::handle_json(w.player);
        else if (token.starts_with('$')) return {};
        if (token.starts_with('$') && resolved.null()) return {};
        values[name] = std::move(resolved);
    }
    return values;
}

std::optional<int64_t> paid(const Json& before, const Json& after) {
    const auto& from = before.get("me").get("coins");
    const auto& to = after.get("me").get("coins");
    if (!from.integer() || !to.integer() || from.i64() < 0 || to.i64() < 0) return {};
    return std::max<int64_t>(0, from.i64() - to.i64());
}
// ISSUE-05: the public glass row submitted for this action, or an empty object when it is absent.
const Json& public_glass(const Json& state, const Json& slot) {
    static const Json missing;
    if (!slot.integer()) return missing;
    for (const auto& glass : state.get("glasses").arr())
        if (glass.get("slot") == slot) return glass;
    return missing;
}
// ISSUE-09: the entry detail always carries the lifecycle flags. The detail object is materialised
// on demand so a missing or non-object detail never reaches std::get<Object>.
Json& ensure_detail(ActionEntry& entry) {
    if (!entry.result.get("detail").object()) entry.result["detail"] = Json::Object{};
    return entry.result["detail"];
}
// ISSUE-09: "next_ready"/"ui_exited" mirror the live interaction latch. They are refreshed right
// before the result leaves the bridge, so a caller can never mistake "the business effect landed"
// for "the old UI has left and the next interaction may start".
void sync_latch_detail(ActionEntry& entry) {
    const bool holding = rt.latch.active &&
        rt.latch.action_id == entry.result.get("action_id").str();
    Json& detail = ensure_detail(entry);
    detail["next_ready"] = !holding;
    detail["ui_exited"] = !holding;
}
bool phase_in(const Json& state, std::initializer_list<std::string_view> allowed) {
    const auto& phase = state.get("phase");
    if (!phase.string()) return false;
    const std::string_view current{phase.str()};
    return std::find(allowed.begin(), allowed.end(), current) != allowed.end();
}
void update_action(ActionEntry& a, const Json& frame) {
    if (a.result.get("confirm") != Json("unknown") || a.action.empty()) return;
    const auto& state = frame.get("state");
    const auto& pre = a.before.get("state");
    const auto& context = frame.get("context");
    const auto& before_ctx = a.before.get("context");
    if (!state.object()) return;
    const bool same_match = context.get("match_id") == Json(a.match);
    if (const auto spent = paid(pre, state); same_match && spent && *spent > a.result.get("spent").i64())
        a.result["spent"] = *spent;
    const auto spent = a.result.get("spent").i64();
    const bool hand_smaller = state.get("hand").array() && pre.get("hand").array() &&
                              state.get("hand").arr().size() < pre.get("hand").arr().size();
    bool confirmed = false;
    const auto& name = a.action;
    // ISSUE-09: actions that stay strictly inside one deal require the same deal_id; select_glass
    // validates its own drink_events against deal_before (so drinking the final glass of a deal
    // still confirms even if the board immediately starts the next deal).
    const bool in_deal = name == "play_card" || name == "discard" ||
                         name == "confirm_discard" || name == "reroll_board";
    const auto& deal_before = before_ctx.get("deal_id");
    bool same_deal = !in_deal || deal_before.null() || context.get("deal_id") == deal_before;
    if (name == "confirm_board")
        // ISSUE-09: only the board being left for a documented table successor counts. An unrelated
        // transition (or "other"/null) is never business evidence.
        confirmed = pre.get("phase") == Json("play_board") &&
                    phase_in(state, {"shuffle", "select_trick", "select_glass", "coin_flip",
                                     "suggest_rules", "discard"});
    else if (name == "skip_trick")
        confirmed = pre.get("phase") == Json("select_trick") &&
                    phase_in(state, {"select_glass", "play_board", "shuffle", "suggest_rules",
                                     "coin_flip", "post_game"});
    else if (name == "coin_flip")
        confirmed = pre.get("phase") == Json("coin_flip") &&
                    phase_in(state, {"play_board", "shuffle", "select_trick", "select_glass",
                                     "suggest_rules"});
    else if (name == "reroll_board") {
        const auto& prev = pre.get("change").get("free_used");
        const auto& next = state.get("change").get("free_used");
        const bool rerolls = prev.integer() && next.integer() && next.i64() > prev.i64();
        confirmed = rerolls || (state.get("menu").array() && state.get("menu") != pre.get("menu"));
    } else if (name == "play_card")
        confirmed = hand_smaller || state.get("phase") == Json("select_glass");
    else if (name == "select_glass") {
        // ISSUE-05: confirm each sub-state on its own evidence. A plain phase change is no longer
        // accepted, because an unrelated transition can happen while the pick is still in flight.
        const auto& detail = a.result.get("detail");
        const auto gmode = detail.get("glass_mode").str();
        const bool skill_target = gmode == "skill_target" ||
            (gmode.empty() && list_contains(pre.get("effects"), "skill_target"));
        const auto& before_glass = public_glass(pre, detail.get("submitted_slot"));
        const auto& after_glass = public_glass(state, detail.get("submitted_slot"));
        const bool destroyed_now =
            !before_glass.get("destroyed").flag() && after_glass.get("destroyed").flag();
        if (skill_target) {
            const bool mode_ended = !list_contains(state.get("effects"), "skill_target");
            const bool card_consumed =
                !pre.get("card_selected").null() && state.get("card_selected").null();
            const bool degree_published =
                after_glass.get("deg").number() && !before_glass.get("deg").number();
            const bool blessings_changed = before_glass.get("blessings").integer() &&
                after_glass.get("blessings").integer() &&
                before_glass.get("blessings") != after_glass.get("blessings");
            confirmed = mode_ended || card_consumed || degree_published || destroyed_now ||
                blessings_changed;
        } else {
            const auto& events = state.get("drink_events").arr();
            const bool receipt = std::any_of(events.begin(), events.end(), [&](const auto& event) {
                return event.get("action_id") == a.result.get("action_id") &&
                       event.get("slot") == detail.get("submitted_slot") &&
                       event.get("actor") == Json("player") &&
                       event.get("deal_id") == before_ctx.get("deal_id");
            });
            // The target glass itself must show the drink: a new drink degree source, or a glass
            // that broke before the selection completed.
            const bool same_deal_glass = deal_before.null() || context.get("deal_id") == deal_before;
            const bool drank = same_deal_glass && after_glass.get("deg_source") == Json("drink") &&
                before_glass.get("deg_source") != Json("drink");
            confirmed = receipt || drank || (same_deal_glass && destroyed_now);
            if (!same_deal_glass && !receipt) same_deal = false;
        }
    }
    else if (name == "accept_trick") {
        // ISSUE-09: the offered trick must really be taken over, or the rules dialog must be left
        // for a documented successor without any coin charge.
        const auto& accepted_trick = state.get("fam").get("trick");
        const bool taken = accepted_trick.integer() &&
            accepted_trick == pre.get("prompt").get("trick") &&
            accepted_trick != pre.get("fam").get("trick");
        const bool moved_on = spent == 0 &&
            phase_in(state, {"play_board", "shuffle", "select_trick", "select_glass", "coin_flip"});
        confirmed = taken || moved_on;
    } else if (name == "change_trick") {
        // ISSUE-09: a coin charge alone is NOT success: when only the fee was taken and the offered
        // trick never changed, the outcome stays unproven (and finally "unknown").
        const auto& next_trick = state.get("prompt").get("trick");
        const auto& old_trick = pre.get("prompt").get("trick");
        const bool prompt_changed = next_trick.integer() && old_trick.integer() &&
                                    next_trick != old_trick;
        const auto& fam_trick = state.get("fam").get("trick");
        const bool fam_changed = fam_trick.integer() && pre.get("fam").get("trick").integer() &&
                                 fam_trick != pre.get("fam").get("trick");
        const bool moved_on = pre.get("phase") == Json("suggest_rules") &&
            phase_in(state, {"play_board", "select_trick", "shuffle", "select_glass"});
        confirmed = prompt_changed || fam_changed || moved_on;
    }
    else if (name == "discard") {
        const auto& after = state.get("discard").get("selected");
        const auto& desired = a.result.get("detail").get("selected_indices");
        confirmed = after.array() && desired.array() &&
            std::all_of(desired.arr().begin(), desired.arr().end(),
                        [&](const auto& i) { return list_contains(after, i); });
    }
    else if (name == "confirm_discard") {
        // ISSUE-06: the hand must really shrink, the discard model must be gone and the phase must
        // provably have left "discard" before this interaction counts as complete.
        confirmed = hand_smaller && state.get("discard").null() &&
                    state.get("phase") != Json("discard");
    }
    else if (name == "dismiss_modal") {
        // ISSUE-09: only the original window really vanishing (or being replaced) is evidence.
        const auto& before_modal_id = pre.get("modal").get("modal_id");
        confirmed = !before_modal_id.null() &&
                    state.get("modal").get("modal_id") != before_modal_id;
    }
    const auto max_spend = a.result.get("detail").get("expected_cost").i64();
    if (same_match && same_deal && confirmed && spent <= max_spend) {
        a.result["confirm"] = "applied";
        a.result["reason"] = {};
        Json& detail = ensure_detail(a);
        detail["business_applied"] = true;
        detail["terminal"] = true;
        rt.actions.settle(a);
        return;
    }
    // ISSUE-09: every unsatisfied terminal condition records that this entry is final, so no later
    // weak heuristic (a plain phase move, a coin drop, a local predicate) may upgrade it.
    const char* reason = nullptr;
    if (!same_match || !same_deal) reason = "outcome_unknown";
    else if (spent > max_spend) reason = "cost_changed";
    else if (hook::now_us() - a.started_us > pending_confirm_us) reason = "outcome_unknown";
    else return;
    a.result["reason"] = reason;
    Json& detail = ensure_detail(a);
    detail["business_applied"] = false;
    detail["terminal"] = true;
    rt.actions.settle(a);
}

// P0-1: refresh the interaction latch from the live frame. The latch is only released once the
// old interaction is provably over; an unknown timeout keeps it held until the old UI leaves.
void refresh_latch(const Snapshot& snap) {
    auto& latch = rt.latch;
    if (!latch.active) return;
    bool applied = false;
    if (auto* entry = rt.actions.find(rt.epoch, latch.action_id)) {
        // Replay the journal window so a late confirmation (for example a drink event) is seen.
        if (!entry->action.empty())
            update_action(*entry, snapshot(entry->before.get("context").get("last_event_id").i64()).value);
        applied = entry->result.get("confirm") == Json("applied");
        // The submitted call timed out with an unknown outcome: never press the same instance again
        // until the old UI is gone or the match/phase moved on.
        if (entry->result.get("reason") == Json("outcome_unknown")) latch.terminal_unknown = true;
    }
    const auto& context = snap.value.get("context");
    const auto& state = snap.value.get("state");
    const auto owner = ue::resolve(latch.owner);
    // Release only on positive evidence that the old interaction can no longer consume input.
    bool release = false;
    // (a) another match, or a new deal, started
    if (rt.deal_seq != latch.deal_seq ||
        (context.get("match_id").string() && context.get("match_id").str() != latch.match_id))
        release = true;
    // (b) the pressed receiver was destroyed, or its widget already left the viewport
    else if (!owner) release = true;
    else if (const auto visible = widget_in_viewport(owner); visible && !*visible) release = true;
    // (c) the phase moved past the old interaction (ignore transient null phase)
    else if (state.object() && state.get("phase").string() && state.get("phase").str() != latch.phase)
        release = true;
    // (d) a same-phase repeatable interaction reached a confirmed, newly interactive round
    else if (!latch.terminal_unknown && applied && rt.revision > latch.revision &&
             state.object() && !state.get("input_locked").flag() && !state.get("menu_locked").flag() &&
             (latch.action == "reroll_board" || latch.action == "change_trick" ||
              latch.action == "discard" || latch.action == "play_card" || latch.action == "select_glass"))
        release = true;
    if (release) latch = InteractionLatch{};
}

bool pattern_is_valid(const Json& p) {
    return limited_identifier(p, 96);
}
bool glob(std::string_view p, std::string_view s) {
    size_t i = 0, j = 0, star = std::string_view::npos, used = 0;
    while (j < s.size()) {
        if (i < p.size() && (p[i] == '?' || p[i] == s[j])) { ++i; ++j; }
        else if (i < p.size() && p[i] == '*') { star = i++; used = j; }
        else if (star != std::string_view::npos) { i = star + 1; j = ++used; }
        else return false;
    }
    while (i < p.size() && p[i] == '*') ++i;
    return i == p.size();
}
bool any_match(const Json& patterns, std::string_view value) {
    for (const auto& p : patterns.arr()) if (glob(p.str(), value)) return true;
    return false;
}

} // namespace

Json bindings_file(const std::wstring& path) {
    std::ifstream stream(std::filesystem::path(path), std::ios::binary | std::ios::ate);
    if (!stream) return error("ERR_NOT_FOUND", "Bindings file could not be opened");
    const auto size = stream.tellg();
    if (size < 0 || size > static_cast<std::streamoff>(max_frame))
        return error("ERR_PROTO", "Bindings file exceeds the frame limit");
    std::string bytes(static_cast<size_t>(size), '\0');
    stream.seekg(0);
    if (!stream.read(bytes.data(), static_cast<std::streamsize>(bytes.size())))
        return error("ERR_PROTO", "Bindings file could not be read");
    try {
        auto root = mini::parse(bytes);
        if (root.has("bindings")) return Json(root.get("bindings"));
        return root;
    } catch (const std::invalid_argument&) {
        return error("ERR_PROTO", "Bindings file is not valid JSON");
    }
}

Json load_bindings(const Json& body, bool dev, bool trusted) {
    if (!body.object() || body.obj().size() > 32)
        return error("ERR_PROTO", "Expected a bounded object of semantic bindings");
    Bindings next = rt.bindings;
    for (const auto& [action, item] : body.obj()) {
        if (!known_action(action) || action == "wait" || action == "handback" || !item.object())
            return error("ERR_PROTO", "Invalid action binding", Json{{"action", action}});
        if (!limited_identifier(item.get("class")) || !limited_identifier(item.get("func")) ||
            !binding_targets(item.get("target").str()) || !item.get("params").object() ||
            item.get("params").obj().size() > 24 || !item.get("verified").boolean() ||
            (item.has("enabled_widget") && (!limited_identifier(item.get("enabled_widget")) ||
                                           hook::forbidden(item.get("enabled_widget").str()))))
            return error("ERR_PROTO", "Invalid binding fields", Json{{"action", action}});
        Binding b{item.get("class").str(), item.get("func").str(), item.get("target").str(),
                  item.get("params"), item.get("verified").flag(), item.get("enabled_widget").str()};
        if (hook::forbidden(b.klass) || hook::forbidden(b.function))
            return error("ERR_FORBIDDEN_FIELD", "Restricted binding");
        for (const auto& [key, value] : b.parameters.obj()) {
            if (!limited_identifier(Json(key)) || hook::forbidden(key) ||
                !(value.boolean() || value.number() || value.null() || binding_placeholder(value.str())))
                return error("ERR_PROTO", "Invalid parameter template", Json{{"action", action}});
        }
        if (!dev && !trusted && b.verified && (!b.enabled_widget.empty() || !approved_play(action, b))) {
            const auto it = rt.bindings.values.find(action);
            if (it == rt.bindings.values.end() || it->second.json() != b.json())
                return error("ERR_FORBIDDEN", "New executable bindings require dev calibration");
        }
        next.values[action] = std::move(b);
    }
    rt.bindings = std::move(next);
    return {{"loaded", body.obj().size()}};
}

Json execute(const Json& params, bool spend_session, bool dev) {
    if (!rt.l2) return error("ERR_SELFTEST_FAILED", "Action self-test gate is closed");
    const auto& id = params.get("action_id").str();
    if (!limited_identifier(params.get("action_id")) || !limited_identifier(params.get("action")) ||
        !params.get("args").object() ||
        (!params.get("allow_spend").null() && !params.get("allow_spend").boolean()) ||
        (!params.get("max_cost").null() && (!params.get("max_cost").integer() ||
                                          params.get("max_cost").i64() < 0)) ||
        (!params.get("expect_match_id").null() && !limited_identifier(params.get("expect_match_id"))) ||
        (!params.get("expect_revision").null() && (!params.get("expect_revision").integer() ||
                                                  params.get("expect_revision").i64() < 0)))
        return error("ERR_PROTO", "Invalid execute arguments");
    if (auto* cached = rt.actions.find(rt.epoch, id)) {
        if (!cached->action.empty())
            update_action(*cached, snapshot(cached->before.get("context").get("last_event_id").i64()).value);
        sync_latch_detail(*cached);
        return cached->result;
    }
    const ActionEntry initial{outcome(id, "rejected", "not_applied", "outcome_unknown"), {}, {}, {}, 0};
    auto* storage = rt.actions.reserve(rt.epoch, id, initial);
    if (!storage) {
        // Clients may abandon polling an action. Settle expired entries before rejecting new work.
        const auto now = hook::now_us();
        const auto expired = std::find_if(rt.actions.values.begin(), rt.actions.values.end(), [&](const auto& pair) {
            return now - pair.second.started_us > pending_confirm_us;
        });
        if (expired != rt.actions.values.end()) {
            const auto current = snapshot(-1).value;
            for (auto& [key, entry] : rt.actions.values)
                if (now - entry.started_us > pending_confirm_us) update_action(entry, current);
            storage = rt.actions.reserve(rt.epoch, id, initial);
        }
    }
    if (!storage) return error("ERR_ACTION_CACHE_FULL", "Action journal is full of pending actions");
    auto reject = [&](std::string_view reason, Json detail = Json::Object{}) {
        // ISSUE-09: a rejection never reached ProcessEvent, so "submitted" is explicitly false and
        // the result is final. It can never be mistaken for a business effect.
        if (!detail.object()) detail = Json::Object{};
        detail["submitted"] = false;
        detail["business_applied"] = false;
        detail["terminal"] = true;
        storage->result = outcome(id, "rejected", "not_applied", reason, 0, std::move(detail));
        rt.actions.settle(*storage);
        sync_latch_detail(*storage);
        return storage->result;
    };
    // ISSUE-07: force a modal rescan so the evidence judged here cannot predate a dialog that just
    // appeared inside the 250 ms cache window.
    const auto snap = snapshot(static_cast<int64_t>(rt.event_seq), true);
    // P0-1: settle or release the previous interaction before this request is judged.
    refresh_latch(snap);
    const auto& state = snap.value.get("state");
    const auto& context = snap.value.get("context");
    if (!state.object()) return reject("selftest_failed");
    const auto& expected_match = params.get("expect_match_id");
    const auto& expected_revision = params.get("expect_revision");
    if ((!expected_match.null() && expected_match != context.get("match_id")) ||
        (!expected_revision.null() && expected_revision != context.get("decision_revision")))
        return reject("stale_snapshot", context);
    const auto& phase = state.get("phase").str();
    const auto& args = params.get("args");
    const auto a = normalize(params.get("action").str(), args, phase);
    if (!known_action(a)) {
        storage->result = outcome(id, "unknown_action", "not_applied", "unsupported_action", 0,
                                  Json{{"submitted", false}, {"business_applied", false},
                                       {"terminal", true}});
        rt.actions.settle(*storage);
        sync_latch_detail(*storage);
        return storage->result;
    }
    if (a == "wait" || a == "handback") {
        // ISSUE-09: passive actions never touch ProcessEvent, so "submitted" stays false while the
        // entry is already a final, fully applied result.
        storage->result = outcome(id, "done", "applied", Json(), 0,
                                  Json{{"submitted", false}, {"business_applied", true},
                                       {"terminal", true}});
        rt.actions.settle(*storage);
        sync_latch_detail(*storage);
        return storage->result;
    }
    const auto& modal = state.get("modal");
    if (!modal.null() && a != "dismiss_modal") return reject("modal_blocking", modal);
    const auto focus_unknown = [&] {
        const auto& failed = snap.world.modal_scan_failed_class;
        return reject("focus_unknown", failed.empty() ? Json::Object{} :
                      Json{{"widget", failed}});
    };
    ModalDismissTarget dismiss_spec{};
    if (a == "dismiss_modal") {
        // ISSUE-07: a stacked or only partially scanned modal surface has no provable top layer, so
        // it is never closed blindly.
        if (snap.world.modal_ambiguous || !snap.world.modal_scan_complete) return focus_unknown();
        if (modal.null()) return reject("wrong_phase");
        if (!args.get("modal_id").null() && args.get("modal_id") != modal.get("modal_id"))
            return reject("stale_snapshot");
        // Choice/confirm/reward modals may carry coin costs that are not yet priced per-option (P0-2).
        const auto& mkind = modal.get("kind").str();
        if (mkind == "confirm" || mkind == "choice" || mkind == "reward")
            return reject("cost_unknown");
        // ISSUE-08: only an absent option or a freed "close"/"dismiss" option on a proven
        // dismissable modal may proceed; any other option is unpriced and stays rejected.
        const auto& option = args.get("option");
        const bool close_option = option.str() == "close" || option.str() == "dismiss";
        if (!option.null() && !(close_option && modal.get("dismissable").flag()))
            return reject("cost_unknown");
        dismiss_spec = resolve_modal_dismiss(snap.world.active_modal, mkind);
        if (!dismiss_spec.supported) return reject("unbound_action");
        if (dismiss_spec.exiting)
            return reject("input_locked", Json{{"reason_detail", "modal_exiting"}});
        if (!dismiss_spec.ready || !modal.get("dismissable").flag())
            return reject("button_disabled");
    } else {
        if (phase_for(a) != phase) return reject("wrong_phase");
        // ISSUE-05: a real event-scene / ability input block always wins over the skill-target
        // selection convenience, and keeps its own rejection reason.
        if (a == "select_glass" && snap.world.explicit_input_blocked)
            return reject("input_locked", Json{{"reason_detail", "explicit_input_blocked"}});
        if (state.get("input_locked").flag() || state.get("menu_locked").flag()) return reject("input_locked");
        if (!state.get("input_locked").boolean() || !state.get("menu_locked").boolean())
            return focus_unknown();
        // ISSUE-07: an empty "modal" proves nothing when the scan was partial. The old code ignored
        // this flag and let the request reach ProcessEvent; it now fails closed.
        if (!snap.world.modal_scan_complete) return focus_unknown();
    }

    const auto& w = snap.world;
    // ISSUE-03: each of the five choice/coin actions has its own widget-readiness gate, separate
    // from the cost quote. Every rejection below happens before any binding is resolved, so a
    // disabled or undecidable control never reaches ProcessEvent.
    const bool left_choice = a == "reroll_board" || a == "change_trick";
    const bool right_choice = a == "confirm_board" || a == "accept_trick";
    if (left_choice || right_choice) {
        if (w.choice_exiting)
            return reject("input_locked", Json{{"reason_detail", "choice_exiting"}});
        if (w.choice_ambiguous)
            return reject("focus_unknown", Json{{"reason_detail", "choice_ambiguous"}});
        const auto& ready = left_choice ? w.choice_left_ready : w.choice_right_ready;
        if (!ready) return focus_unknown();
        if (!*ready) return reject("button_disabled");
    }
    if (a == "coin_flip") {
        if (!w.coin_flip_widget) return focus_unknown();
        if (widget_is_exiting(w.coin_flip_widget))
            return reject("input_locked", Json{{"reason_detail", "coin_flip_exiting"}});
        if (!w.coin_flip_ready) return focus_unknown();
        if (!*w.coin_flip_ready) return reject("button_disabled");
    }
    // ISSUE-04: play_card / skip_trick may only reach their GA when the hand UI is the live,
    // unambiguous interaction of this SelectTrick, no skill-cancel/discard sub-state is active, the
    // panel is not leaving, and the matching control is really pressable. Every rejection happens
    // before a binding is resolved, so nothing reaches ProcessEvent.
    if (a == "play_card" || a == "skip_trick") {
        if (w.trick_cancel_active)
            return reject("wrong_phase", Json{{"reason_detail", "skill_cancel_active"}});
        if (read_prop(w.hand_widget, "bDiscardMode").flag())
            return reject("wrong_phase", Json{{"reason_detail", "discard_mode_active"}});
        if (w.hand_panel_exiting)
            return reject("input_locked", Json{{"reason_detail", "hand_panel_exiting"}});
        if (w.hand_panel_ambiguous || !w.trick_owner || !w.hand_panel)
            return reject("focus_unknown", Json{{"reason_detail",
                w.hand_panel_ambiguous ? "hand_panel_ambiguous" : "hand_panel_missing"}});
        const auto& ready = a == "play_card" ? w.play_card_ready : w.skip_trick_ready;
        if (!ready) return focus_unknown();
        if (!*ready) return reject("button_disabled");
    }
    size_t slot = SIZE_MAX;
    std::vector<size_t> cards{SIZE_MAX};
    if (a == "select_glass") {
        if (snap.world.explicit_input_blocked)
            return reject("input_locked", Json{{"reason_detail", "explicit_input_blocked"}});
        const auto i = index(args.get("slot"), w.glasses.size());
        // ISSUE-05: the slot must be a live BCS_Glass, not an empty placeholder row.
        if (!i || !ue::is_instance(w.glasses[*i], ue::FindClass("BCS_Glass")))
            return reject("target_not_selectable");
        // A destroyed cup is never selectable, even if it was in the snapshot's allowed list.
        if (read_prop(w.glasses[*i], "bIsDestroyed").flag())
            return reject("target_not_selectable", Json{{"reason_detail", "glass_destroyed"}});
        if (!list_contains(state.get("allowed"), Json(*i)))
            return reject("target_not_selectable");
        slot = *i;
    }
    Json cost = 0;
    const Json* cost_control = nullptr;
    if (a == "reroll_board") cost_control = &state.get("change");
    if (a == "change_trick") cost_control = &state.get("trick_change");
    if (cost_control) cost = cost_control->get("cost");
    if (a == "play_card") {
        if (!args.get("target").null()) return reject("unsupported_action");
        const auto& hand = state.get("hand").arr();
        const auto idx = index(args.get("idx"), hand.size());
        if (!idx || !hand[*idx].get("usable").flag()) return reject("card_unusable");
        cards = {*idx};
        cost = hand[*idx].get("cost");
    }
    if (a == "discard" || a == "confirm_discard") {
        const auto& discard = state.get("discard");
        const auto& selection = discard.get("selected");
        const auto& needed = discard.get("need");
        const bool selection_known = discard.get("selection_known").flag();
        const bool needs_count = needed.integer() && needed.i64() > 0;
        if (!discard.get("active").flag() || !w.discard_selection || !selection_known)
            return reject("focus_unknown");
        // ISSUE-06: the native CanConfirm() verdict, the real button readiness and the derived
        // public flag are three independent gates. A matching selected count never overrides a
        // definite CanConfirm()==false (the old bypass branch is gone).
        if (a == "confirm_discard") {
            if (w.discard_can_confirm_raw.has_value() && !*w.discard_can_confirm_raw)
                return reject("target_not_selectable", Json{{"reason_detail", "can_confirm_false"}});
            if (!w.discard_confirm_ready.has_value()) return focus_unknown();
            if (!*w.discard_confirm_ready) return reject("button_disabled");
            if (!discard.get("can_confirm").flag()) return reject("target_not_selectable");
        }
        if (a == "discard") {
            if (!needs_count) return reject("focus_unknown");
            const auto& eligible = discard.get("eligible");
            // ISSUE-06: an unreadable AvailableItems list is unknown, never "every remaining card".
            if (eligible.null())
                return reject("focus_unknown", Json{{"reason_detail", "discard_eligible_unknown"}});
            // The hand panel must still be the live input surface for this selection batch.
            if (!w.hand_widget || widget_is_exiting(w.hand_widget))
                return reject("input_locked", Json{{"reason_detail", "hand_panel_exiting"}});
            if (args.has("idx") == args.has("idxs") || (args.has("idxs") && !args.get("idxs").array()))
                return reject("target_not_selectable");
            const auto indices = args.has("idxs") ? args.get("idxs").arr() : Json::Array{args.get("idx")};
            if (indices.empty() || needed.i64() < static_cast<int64_t>(indices.size() + selection.arr().size()))
                return reject("target_not_selectable");
            cards.clear();
            for (const auto& item : indices) {
                auto i = index(item, w.hand.size());
                if (!i || !w.hand[*i] || list_contains(selection, item) ||
                    (eligible.array() && !list_contains(eligible, item)) ||
                    std::find(cards.begin(), cards.end(), *i) != cards.end()) return reject("target_not_selectable");
                cards.push_back(*i);
            }
        }
    }
    if (!cost.integer() || cost.i64() < 0) return reject("cost_unknown");
    if (cost_control && !cost_control->get("available").flag()) return reject("button_disabled");
    if (cost.i64() > 0) {
        if (!spend_session || !params.get("allow_spend").flag()) return reject("spend_not_allowed");
        const auto& max_cost = params.get("max_cost");
        if (!max_cost.integer()) return reject("spend_not_allowed");
        if (cost.i64() > max_cost.i64()) return reject("cost_changed");
    }
    if (cost.i64() > 0) {
        const auto& coins = state.get("me").get("coins");
        if (!coins.integer() || coins.i64() < cost.i64()) return reject("insufficient_coins");
    }
    // ISSUE-02: the four choice actions must have one strictly owned, still-interactive widget
    // before any binding is considered.
    if (a == "confirm_board" || a == "reroll_board" || a == "accept_trick" || a == "change_trick") {
        if (w.choice_exiting)
            return reject("input_locked", Json{{"reason_detail", "choice_exiting"}});
        if (w.choice_ambiguous || !w.choice_owner || !w.choice_widget)
            return reject("focus_unknown", Json{{"reason_detail",
                w.choice_ambiguous ? "choice_ambiguous" : "choice_missing"}});
    }
    // ISSUE-08: dismiss_modal executes the receiver/function proven by resolve_modal_dismiss, not a
    // class-guessed binding, so the help dialogs share the exact same gate as the snapshot flag.
    const Binding* bound = nullptr;
    Addr receiver = 0;
    Addr fn = 0;
    std::vector<Json> calls;
    if (a == "dismiss_modal") {
        receiver = dismiss_spec.receiver;
        fn = dismiss_spec.fn;
        if (!receiver || !fn) return reject("unbound_action");
        const auto check = ue::InvokeUFunction(receiver, fn, empty_object, rt.pe_index, true, dev, true);
        if (check.error) return reject("unbound_action", Json{{"code", check.error}});
        calls.emplace_back(Json::Object{});
    } else {
        const auto binding = rt.bindings.values.find(a);
        if (binding == rt.bindings.values.end() || !binding->second.verified)
            return reject("unbound_action");
        bound = &binding->second;
        receiver = binding_object(*bound, w, slot);
        const auto receiver_obj = ue::object(receiver);
        fn = receiver_obj ? ue::FindFunction(receiver_obj->klass, bound->function) : 0;
        if (!fn || hook::forbidden(ue::class_name(receiver))) return reject("unbound_action");
        for (const auto card : cards) {
            const auto p = parameters_for(*bound, w, args, card, slot);
            if (!p) return reject("target_not_selectable");
            const auto check = ue::InvokeUFunction(receiver, fn, *p, rt.pe_index, true, dev, true);
            if (check.error) return reject("unbound_action", Json{{"code", check.error}});
            calls.push_back(*p);
        }
    }

    // ISSUE-06: the reflected hand panel entry HandleDiscardCardSelected is the real click path.
    // It is used only when its signature takes exactly one non-out ObjectProperty card parameter and
    // every pending card passes the dry run; otherwise the legacy Toggle receiver is kept.
    bool use_widget_discard = false;
    if (a == "discard" && w.hand_widget) {
        const auto hand_obj = ue::object(w.hand_widget);
        const auto hfn = hand_obj ? ue::FindFunction(hand_obj->klass, "HandleDiscardCardSelected") : 0;
        const auto hsig = hfn ? ue::signature(hfn) : std::optional<ue::Signature>{};
        if (hsig) {
            std::string param;
            size_t inputs = 0;
            bool valid = true;
            for (const auto& p : hsig->params) {
                if (p.flags & (ue::cpf_out | ue::cpf_return)) continue;
                if (p.type != "ObjectProperty" || !param.empty()) { valid = false; break; }
                param = p.key;
                ++inputs;
            }
            if (valid && inputs == 1 && !hook::forbidden(param) &&
                !hook::forbidden(ue::class_name(w.hand_widget))) {
                bool passed = true;
                std::vector<Json> widget_calls;
                for (const auto card : cards) {
                    auto p = Json{{param, ue::handle_json(w.hand[card])}};
                    const auto check = ue::InvokeUFunction(w.hand_widget, hfn, p, rt.pe_index,
                                                           true, dev, true);
                    if (check.error) { passed = false; break; }
                    widget_calls.push_back(std::move(p));
                }
                if (passed) {
                    use_widget_discard = true;
                    receiver = w.hand_widget;
                    fn = hfn;
                    calls = std::move(widget_calls);
                }
            }
        }
    }

    // P0-1: a different request must not press the button again while the previous interaction,
    // or its fading UI, still owns this input surface. Refresh once more right before committing.
    refresh_latch(snap);
    const auto target = ue::handle(receiver);
    if (rt.latch.active && rt.latch.action_id != id) {
        // The same receiver, or any other non-wait action of the same phase (the left and right
        // buttons of one WB_Choise_C post different action IDs against the same widget).
        const bool same_owner = target && rt.latch.owner.ptr &&
            rt.latch.owner.ptr == target->ptr &&
            rt.latch.owner.idx == target->idx &&
            rt.latch.owner.ser == target->ser;
        const bool same_phase = rt.latch.phase == phase;
        if (same_owner || same_phase)
            return reject(rt.latch.terminal_unknown ? "outcome_unknown" : "input_locked",
                          Json{{"in_flight_action_id", rt.latch.action_id}});
    }
    if (!target) return reject("focus_unknown");

    // ISSUE-02: re-read the owner and its member immediately before ProcessEvent. A widget that
    // was replaced, detached or started fading after the snapshot must not receive this press.
    if (bound && bound->target == "choice_widget") {
        const auto owner_handle = ue::handle(w.choice_owner);
        const auto owner = owner_handle ? ue::resolve(*owner_handle) : 0;
        std::string_view member;
        if (phase == "play_board") member = "WB Choise";
        else if (phase == "suggest_rules") member = "WB_Choise";
        const auto live = owner && !member.empty() ? ue::object_property(owner, member) : 0;
        if (!live || live != receiver) return reject("stale_snapshot");
        if (choice_widget_exiting(receiver))
            return reject("input_locked", Json{{"reason_detail", "choice_exiting"}});
    }

    // ISSUE-04: re-read the hand panel ownership and its sub-state immediately before ProcessEvent.
    // A panel that was detached, replaced, started fading, or gave way to the skill-cancel/discard
    // sub-state must not receive this press.
    if (a == "play_card" || a == "skip_trick") {
        const auto owner_handle = ue::handle(w.trick_owner);
        const auto owner = owner_handle ? ue::resolve(*owner_handle) : 0;
        const auto panel_handle = ue::handle(w.hand_panel);
        const auto panel = panel_handle ? ue::resolve(*panel_handle) : 0;
        if (!owner || !panel || owner != w.trick_owner || panel != w.hand_panel)
            return reject("stale_snapshot");
        if (widget_is_exiting(panel))
            return reject("input_locked", Json{{"reason_detail", "hand_panel_exiting"}});
        if (w.game && ue::object_property(w.game, "TrickCancelSkillItem"))
            return reject("stale_snapshot", Json{{"reason_detail", "skill_cancel_active"}});
        if (live_discard_mode(w.hand_widget))
            return reject("stale_snapshot", Json{{"reason_detail", "discard_mode_active"}});
    }

    // ISSUE-05: re-read the receiver and the event-scene block immediately before the latch is set.
    // A glass that was destroyed, a replaced receiver, or an event scene that appeared after the
    // snapshot must never reach ProcessEvent.
    if (a == "select_glass") {
        const auto receiver_handle = ue::handle(receiver);
        const auto live_receiver = receiver_handle ? ue::resolve(*receiver_handle) : 0;
        if (!live_receiver) return reject("stale_snapshot", Json{{"reason_detail", "glass_gone"}});
        if (read_prop(live_receiver, "bIsDestroyed").flag())
            return reject("target_not_selectable", Json{{"reason_detail", "glass_destroyed"}});
        if (read_prop(w.game, "bIsEventScene").flag())
            return reject("input_locked", Json{{"reason_detail", "explicit_input_blocked"}});
        // The GA / actor-selection entry points receive the cup as a parameter, so the target cup
        // itself is rechecked as well.
        const auto glass_handle = slot < w.glasses.size() ? ue::handle(w.glasses[slot])
                                                          : std::optional<ue::Handle>{};
        const auto live_glass = glass_handle ? ue::resolve(*glass_handle) : 0;
        if (!live_glass) return reject("stale_snapshot", Json{{"reason_detail", "glass_gone"}});
        if (read_prop(live_glass, "bIsDestroyed").flag())
            return reject("target_not_selectable", Json{{"reason_detail", "glass_destroyed"}});
    }

    // ISSUE-06: re-read the whole discard surface immediately before the latch is claimed. The hand
    // panel and the selection model must still resolve to the same live objects, the panel must not
    // be leaving, the discard sub-state must still be active and CanConfirm() must not have turned
    // false since the snapshot.
    if (a == "discard" || a == "confirm_discard") {
        const auto hand_handle = ue::handle(w.hand_widget);
        const auto live_hand = hand_handle ? ue::resolve(*hand_handle) : 0;
        const auto selection_handle = ue::handle(w.discard_selection);
        const auto live_selection = selection_handle ? ue::resolve(*selection_handle) : 0;
        if (!live_hand || !live_selection)
            return reject("stale_snapshot", Json{{"reason_detail", "discard_surface_gone"}});
        if (widget_is_exiting(live_hand))
            return reject("input_locked", Json{{"reason_detail", "hand_panel_exiting"}});
        if (!live_discard_mode(live_hand))
            return reject("stale_snapshot", Json{{"reason_detail", "discard_mode_ended"}});
        if (a == "confirm_discard") {
            const auto raw = read_getter(live_selection, "CanConfirm");
            if (raw.boolean() && !raw.flag())
                return reject("stale_snapshot", Json{{"reason_detail", "can_confirm_false"}});
        }
    }

    // ISSUE-08: re-read the modal instance immediately before ProcessEvent. A window that vanished
    // since the snapshot is stale, and one that started fading out is input_locked. The receiver
    // itself is the resolved modal object named by the shared capability record.
    if (a == "dismiss_modal") {
        const auto modal_handle = ue::handle(w.active_modal);
        const auto live_modal = modal_handle ? ue::resolve(*modal_handle) : 0;
        if (!live_modal || live_modal != receiver)
            return reject("stale_snapshot", Json{{"reason_detail", "modal_gone"}});
        if (widget_is_exiting(live_modal))
            return reject("input_locked", Json{{"reason_detail", "modal_exiting"}});
    }

    storage->result = outcome(id, "done", "unknown", "pending", 0,
                              Json{{"expected_cost", cost}, {"calls_started", 0},
                                   // ISSUE-09: the entry is submitted here, the business effect is
                                   // still unproven, the old UI is still held and the result is not
                                   // final yet.
                                   {"submitted", true}, {"business_applied", false},
                                   {"ui_exited", false}, {"next_ready", false},
                                   {"terminal", false}});
    if (a == "select_glass") {
        storage->result["detail"]["submitted_slot"] = static_cast<int64_t>(slot);
        storage->result["detail"]["glass_mode"] = w.select_glass_mode;
        // ISSUE-05: only a normal drink selection owns the drink event correlation. A skill target
        // pick must not claim a later drink receipt.
        if (w.select_glass_mode == "drink") {
            rt.active_drink_action_id = id;
            rt.active_drink_deal_seq = rt.deal_seq;
        }
    }
    if (a == "discard") {
        Json::Array desired;
        for (const auto card : cards) desired.emplace_back(card);
        storage->result["detail"]["selected_indices"] = std::move(desired);
    }
    storage->started_us = hook::now_us();
    storage->before = snap.value;
    storage->match = context.get("match_id").str();
    storage->action = a;
    const auto discard_widget = a == "discard" ? ue::handle(w.hand_widget) : std::nullopt;
    // P0-1: claim the interaction immediately before the first real ProcessEvent.
    rt.latch.active = true;
    rt.latch.action_id = id;
    rt.latch.action = a;
    rt.latch.match_id = context.get("match_id").str();
    rt.latch.phase = phase;
    rt.latch.owner = *target;
    rt.latch.deal_seq = rt.deal_seq;
    rt.latch.revision = rt.revision;
    rt.latch.started_us = hook::now_us();
    rt.latch.terminal_unknown = false;
    Json::Array applied, failed, remaining;
    const bool batch_discard = a == "discard";
    for (size_t n = 0; n < calls.size(); ++n) {
        const auto card = cards[n];
        const auto count = storage->result.get("detail").get("calls_started").i64();
        storage->result["detail"]["calls_started"] = count + 1;
        const auto call = ue::InvokeUFunction(receiver, fn, calls[n], rt.pe_index, true, dev);
        // ISSUE-06: a discard slot counts as applied only when the selection model really reads it
        // back after the call. A silent no-op is a partial failure, not a success.
        bool selected_now = !call.error;
        if (selected_now && batch_discard) {
            const auto selection_handle = ue::handle(w.discard_selection);
            const auto live_selection = selection_handle ? ue::resolve(*selection_handle) : 0;
            const auto live = live_selection ? discard_indices<std::vector<size_t>>(live_selection, "SelectedItems", w.hand)
                                             : std::optional<std::vector<size_t>>{};
            selected_now = live && std::find(live->begin(), live->end(), card) != live->end();
        }
        if (selected_now) {
            if (batch_discard) applied.emplace_back(static_cast<int64_t>(card));
            continue;
        }
        if (call.error) storage->result["detail"]["code"] = call.error;
        if (batch_discard) {
            // Never drop the part of the batch that did take effect.
            failed.emplace_back(static_cast<int64_t>(card));
            for (size_t k = n + 1; k < calls.size(); ++k)
                remaining.emplace_back(static_cast<int64_t>(cards[k]));
            storage->result["detail"]["applied_indices"] = applied;
            storage->result["detail"]["failed_indices"] = failed;
            storage->result["detail"]["remaining_indices"] = remaining;
        }
        if (call.error && count == 0) {
            // Nothing reached ProcessEvent, so the latch never owned anything.
            rt.latch = InteractionLatch{};
            if (a == "select_glass" && w.select_glass_mode == "drink")
                rt.active_drink_action_id.clear();
            return reject("unbound_action", Json{{"code", call.error}});
        }
        // A partially applied batch leaves the UI in a mixed state: block re-entry.
        rt.latch.terminal_unknown = true;
        if (batch_discard && !applied.empty()) storage->result["detail"]["partial"] = true;
        break;
    }
    if (batch_discard) {
        storage->result["detail"]["applied_indices"] = applied;
        storage->result["detail"]["failed_indices"] = failed;
        storage->result["detail"]["remaining_indices"] = remaining;
    }
    // ISSUE-06: the legacy Toggle path still needs its visuals refreshed. The widget entry does its
    // own refresh, so it is never followed by an extra hand-rolled call.
    if (discard_widget && !use_widget_discard) {
        const auto widget = ue::resolve(*discard_widget);
        const auto obj = ue::object(widget);
        const auto refresh = obj ? ue::FindFunction(obj->klass, "RefreshDiscardVisuals") : 0;
        if (refresh) ue::InvokeUFunction(widget, refresh, empty_object, rt.pe_index, true);
    }
    update_action(*storage, snapshot(context.get("last_event_id").i64()).value);
    // ISSUE-09: report the latch state at the moment this result leaves the bridge.
    sync_latch_detail(*storage);
    return storage->result;
}

Json action_status(const Json& params) {
    if (!limited_identifier(params.get("action_id"))) return error("ERR_PROTO", "Invalid action ID");
    auto* entry = rt.actions.find(rt.epoch, params.get("action_id").str());
    if (!entry) return error("ERR_NOT_FOUND", "Action was not recorded for this bridge epoch");
    const bool pending = !entry->action.empty();
    const auto snap = snapshot(pending ? entry->before.get("context").get("last_event_id").i64()
                                       : static_cast<int64_t>(rt.event_seq));
    // P0-1: this poll may be the one that observes the old interaction finishing.
    refresh_latch(snap);
    if (pending) update_action(*entry, snap.value);
    // ISSUE-09: refresh the UI-exit / next-interaction flags after the latch may have been released.
    sync_latch_detail(*entry);
    return entry->result;
}

Json invoke(const Json& params) {
    if (!rt.l2) return error("ERR_SELFTEST_FAILED", "Invoke self-test gate is closed");
    const auto& obj = params.get("obj");
    const auto& key = params.get("func");
    const auto& arguments = params.has("params") ? params.get("params") : empty_object;
    if (!obj.object() || !limited_identifier(key) || !arguments.object() ||
        (params.has("allow_side_effects") && !params.get("allow_side_effects").boolean()))
        return error("ERR_PROTO", "Invalid invoke arguments");
    if (hook::forbidden(key.str()) || hook::forbidden(obj.get("class").str()))
        return error("ERR_FORBIDDEN_FIELD", "Restricted function or class");
    Addr receiver = 0;
    if (obj.has("ptr")) receiver = ue::resolve_json(obj);
    else if (obj.get("pick") == Json("first_live")) {
        const auto candidates = ue::FindLiveObjects(ue::FindClass(obj.get("class").str()), 1);
        if (!candidates.empty()) receiver = candidates.front();
    }
    const auto actual = ue::object(receiver);
    if (!actual) return error("ERR_STALE_HANDLE", "Object unavailable");
    if (hook::forbidden(ue::class_name(receiver))) return error("ERR_FORBIDDEN_FIELD", "Restricted class");
    const auto fn = ue::FindFunction(actual->klass, key.str());
    const auto sig = fn ? ue::signature(fn) : std::nullopt;
    if (!sig) return error("ERR_NOT_FOUND", "Function signature unavailable");
    const auto function_object = ue::object(fn);
    if (!function_object || hook::forbidden(ue::object_name(function_object->outer)))
        return error("ERR_FORBIDDEN_FIELD", "Restricted function owner");
    for (const auto& p : sig->params) {
        if (hook::forbidden(p.key) || (p.type == "ObjectProperty" && (p.flags & ue::cpf_out)))
            return error("ERR_FORBIDDEN_FIELD", "Restricted function parameter");
        const auto arg = arguments.get(p.key);
        if (p.type == "ObjectProperty" && arg.object() &&
            hook::forbidden(ue::class_name(ue::resolve_json(arg))))
            return error("ERR_FORBIDDEN_FIELD", "Restricted object argument");
    }
    auto call = ue::InvokeUFunction(receiver, fn, arguments, rt.pe_index,
                                    params.get("allow_side_effects").flag(), true);
    return call.error ? error(call.error, "UFunction invocation was refused") : std::move(call.value);
}

Json trace_start(const Json& params) {
    if (!rt.l2) return error("ERR_SELFTEST_FAILED", "Trace self-test gate is closed");
    const auto& classes = params.get("class_filters");
    const auto& funcs = params.get("func_filters");
    const auto& excludes = params.get("exclude");
    const auto& exec = params.get("exec_hooks");
    for (const auto* p : {&classes, &funcs, &excludes, &exec}) {
        if (!p->null() && (!p->array() || p->arr().size() > 32 ||
            !std::all_of(p->arr().begin(), p->arr().end(), pattern_is_valid)))
            return error("ERR_PROTO", "Trace filters must be bounded arrays of glob patterns");
    }
    hook::trace_enabled.store(false);
    if (!hook::restore_exec()) return error("ERR_HOOK_RESTORE_FAILED", "Previous exec hooks are still active");
    hook::traced.clear();
    hook::trace_frequency.clear();
    unsigned exec_count = 0;
    for (const auto fn : ue::FindLiveObjects(ue::FindClass("Function"), 250000)) {
        const auto self = ue::object(fn);
        if (!self) continue;
        const auto cl = ue::object_name(self->outer);
        const auto name = ue::name(self->id);
        if (hook::forbidden(cl) || hook::forbidden(name) || any_match(excludes, name) ||
            any_match(excludes, cl) || name.find("Tick") != std::string::npos ||
            name.find("Timeline") != std::string::npos || name.find("Anim") != std::string::npos)
            continue;
        const auto h = ue::handle(fn);
        if (!h) continue;
        if ((classes.arr().empty() || any_match(classes, cl)) &&
            (funcs.arr().empty() || any_match(funcs, name))) hook::traced.emplace(fn, *h);
        if (exec_count < hook::exec_slots.size() &&
            (any_match(exec, name) || any_match(exec, cl + "." + name)) && hook::patch_exec(fn)) ++exec_count;
    }
    hook::trace_enabled.store(true);
    return {{"resolved_functions", hook::traced.size()}, {"exec_hooks", exec_count}};
}

Json trace_stop() {
    hook::trace_enabled.store(false);
    if (!hook::restore_exec()) return error("ERR_HOOK_RESTORE_FAILED", "Could not restore all exec hooks");
    hook::traced.clear();
    return {{"recorded", hook::trace_recorded.load()}, {"dropped", hook::trace_ring.dropped.load()},
            {"muted", hook::trace_muted.load()}};
}
} // namespace bridge
