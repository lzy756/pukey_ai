#include "bridge_state.h"

#include <bitset>
#include <tuple>

namespace bridge {
namespace {

namespace ue = ue58;

bool same_handle(const std::optional<ue::Handle>& left, const std::optional<ue::Handle>& right) {
    if (!left || !right) return !left && !right;
    return left->ptr == right->ptr && left->idx == right->idx && left->ser == right->ser;
}
Json prop(Addr p, std::string_view key) {
    if (!p || hook::forbidden(key)) return {};
    return ue::ReadProperty(p, key);
}
Addr link(Addr p, std::string_view key) {
    return p && !hook::forbidden(key) ? ue::object_property(p, key) : 0;
}
Json get(Addr p, std::string_view function, bool builtin_getter = false) {
    const auto o = ue::object(p);
    const auto fn = o ? ue::FindFunction(o->klass, function) : 0;
    if (!fn) return {};
    const auto sig = ue::signature(fn);
    if (!sig || sig->params.size() != 1 || !(sig->params.front().flags & ue::cpf_return)) return {};
    // These named getters have fixed call sites. The public invoke RPC still requires pure/const flags.
    const auto result = ue::InvokeUFunction(p, fn, empty_object, rt.pe_index, builtin_getter);
    return result.error ? Json{} : result.value.get("ret");
}
Json get_with_int(Addr p, std::string_view function, std::string_view arg_name, int64_t arg_val) {
    const auto o = ue::object(p);
    const auto fn = o ? ue::FindFunction(o->klass, function) : 0;
    if (!fn) return {};
    Json params = Json::Object{};
    params[std::string(arg_name)] = arg_val;
    const auto result = ue::InvokeUFunction(p, fn, params, rt.pe_index, true);
    return result.error ? Json{} : result.value.get("ret");
}

constexpr std::string_view phase_prefix = "Bacchus.MainGame.State.";
constexpr std::string_view camera_prefix = "Bacchus.MainGame.Camera.Mode.";
constexpr std::pair<std::string_view, const char*> phases[]{
    {"PlayerSelectGlass", "select_glass"}, {"CoinFlip", "coin_flip"},
    {"SuggestChangeRules", "suggest_rules"}, {"SelectTrickCard", "select_trick"},
    {"PlayDrinkToBoard", "play_board"}, {"Shuffle", "shuffle"}, {"ShuffleGlasses", "shuffle"},
    {"BartenderSelectGlass", "fam_select_glass"}, {"Cheer", "cheer"}, {"Bust", "bust"},
    {"PostGame", "post_game"}, {"Result", "post_game"}
};
constexpr std::string_view effect_names[]{
    "Bacchus.SkillEffect.Wait", "Bacchus.SkillEffect.Check", "Bacchus.SkillEffect.Shuffle",
    "Bacchus.SkillEffect.Blessing", "Bacchus.SkillEffect.SkipDrink", "Bacchus.SkillEffect.HalfAlcohol",
    "Bacchus.SkillEffect.DoubleAlcohol", "Bacchus.SkillEffect.DestroyGlass"
};
// ISSUE-04: reflected member names of the hand panel owned by GA_MainGameState_SelectTrickCard_C.
constexpr std::string_view hand_panel_members[]{"WB Cards", "WB_Cards", "HandCardsWidget"};
Json active_tags(Addr asc) {
    const auto container = ue::property_address(asc, "GameplayTagCountContainer", "StructProperty", 16);
    if (!container) return {};
    const auto data = ue::at<Addr>(container);
    const auto count = ue::read<int32_t>(container + 8);
    if (!count || *count < 0 || *count > 64 || (*count && !data)) return {};
    Json::Array tags;
    for (int i = 0; i < *count; ++i) {
        const auto entry = data + 16 * i;
        const auto tag = ue::read<ue::Name>(entry);
        const auto copies = ue::read<int32_t>(entry + 8);
        if (!tag || !copies) return {};
        if (*copies <= 0 || *copies > 100) continue;
        auto label = ue::name(*tag);
        const bool phase = label.starts_with(phase_prefix) &&
            std::any_of(std::begin(phases), std::end(phases), [&](const auto& p) {
                return std::string_view(label).substr(phase_prefix.size()) == p.first;
            });
        const bool camera = label.starts_with(camera_prefix);
        const bool effect = std::find(std::begin(effect_names), std::end(effect_names), label)
            != std::end(effect_names);
        if (!phase && !camera && !effect && label != "Bacchus.Ability.InputBlocked") continue;
        if (!hook::forbidden(label) && std::find(tags.begin(), tags.end(), Json(label)) == tags.end())
            tags.emplace_back(std::move(label));
    }
    return tags;
}
std::string get_phase(const Json& tags, bool game) {
    for (const auto& [suffix, phase] : phases)
        if (std::find(tags.arr().begin(), tags.arr().end(), Json(std::string(phase_prefix) +
                      std::string(suffix))) != tags.arr().end()) return phase;
    return game && tags.array() ? "other" : "";
}

std::string modal_kind(std::string_view type) {
    const auto s = hook::lower(type);
    // ISSUE-07: the exact class is the only reliable witness. The three previously missed dialogs are
    // registered first: WB_Setting_Confirm_C carries neither "confirmdialog" nor "setting_confirm",
    // while WB_RewardAcceptDialogue_C and WB_MainGame_HandCheck_C matched no rule at all.
    if (s == "wb_setting_confirm_c") return "confirm";
    if (s == "wb_rewardacceptdialogue_c") return "reward";
    if (s == "wb_maingame_handcheck_c") return "status_check";
    if (s == "wb_tutorialdialog_c" || s == "wb_maingame_famtrickhelpdialog_c" ||
        s == "wb_soultrickhelpdialog_c") return "tutorial";
    if (s == "wb_tipslist_c") return "tips";
    if (s == "wb_gamemenu_c" || s == "wb_settingmenu_c") return "game_menu";
    if (s == "wb_levelup_c") return "levelup";
    // ISSUE-07: HUD, button and row sub-controls are never blocking dialogs, even when a persistent
    // menu or help-dialog name appears in their game class path. This runs before the fallbacks.
    for (const auto hud : {"openbutton", "button_c", "icon", "entry", "item_c", "row_c", "slot_c",
                           "hud_c", "badge", "indicator", "label"})
        if (s.find(hud) != std::string::npos) return "";
    // Only the well-known dialog suffixes remain as a fallback; every one of them is a dialog class,
    // not a generic name that a HUD child could inherit.
    if (s.find("confirmdialog") != std::string::npos || s.find("setting_confirm") != std::string::npos)
        return "confirm";
    if (s.find("rewardaccept") != std::string::npos) return "reward";
    if (s.find("choicedialog") != std::string::npos) return "choice";
    if (s.find("tutorialdialog") != std::string::npos || s.find("showtutorial") != std::string::npos ||
        s.find("helpdialog") != std::string::npos) return "tutorial";
    if (s.find("tipslist") != std::string::npos || s.find("showtips") != std::string::npos) return "tips";
    if (s.find("statuscheckwidget") != std::string::npos || s.find("handcheck") != std::string::npos)
        return "status_check";
    if (s.find("levelup") != std::string::npos) return "levelup";
    if (s.find("gamemenu") != std::string::npos || s.find("settingmenu") != std::string::npos)
        return "game_menu";
    return "";
}
bool modal_is_dismissable(Addr modal_obj, std::string_view kind) {
    // ISSUE-08: the public "dismissable" flag is exactly the shared capability record, so it can
    // never claim a close path the executor would not also take.
    const auto spec = resolve_modal_dismiss(modal_obj, kind);
    return spec.supported && spec.ready;
}

Json visibility(Addr widget) {
    auto value = get(widget, "GetVisibility", true);
    if (!value.integer()) value = prop(widget, "Visibility");
    return value;
}

// ISSUE-03: UWidget::GetIsEnabled is a reflected getter; bIsEnabled is the packed fallback.
std::optional<bool> widget_enabled(Addr widget) {
    if (!widget) return std::nullopt;
    auto value = get(widget, "GetIsEnabled", true);
    if (!value.boolean()) value = prop(widget, "bIsEnabled");
    return value.boolean() ? std::optional<bool>(value.flag()) : std::nullopt;
}

// ESlateVisibility: 0 Visible, 1 Collapsed, 2 Hidden, 3 HitTestInvisible, 4 SelfHitTestInvisible.
// Only 0..4 are valid; every other value is undecidable instead of "probably visible".
std::optional<int64_t> widget_visibility(Addr widget) {
    const auto value = visibility(widget);
    if (!value.integer() || value.i64() < 0 || value.i64() > 4) return std::nullopt;
    return value.i64();
}

// Slot->Parent, or Outer(WidgetTree)->Outer(UserWidget) for a widget without a panel slot.
Addr widget_parent(Addr widget, Addr user_widget) {
    const auto self = ue::object(widget);
    if (!self) return 0;
    if (const auto slot_parent = link(link(widget, "Slot"), "Parent")) return slot_parent;
    if (ue::class_name(self->outer) != "WidgetTree") return 0;
    const auto tree = ue::object(self->outer);
    if (!tree || !ue::is_instance(tree->outer, user_widget)) return 0;
    return tree->outer;
}

// ISSUE-03: a nested navigation UserWidget (for example WB_NavigationButton) forwards input to a
// real Button child. At least one Button must be enabled, exactly Visible, and have no disabled or
// blocked ancestor on the way up to the owner widget. std::nullopt = the tree holds no Button.
std::optional<bool> nested_button_ready(Addr control, Addr user_widget, Addr button_class) {
    const auto tree = link(control, "WidgetTree");
    const auto children = tree ? ue::array_objects(tree, "AllWidgets", 128)
                               : std::optional<std::vector<Addr>>{};
    bool any_button = false;
    if (children) {
        for (const auto child : *children) {
            if (!ue::is_instance(child, button_class)) continue;
            any_button = true;
            const auto enabled = widget_enabled(child);
            const auto shown = widget_visibility(child);
            if (!enabled || !*enabled || !shown || *shown != 0) continue;
            bool reached = false, blocked = false;
            auto current = widget_parent(child, user_widget);
            for (int depth = 0; current && depth < 32; ++depth) {
                if (current == control) { reached = true; break; }
                const auto ancestor_enabled = widget_enabled(current);
                const auto ancestor_shown = widget_visibility(current);
                if ((ancestor_enabled && !*ancestor_enabled) || !ancestor_shown ||
                    *ancestor_shown == 1 || *ancestor_shown == 2 || *ancestor_shown == 3) {
                    blocked = true;
                    break;
                }
                const auto parent = widget_parent(current, user_widget);
                if (parent == current) break;
                current = parent;
            }
            if (reached && !blocked) return true;
        }
    }
    return any_button ? std::optional<bool>(false) : std::nullopt;
}

std::optional<bool> widget_on_screen(Addr widget, Addr user_widget) {
    for (int depth = 0; widget && depth < 32; ++depth) {
        const auto shown = visibility(widget);
        if (!shown.integer() || shown.i64() < 0 || shown.i64() > 4) return {};
        if (shown.i64() == 1 || shown.i64() == 2) return false;
        const auto self = ue::object(widget);
        if (!self) return {};
        if (ue::is_a(self->klass, user_widget)) {
            const auto viewport = get(widget, "IsInViewport", true);
            if (!viewport.boolean()) return {};
            if (viewport.flag()) return true;
        }
        auto parent = link(link(widget, "Slot"), "Parent");
        if (!parent && ue::class_name(self->outer) == "WidgetTree") {
            const auto tree = ue::object(self->outer);
            if (tree && ue::is_instance(tree->outer, user_widget)) parent = tree->outer;
        }
        if (!parent) return false;
        if (parent == widget) return {};
        widget = parent;
    }
    return {};
}

// ISSUE-07: the panel-slot ZOrder of a modal candidate, when the reflected member is readable.
std::optional<int64_t> modal_z_order(Addr obj) {
    const auto value = prop(link(obj, "Slot"), "ZOrder");
    if (!value.integer()) return std::nullopt;
    return value.i64();
}

// ISSUE-07: only a top level viewport control (or a dialog living in one of the two known
// persistent modal hosts: the game menu root and the status-check overlay) may block input. A
// dialog-named sub-control embedded in the ordinary HUD is not a modal.
bool modal_is_top_level(Addr widget, Addr menu_root, Addr status_check) {
    if (!widget) return false;
    const auto viewport = get(widget, "IsInViewport", true);
    if (viewport.boolean() && viewport.flag()) return true;
    for (int depth = 0; widget && depth < 32; ++depth) {
        const auto self = ue::object(widget);
        if (!self) return false;
        if (widget == menu_root || widget == status_check) return true;
        const auto name = ue::class_name(widget);
        if (name == "BCS_MenuRootWidget" || name == "BCS_StatusCheckSubsystem") return true;
        auto parent = link(link(widget, "Slot"), "Parent");
        if (!parent && ue::class_name(self->outer) == "WidgetTree") {
            const auto tree = ue::object(self->outer);
            if (!tree) return false;
            parent = tree->outer;
        }
        if (!parent || parent == widget) return false;
        widget = parent;
    }
    return false;
}

struct ModalCandidate {
    Addr obj{};
    std::string type;
    std::string kind;
    bool dismissable{};
    std::optional<int64_t> z_order;
    std::optional<ue::Handle> handle;
};

Json scan_widgets(World& w, Json& modal, bool full = false, bool refresh_modals = false) {
    Json::Array active;
    w.modal_dismissable = false;
    const auto base = ue::FindClass("UserWidget");
    if (!base) return active;
    constexpr size_t limit = 4096;
    std::vector<Addr> widgets;
    if (full) {
        widgets = ue::FindLiveObjects(base, limit);
        w.modal_scan_complete = widgets.size() < limit;
    } else {
        const auto now = GetTickCount64();
        // ISSUE-07: refresh_modals bypasses the 250 ms cache so a dialog that opened inside the cache
        // window is part of the evidence execute() judges.
        if (refresh_modals || now >= rt.next_modal_scan) {
            rt.next_modal_scan = now + 250;
            rt.modal_candidates.clear();
            rt.modal_candidates_complete = true;
            std::unordered_map<Addr, bool> modal_classes;
            ue::visit_objects([&](Addr obj, int index) {
                const auto o = ue::read<ue::Object>(obj);
                if (!o || o->index != index || (o->flags & (ue::destroyed | ue::default_object |
                    ue::archetype | ue::uninitialized_obj))) return true;
                const auto [it, inserted] = modal_classes.try_emplace(o->klass);
                if (inserted && ue::is_a(o->klass, base)) {
                    const auto type = ue::object_name(o->klass);
                    it->second = !hook::forbidden(type) && !modal_kind(type).empty();
                }
                if (!it->second) return true;
                if (const auto handle = ue::handle(obj)) rt.modal_candidates.push_back(*handle);
                rt.modal_candidates_complete = rt.modal_candidates.size() < limit;
                return rt.modal_candidates_complete;
            });
        }
        w.modal_scan_complete = rt.modal_candidates_complete;
        for (const auto& handle : rt.modal_candidates)
            if (const auto obj = ue::resolve(handle)) widgets.push_back(obj);
    }
    std::vector<ModalCandidate> candidates;
    for (const auto obj : widgets) {
        const auto type = ue::class_name(obj);
        const auto kind = modal_kind(type);
        if (hook::forbidden(type) || (!full && kind.empty())) continue;
        const auto viewport = widget_on_screen(obj, base);
        if (!viewport && !kind.empty()) {
            w.modal_scan_complete = false;
            if (w.modal_scan_failed_class.empty()) w.modal_scan_failed_class = type;
        }
        if (!viewport.value_or(false)) continue;
        active.push_back(Json{{"class", type}, {"in_viewport", true}, {"visible", true}});
        if (kind.empty()) continue;
        // ISSUE-07: an embedded HUD sub-control is never a blocking modal.
        if (!modal_is_top_level(obj, w.menu_root, w.status_check)) continue;
        candidates.push_back(ModalCandidate{obj, type, kind, modal_is_dismissable(obj, kind),
                                            modal_z_order(obj), ue::handle(obj)});
    }
    std::optional<size_t> chosen;
    if (candidates.size() == 1) {
        chosen = 0;
    } else if (candidates.size() > 1) {
        // ISSUE-07: a dismissable layer must never hide a non-dismissable blocking layer, so the
        // non-dismissable candidates form the precedence group whenever one exists.
        std::vector<size_t> group;
        for (size_t i = 0; i < candidates.size(); ++i)
            if (!candidates[i].dismissable) group.push_back(i);
        if (group.empty())
            for (size_t i = 0; i < candidates.size(); ++i) group.push_back(i);
        // Only a readable, unique maximum ZOrder over every candidate proves the stack top.
        bool all_z_known = true;
        std::optional<int64_t> top;
        size_t top_index = 0, top_count = 0;
        for (size_t i = 0; i < candidates.size(); ++i) {
            const auto& z = candidates[i].z_order;
            if (!z) { all_z_known = false; continue; }
            if (!top || *z > *top) { top = z; top_index = i; top_count = 1; }
            else if (*z == *top) ++top_count;
        }
        bool resolved = false;
        size_t winner = 0;
        if (group.size() == 1) {
            resolved = true;
            winner = group.front();
        } else {
            std::optional<int64_t> best;
            size_t ties = 0;
            resolved = true;
            for (const auto i : group) {
                const auto& z = candidates[i].z_order;
                if (!z) { resolved = false; break; }
                if (!best || *z > *best) { best = z; winner = i; ties = 1; }
                else if (*z == *best) ++ties;
            }
            if (!best || ties != 1) resolved = false;
        }
        // A dismissable window proven to sit above the reported non-dismissable one, or any stack
        // whose top cannot be proven, is ambiguous: it is never closed blindly.
        if (!resolved) {
            w.modal_ambiguous = true;
            w.modal_scan_complete = false;
            // Still surface the non-dismissable layer so ordinary actions keep reporting
            // modal_blocking; without one the empty modal plus the incomplete scan fails closed.
            for (size_t i = 0; i < candidates.size(); ++i)
                if (!candidates[i].dismissable) { chosen = i; break; }
        } else {
            chosen = winner;
            if (!all_z_known || top_count != 1 || top_index != winner) {
                w.modal_ambiguous = true;
                w.modal_scan_complete = false;
            }
        }
    }
    if (chosen) {
        const auto& candidate = candidates[*chosen];
        w.active_modal = candidate.obj;
        w.modal_dismissable = candidate.dismissable;
        const auto id = candidate.handle ? candidate.kind + "-" +
            std::to_string(candidate.handle->idx) + "-" + std::to_string(candidate.handle->ser)
            : candidate.kind;
        Json::Array options;
        const auto count = get(candidate.obj, "GetChoiceCount", true);
        if (count.integer() && count.i64() > 0 && count.i64() <= 16)
            for (int i = 0; i < count.i64(); ++i) options.emplace_back(i);
        modal = Json{{"kind", candidate.kind}, {"modal_id", id}, {"widget", candidate.type},
                     {"blocking", true}, {"dismissable", candidate.dismissable},
                     {"options", std::move(options)}};
    }
    if (w.menu_root && modal.null()) {
        const auto open = get(w.menu_root, "IsGameMenuOpen", true);
        if (open.flag()) {
            w.active_modal = w.menu_root;
            // ISSUE-08: game_menu and status_check are registered as never auto-closable.
            w.modal_dismissable = modal_is_dismissable(w.menu_root, "game_menu");
            modal = Json{{"kind", "game_menu"}, {"modal_id", "game_menu"},
                         {"widget", ue::class_name(w.menu_root)}, {"blocking", true},
                         {"dismissable", w.modal_dismissable},
                         {"options", Json::Array{}}};
        }
    }
    if (w.status_check && modal.null() && get(w.status_check, "IsStatusCheckOpen", true).flag()) {
        w.active_modal = w.status_check;
        w.modal_dismissable = modal_is_dismissable(w.status_check, "status_check");
        modal = Json{{"kind", "status_check"}, {"modal_id", "status_check"},
                     {"widget", ue::class_name(w.status_check)}, {"blocking", true},
                     {"dismissable", w.modal_dismissable},
                     {"options", Json::Array{}}};
    }
    return active;
}

Addr drink_data(Addr actor, Addr approved_type) {
    if (!ue::is_instance(actor, approved_type)) return 0;
    const auto data = ue::object_property(actor, "DrinkData");
    return ue::is_instance(data, ue::FindClass("BCS_DrinkDataAsset")) ? data : 0;
}

Json int_array(Addr actor, std::string_view key, int max) {
    if (!actor) return {};
    const auto self = ue::object(actor);
    const auto p = self ? ue::FindProperty(self->klass, key) : std::nullopt;
    if (!p || p->type != "ArrayProperty" || p->size != sizeof(ue::Array) || p->dim != 1) return {};
    const auto inner = ue::at<Addr>(p->field + 0x78); // UE 5.8 FArrayProperty::Inner
    if (!inner || ue::name(ue::at<ue::Name>(ue::at<Addr>(inner + ue::layout.type) + 8)) != "IntProperty" ||
        ue::at<int32_t>(inner + ue::layout.size) != sizeof(int32_t)) return {};
    const auto arr = ue::read_array(actor + p->offset, max);
    if (!arr) return {};
    std::vector<int32_t> list(arr->count);
    if (!ue::read_bytes(arr->data, list.data(), list.size() * sizeof(int32_t), alignof(int32_t))) return {};
    Json::Array result;
    for (const int n : list) result.emplace_back(n);
    return result;
}

Json hand_cards(World& w, const Json& me, const Json& trick_id) {
    const auto list = ue::array_objects(w.progress, "CurrentSkillItems", 32);
    if (!list) return {};
    w.hand = *list;
    if (w.hand.empty()) return Json::Array{};
    const auto skill = ue::FindClass("BCS_SkillItemDataAsset");
    const auto game = ue::object(w.game);
    const auto can_use = game ? ue::FindFunction(game->klass, "CanUseTrick") : 0;
    const auto cost = get(w.game, "GetTrickUseCoinCost", true);
    // ISSUE-04: the panel's per-slot card controls participate in the usability decision when the
    // reflected array matches the live hand length. A missing or unreadable control never vetoes.
    std::optional<std::vector<Addr>> card_widgets;
    const auto panel = w.hand_panel ? w.hand_panel : w.hand_widget;
    if (panel) {
        for (const auto member : {"CardWidgets", "SkillCardWidgets", "HandCardWidgets"}) {
            const auto slot_widgets = ue::array_objects(panel, member, 32);
            if (slot_widgets && slot_widgets->size() == w.hand.size()) {
                card_widgets = *slot_widgets;
                break;
            }
        }
    }
    Json::Array cards;
    for (size_t i = 0; i < w.hand.size(); ++i) {
        const auto item = w.hand[i];
        if (!ue::is_instance(item, skill)) return {};
        const auto face_down = prop(item, "bIsFaceDown");
        const auto sealed = prop(item, "bIsSealed");
        Json row{{"idx", i}, {"face_up", face_down.boolean() && !face_down.flag()},
                 {"id", {}}, {"lv", {}}, {"name", {}}, {"threshold", {}}, {"cost", {}},
                 {"blocked", sealed.flag() ? "trick" : "unknown"},
                 {"usable", sealed.flag() ? Json(false) : Json{}}};
        if (row.get("face_up").flag()) {
            row["id"] = prop(item, "SkillItemID");
            row["name"] = prop(item, "ItemName");
            auto threshold = prop(item, "RequiredAlcohol");
            const auto ranks = int_array(item, "RankRequiredAlcohol", 8);
            const auto& id = row.get("id");
            const auto rank = id.integer() ? get_with_int(w.progress, "GetSkillRank", "SkillItemID", id.i64()) : Json{};
            // The hand item's RequiredAlcohol is the requirement the game and
            // the card face use; GetSkillRank tracks unlocked ranks and can be
            // higher.  Prefer the rank whose table entry matches the item.
            int lv = 0;
            if (threshold.integer()) {
                for (size_t k = 0; k < ranks.arr().size(); ++k)
                    if (ranks.arr()[k].i64() == threshold.i64()) { lv = static_cast<int>(k) + 1; break; }
            }
            if (!lv && rank.i64() >= 1) lv = static_cast<int>(std::min<int64_t>(rank.i64(), ranks.arr().size() ? ranks.arr().size() : 1));
            if (lv >= 1 && static_cast<size_t>(lv) <= ranks.arr().size())
                threshold = ranks.arr()[static_cast<size_t>(lv) - 1];
            else if (lv < 1 && ranks.arr().size() == 1) { lv = 1; threshold = ranks.arr().front(); }
            if (lv >= 1) row["lv"] = lv;
            if (threshold.integer() && threshold.i64() < 0) {
                threshold = me.get("max").integer() ?
                    Json(me.get("max").i64() + threshold.i64()) : Json{};
            }
            if (threshold.integer() && trick_id.i64() == 9) threshold = threshold.i64() + 20;
            const auto is_percent = prop(item, "bRequiredAlcoholIsPercentage");
            if (is_percent.flag()) threshold = {};
            row["threshold"] = threshold;
            if (cost.integer()) row["cost"] = cost;
            const auto& alcohol = me.get("alcohol");
            const auto& coins = me.get("coins");
            const bool knows_threshold = threshold.integer() && alcohol.number();
            const bool below_threshold = knows_threshold && alcohol.real() < threshold.i64();
            const bool below_cost = cost.integer() && coins.integer() && coins.i64() < cost.i64();

            Json usable, reason;
            if (can_use) {
                const auto call = ue::InvokeUFunction(w.game, can_use, Json{{"SkillItem", ue::handle_json(item)}},
                                                      rt.pe_index, true);
                if (!call.error) {
                    usable = call.value.get("ret");
                    reason = call.value.get("out").get("OutReason");
                }
            }
            if (sealed.flag()) usable = false;
            if (!usable.boolean())
                usable = knows_threshold && !below_threshold && cost.integer() && cost.i64() >= 0 &&
                         coins.integer() && !below_cost && sealed.boolean();
            row["usable"] = usable;
            row["blocked"] = usable.flag() ? "none" : sealed.flag() ? "trick" :
                below_threshold ? "threshold" : below_cost ? "coins" :
                reason.integer() && reason.i64() != 0 ? "trick" : "unknown";
        }
        // A slot control that is explicitly not selectable, disabled or not hit-testable vetoes a
        // card the data layer advertised as usable. Unreadable controls leave the card untouched.
        const auto control = card_widgets && i < card_widgets->size() ? (*card_widgets)[i] : 0;
        if (row.get("usable").flag() && control) {
            bool veto = false;
            const auto selectable = prop(control, "bCanSelect");
            const auto card_can_use = prop(control, "CanUseCard");
            if (selectable.boolean()) veto = !selectable.flag();
            else if (card_can_use.boolean()) veto = !card_can_use.flag();
            const auto control_shown = widget_visibility(control);
            if (control_shown && (*control_shown == 1 || *control_shown == 2 || *control_shown == 3))
                veto = true;
            const auto control_enabled = widget_enabled(control);
            if (control_enabled && !*control_enabled) veto = true;
            if (veto) row["usable"] = false;
        }
        cards.push_back(std::move(row));
    }
    return cards;
}

Json settings(const World& w, std::string_view action, std::string_view cost_fn,
              std::string_view available_fn, const Json& reroll_count = Json{}) {
    Json cost;
    if (action == "reroll_board" && w.ga_play_board) cost = prop(w.ga_play_board, "RerollCost");
    if (!cost.integer()) cost = get(w.game, cost_fn, true);
    if (action == "reroll_board" && !cost.integer() && reroll_count.integer())
        cost = get_with_int(w.game, cost_fn, "RerollCount", reroll_count.i64());
    if (action == "change_trick" && !cost.integer()) cost = get(w.game, "GetCoinChangeFamRuleCost", true);
    if (!cost.integer() || cost.i64() < 0) cost = {};
    auto available = get(w.game, available_fn, true);
    const auto found = rt.bindings.values.find(action);
    if (found != rt.bindings.values.end() && found->second.verified &&
        !found->second.enabled_widget.empty()) {
        const auto& b = found->second;
        Addr owner = 0;
        if (b.target == "board") owner = w.board;
        else if (b.target == "director") owner = w.director;
        else if (b.target == "game") owner = w.game;
        else if (b.target == "menu_root") owner = w.menu_root;
        else if (b.target == "hand_widget") owner = w.hand_widget;
        else if (b.target == "choice_widget") owner = w.choice_widget;
        if (ue::is_instance(owner, ue::FindClass(b.klass))) {
            const auto control = link(owner, b.enabled_widget);
            if (ue::is_instance(control, ue::FindClass("Widget")) &&
                widget_on_screen(control, ue::FindClass("UserWidget")).value_or(false))
                available = get(control, "GetIsEnabled", true);
        }
    }
    if (action == "reroll_board" || action == "change_trick") {
        // ISSUE-03: the logical quote (CanReroll / CanChangeFamRule) and the real left button must
        // both be true. The coin balance is never used to infer readiness, and an undecidable
        // button keeps the quote undecidable instead of advertising a pressable action.
        if (!w.choice_left_ready) available = {};
        else if (!*w.choice_left_ready) available = false;
        else if (!available.boolean()) available = true;
    }
    return {{"cost", cost}, {"available", available}};
}

struct WorldClass {
    std::string_view type;
    Addr World::*member;
    bool widget = false;
    std::string_view choice_link{};
};
constexpr WorldClass world_classes[]{
    {"MainGameSubsystem", &World::game},
    {"PlayerProgressSubsystem", &World::progress},
    {"BCS_HandCardsWidget", &World::hand_widget, true},
    {"BCS_MenuRootWidget", &World::menu_root, true},
    {"BCS_ActorSelectionSubsystem", &World::actor_selection},
    {"BCS_StatusCheckSubsystem", &World::status_check},
    {"GA_MainGameState_PlayDrinkToBoard_C", &World::ga_play_board, false, "WB Choise"},
    {"GA_MainGameState_SelectTrickCard_C", &World::ga_select_trick},
    {"GA_MainGameState_SelectGlassPlayer_C", &World::ga_select_glass},
    {"GA_MainGameState_SuggestChangeRules_C", &World::ga_suggest_rules, false, "WB_Choise"},
    {"WB_CoinFlip_C", &World::coin_flip_widget, true},
    {"BP_DrinkBoard_C", &World::drink_board},
};

Addr select_instance(std::string_view type) {
    const auto it = rt.singletons.find(type);
    return it == rt.singletons.end() ? 0 : ue::resolve(it->second);
}

void refresh_world_instances() {
    rt.next_world_scan = GetTickCount64() + 250;
    // ISSUE-02: the choice owner is resolved from these per-phase candidate lists instead of a
    // global WB_Choise_C scan, so an unrelated fading instance can never be adopted.
    rt.ga_play_board_candidates.clear();
    rt.ga_suggest_rules_candidates.clear();
    rt.ga_select_trick_candidates.clear();
    constexpr size_t count = std::size(world_classes);
    std::array<Addr, count> bases{};
    std::array<std::vector<ue::Handle>, count> candidates;
    for (size_t i = 0; i < count; ++i) bases[i] = ue::FindClass(world_classes[i].type);
    std::unordered_map<Addr, std::bitset<count>> matches;
    ue::visit_objects([&](Addr obj, int index) {
        const auto o = ue::read<ue::Object>(obj);
        if (!o || o->index != index || (o->flags & (ue::destroyed | ue::default_object |
            ue::archetype | ue::uninitialized_obj))) return true;
        const auto [it, inserted] = matches.try_emplace(o->klass);
        if (inserted)
            for (size_t i = 0; i < count; ++i) it->second[i] = ue::is_a(o->klass, bases[i]);
        if (it->second.any())
            if (const auto h = ue::handle(obj))
                for (size_t i = 0; i < count; ++i)
                    if (it->second[i]) candidates[i].push_back(*h);
        return true;
    });

    const auto user_widget = ue::FindClass("UserWidget");
    for (size_t i = 0; i < count; ++i) {
        if (world_classes[i].type == "GA_MainGameState_PlayDrinkToBoard_C")
            rt.ga_play_board_candidates = candidates[i];
        else if (world_classes[i].type == "GA_MainGameState_SuggestChangeRules_C")
            rt.ga_suggest_rules_candidates = candidates[i];
        else if (world_classes[i].type == "GA_MainGameState_SelectTrickCard_C")
            rt.ga_select_trick_candidates = candidates[i];
    }
    rt.singletons.clear();
    for (size_t i = 0; i < count; ++i) {
        const auto& target = world_classes[i];
        const auto& objects = candidates[i];
        if (objects.empty()) continue;
        auto best = objects.front();
        if (objects.size() > 1) {
            auto priority = [&](Addr object) {
                const auto widget = target.widget ? object :
                    target.choice_link.empty() ? 0 : link(object, target.choice_link);
                if (!widget) return 0;
                return widget_on_screen(widget, user_widget).value_or(false) ? 2 : 1;
            };
            int best_priority = priority(best.ptr);
            for (size_t n = 1; n < objects.size(); ++n) {
                const auto& candidate = objects[n];
                const int candidate_priority = priority(candidate.ptr);
                if (std::tie(candidate_priority, candidate.ser, candidate.idx) >
                    std::tie(best_priority, best.ser, best.idx)) {
                    best = candidate;
                    best_priority = candidate_priority;
                }
            }
        }
        rt.singletons.emplace(target.type, best);
    }
}

// ISSUE-02: only the GA that belongs to the current phase may own the choice widget, and the
// member name differs per phase ("WB Choise" at the drink table, "WB_Choise" for the fam rule
// prompt). Multiple live candidates or a widget on its way out are reported as unknown rather
// than silently picking one.
void resolve_choice(World& w, std::string_view phase) {
    w.choice_owner = 0;
    w.choice_widget = 0;
    w.choice_ambiguous = false;
    w.choice_exiting = false;
    if (phase != "play_board" && phase != "suggest_rules") return;
    const auto type = ue::FindClass("WB_Choise_C");
    const auto user_widget = ue::FindClass("UserWidget");
    if (!type || !user_widget) return;
    const bool play = phase == "play_board";
    const auto& candidates = play ? rt.ga_play_board_candidates : rt.ga_suggest_rules_candidates;
    const std::string_view member = play ? "WB Choise" : "WB_Choise";
    std::vector<Addr> widgets;
    Addr owner = 0;
    bool off_screen = false;
    for (const auto& candidate : candidates) {
        const auto ga = ue::resolve(candidate);
        if (!ga) continue;
        // A definite bIsActive=false means this ability cannot own the live interaction. When the
        // property is absent or unreadable the member and viewport evidence decide instead.
        const auto active = prop(ga, "bIsActive");
        if (active.boolean() && !active.flag()) continue;
        const auto choice = link(ga, member);
        if (!ue::is_instance(choice, type)) continue;
        if (!widget_on_screen(choice, user_widget).value_or(false)) {
            off_screen = true;
            continue;
        }
        if (std::find(widgets.begin(), widgets.end(), choice) != widgets.end()) continue;
        widgets.push_back(choice);
        if (!owner) owner = ga;
    }
    if (widgets.empty()) {
        // The owning GA still holds an instance, but it has already left the screen.
        w.choice_exiting = off_screen;
        return;
    }
    if (widgets.size() > 1) {
        w.choice_ambiguous = true;
        return;
    }
    if (choice_widget_exiting(widgets.front())) {
        w.choice_exiting = true;
        return;
    }
    w.choice_owner = owner;
    w.choice_widget = widgets.front();
    if (play) {
        w.ga_play_board = owner;
        if (const auto board = link(owner, "Drink Board")) w.drink_board = board;
    } else {
        w.ga_suggest_rules = owner;
    }
}

// ISSUE-04: resolve the hand panel (WB Cards / WB_Cards / BCS_HandCardsWidget) owned by the GA
// that is actually running the select_trick interaction. Only the panel of the active, unambiguous
// GA is accepted; a panel on its way out or one of several candidates is reported and never used.
void resolve_hand_panel(World& w, std::string_view phase) {
    w.trick_owner = 0;
    w.hand_panel = 0;
    w.hand_panel_ambiguous = false;
    w.hand_panel_exiting = false;
    w.trick_cancel_active = false;
    w.play_card_ready.reset();
    w.skip_trick_ready.reset();
    if (phase != "select_trick") return;
    // The skill item selected for cancellation / targeting is its own sub-state; the hand is not
    // the active input surface while it exists.
    w.trick_cancel_active = link(w.game, "TrickCancelSkillItem") != 0;
    const auto user_widget = ue::FindClass("UserWidget");
    if (!user_widget) return;
    const auto hand_widget_class = ue::FindClass("BCS_HandCardsWidget");
    std::vector<Addr> active, owners, panels;
    for (const auto& candidate : rt.ga_select_trick_candidates) {
        const auto ga = ue::resolve(candidate);
        if (!ga) continue;
        // A definite bIsActive=false means this ability cannot own the live interaction.
        const auto running = prop(ga, "bIsActive");
        if (running.boolean() && !running.flag()) continue;
        if (std::find(active.begin(), active.end(), ga) == active.end()) active.push_back(ga);
    }
    bool off_screen = false;
    for (const auto ga : active) {
        Addr panel = 0;
        for (const auto member : hand_panel_members) {
            const auto value = link(ga, member);
            if (ue::is_instance(value, user_widget)) { panel = value; break; }
        }
        // Same-match fallback: only when a single GA is active, the director's hand widget is
        // alive and still on screen. A panel that is already leaving is never accepted.
        if (!panel && active.size() == 1 && w.hand_widget &&
            (!hand_widget_class || ue::is_instance(w.hand_widget, hand_widget_class)) &&
            !widget_is_exiting(w.hand_widget) &&
            widget_on_screen(w.hand_widget, user_widget).value_or(false))
            panel = w.hand_widget;
        if (!panel || !ue::is_instance(panel, user_widget)) continue;
        if (!widget_on_screen(panel, user_widget).value_or(false)) {
            off_screen = true;
            continue;
        }
        // Deduplicate by panel pointer: two GAs sharing one panel is still one panel.
        if (std::find(panels.begin(), panels.end(), panel) != panels.end()) continue;
        panels.push_back(panel);
        owners.push_back(ga);
    }
    if (panels.empty()) {
        // The owning GA still holds a panel, but it has already left the screen.
        w.hand_panel_exiting = off_screen;
        return;
    }
    if (panels.size() > 1) {
        w.hand_panel_ambiguous = true;
        return;
    }
    const auto panel = panels.front();
    if (widget_is_exiting(panel)) {
        w.hand_panel_exiting = true;
        return;
    }
    w.trick_owner = owners.front();
    w.hand_panel = panel;
    w.ga_select_trick = owners.front();
    if (ue::is_instance(panel, hand_widget_class)) w.hand_widget = panel;
}

World locate_world(Json& tags, std::string& phase, bool& has_glasses) {
    const bool scanned = GetTickCount64() >= rt.next_world_scan;
    if (scanned) refresh_world_instances();
    World w;
    auto bind = [&] {
        for (const auto& target : world_classes) w.*target.member = select_instance(target.type);
        w.director = link(w.game, "MainGameDirector");
        w.board = link(w.game, "Board");
        w.player = link(w.game, "Player");
        w.bartender = link(w.game, "Bartender");
        if (const auto hand = link(w.director, "HandCardsWidget")) w.hand_widget = hand;
        w.discard_selection = link(w.hand_widget, "DiscardSelection");
        w.glasses.clear();
        const auto gph = link(w.game, "GlassPlacementHandler");
        if (const auto glasses = ue::array_objects(gph, "GlassesOnBoard", 32); glasses && !glasses->empty())
            w.glasses = *glasses;
        else if (const auto glasses = ue::array_objects(w.board, "Glasses", 32))
            w.glasses = *glasses;
        has_glasses = std::any_of(w.glasses.begin(), w.glasses.end(), [](Addr p) { return p != 0; });
        tags = active_tags(link(w.director, "AbilitySystem"));
        phase = get_phase(tags, has_glasses);
    };
    bind();
    // ISSUE-02: a phase GA created after the last 250 ms world scan would leave its owned widget
    // unseen until the next tick, so refresh once more within this same frame.
    const auto has_choice = [&](const std::vector<ue::Handle>& list, std::string_view member) {
        const auto type = ue::FindClass("WB_Choise_C");
        if (!type) return true; // The class is not available yet; the periodic scan will catch up.
        return std::any_of(list.begin(), list.end(), [&](const ue::Handle& handle) {
            const auto ga = ue::resolve(handle);
            return ga && ue::is_instance(link(ga, member), type);
        });
    };
    const bool missing =
        (phase == "play_board" && !has_choice(rt.ga_play_board_candidates, "WB Choise")) ||
        (phase == "suggest_rules" && !has_choice(rt.ga_suggest_rules_candidates, "WB_Choise"));
    // ISSUE-04: the SelectTrick GA that owns the hand panel may also be created after the last world
    // scan; refresh once in this frame when no candidate currently exposes a panel.
    const auto has_hand_panel = [&] {
        return std::any_of(rt.ga_select_trick_candidates.begin(), rt.ga_select_trick_candidates.end(),
                           [&](const ue::Handle& handle) {
            const auto ga = ue::resolve(handle);
            if (!ga) return false;
            return std::any_of(std::begin(hand_panel_members), std::end(hand_panel_members),
                               [&](const auto member) { return link(ga, member) != 0; });
        });
    };
    const bool missing_hand = phase == "select_trick" && !has_hand_panel();
    if ((missing || missing_hand) && !scanned) {
        refresh_world_instances();
        bind();
    }
    if (const auto board = link(w.ga_play_board, "Drink Board")) w.drink_board = board;
    return w;
}

std::string glass_key(const ue::Handle& handle) {
    return std::to_string(handle.idx) + "-" + std::to_string(handle.ser);
}

// ISSUE-02: identity token for the internal decision version. It never carries a raw pointer and
// stays out of the public snapshot.
std::string handle_token(Addr p) {
    const auto h = p ? ue::handle(p) : std::optional<ue::Handle>{};
    return h ? std::to_string(h->idx) + "-" + std::to_string(h->ser) : std::string{};
}

void remember_selected_glasses(const World& w) {
    for (size_t slot = 0; slot < w.glasses.size(); ++slot) {
        const auto glass = w.glasses[slot];
        const auto who = link(glass, "SelectedBy");
        if (!who || (who != w.player && who != w.bartender)) continue;
        if (const auto h = ue::handle(glass)) {
            auto& selected = who == w.player ? rt.selected_glass_player : rt.selected_glass_bartender;
            selected = std::pair{static_cast<int>(slot), *h};
        }
    }
}

void update_context(const World& w, std::string_view phase, bool in_game) {
    // Keep board_handle bound to the live Board object across transient deal/cup animations (P1-2).
    const auto board = w.board ? ue::handle(w.board) : std::optional<ue::Handle>{};
    const bool new_match = !same_handle(board, rt.board_handle);
    if (new_match && board) ++rt.match_seq;
    // ISSUE-14: play_board and the shuffle that follows it are two batches of the same round. The
    // confirmed public menu belongs to both, so the shuffle entry must be distinguished from an
    // ordinary play_board entry instead of clearing the menu unconditionally.
    const bool entering_play_board = phase == "play_board" && rt.phase != "play_board";
    const bool entering_shuffle = phase == "shuffle" && rt.phase != "shuffle";
    const bool new_deal = new_match || entering_play_board || entering_shuffle;
    if (new_deal) {
        if (in_game || board) ++rt.deal_seq;
        rt.consumed_degrees.clear();
        rt.selected_glass_player.reset();
        rt.selected_glass_bartender.reset();
        rt.drink_signatures.clear();
        rt.last_drink_us[0] = rt.last_drink_us[1] = 0;
        rt.last_drink_degree[0] = rt.last_drink_degree[1] = 0.0;
        rt.last_drink_key[0].clear();
        rt.last_drink_key[1].clear();
        // ISSUE-14: only a non-first deal entering shuffle with a menu confirmed in its play_board
        // keeps that menu, and the hand-over is consumed exactly once. Every other entry (a new
        // match, a new play_board, or a shuffle without a confirmation) starts from no menu.
        if (!new_match && entering_shuffle && rt.public_menu_carry_to_shuffle && rt.public_menu.array()) {
            rt.public_menu_carry_to_shuffle = false;
        } else {
            rt.public_menu = {};
            rt.public_menu_carry_to_shuffle = false;
        }
    }
    if (new_deal || (phase == "select_glass" && rt.phase != phase))
        rt.active_drink_action_id.clear();
    rt.board_handle = board;
    rt.in_game = in_game;
    rt.phase = phase;
}

Json public_glasses(const World& w, std::string_view phase, Json& focus_glass, Json& allowed) {
    Json::Array glasses, selectable;
    const auto type = ue::FindClass("BCS_Glass");
    bool all_selectable_known = !w.glasses.empty();
    for (size_t slot = 0; slot < w.glasses.size(); ++slot) {
        const auto glass = w.glasses[slot];
        if (!ue::is_instance(glass, type)) {
            all_selectable_known = false;
            glasses.push_back(Json{{"slot", slot}, {"deg", {}}, {"deg_source", {}},
                                   {"destroyed", {}}, {"blessings", {}}});
            continue;
        }
        Json degree, degree_source;
        if (phase != "play_board" && phase != "shuffle" && phase != "other" && !phase.empty()) {
            const auto gh = ue::handle(glass);
            const auto gkey = gh ? glass_key(*gh) : std::string{};
            const auto it = gkey.empty() ? rt.consumed_degrees.end() : rt.consumed_degrees.find(gkey);
            if (it != rt.consumed_degrees.end()) {
                degree = it->second; degree_source = "drink";
            } else if (prop(glass, "bIsOpenedToPlayer").flag()) {
                degree = prop(drink_data(glass, type), "Alcohol");
                if (degree.integer()) degree_source = "check";
            }
        }
        if (phase == "select_glass" && prop(glass, "bIsFocusing").flag()) {
            focus_glass = focus_glass.null() ? Json(slot) : Json(-1);
        }
        const auto can_pick = prop(glass, "bSelectableByScript");
        // ISSUE-05: a destroyed cup is never selectable, even when the script flag still reads true.
        const auto destroyed = prop(glass, "bIsDestroyed");
        all_selectable_known &= can_pick.boolean();
        if (can_pick.flag() && !destroyed.flag()) selectable.emplace_back(slot);
        glasses.push_back(Json{{"slot", slot}, {"deg", degree}, {"deg_source", degree_source},
                               {"destroyed", destroyed},
                               {"blessings", prop(glass, "BlessingCount")}});
    }
    if (phase == "select_glass" && all_selectable_known) allowed = std::move(selectable);
    return glasses;
}

Json board_menu(const World& w, Json& focus_bottle, Json& derived_bonus) {
    std::optional<std::vector<Addr>> list;
    if (w.drink_board) list = ue::array_objects(w.drink_board, "Spawned Drinks", 32);
    if ((!list || list->empty()) && ue::is_instance(w.board, ue::FindClass("BP_Board_C")))
        list = ue::array_objects(w.board, "Watch Drinks", 32);
    if (!list || list->empty()) return {};
    const auto type = ue::FindClass("BCS_Drink");
    Json::Array bottles, degrees;
    bool complete = true;
    int64_t base_points = 0, special_count = 0;
    std::unordered_map<int64_t, int> deg_counts;
    for (size_t i = 0; i < list->size(); ++i) {
        const auto actor = (*list)[i];
        const auto data = drink_data(actor, type);
        const auto degree = prop(data, "Alcohol");
        const auto is_special = prop(data, "bIsSpecial");
        if (degree.integer()) {
            degrees.push_back(degree);
            base_points += degree.i64();
            ++deg_counts[degree.i64()];
        } else complete = false;
        if (is_special.flag()) ++special_count;
        bottles.push_back(Json{{"slot", i}, {"degree", degree}, {"name", prop(data, "DrinkName")},
                               {"is_special", is_special}});
        if (ue::is_instance(actor, ue::FindClass("BP_Drink_C")) && prop(actor, "IsFocused").flag())
            focus_bottle = focus_bottle.null() ? Json(i) : Json(-1);
    }
    if (complete) {
        rt.public_menu = std::move(degrees);
        // ISSUE-14: a fully read menu is the batch's confirmed menu. It survives the following
        // shuffle entry and is then cleared again by update_context.
        rt.public_menu_carry_to_shuffle = true;
        bool has_same = false;
        for (const auto& [d, c] : deg_counts) if (c >= 2) has_same = true;
        const double mult = has_same ? 1.5 : 1.0;
        derived_bonus = Json{{"base_points", base_points}, {"same_type_multiplier", mult},
                             {"special_count", special_count},
                             {"coin_bonus", static_cast<int64_t>(base_points * mult + special_count * 10)}};
    } else {
        rt.public_menu = {};
        rt.public_menu_carry_to_shuffle = false;
    }
    return bottles;
}

bool example_layout(const ue::Layout& l) {
    const auto glass = ue::FindClass("BCS_Glass");
    const auto progress = ue::FindClass("PlayerProgressSubsystem");
    const auto component = ue::FindClass("ActorComponent");
    const auto glasses = ue::properties(glass, l);
    const auto progress_properties = ue::properties(progress, l);
    const auto component_properties = ue::properties(component, l);
    if (!glasses || !progress_properties || !component_properties) return false;
    auto match = [](const auto& props, std::string_view key, std::string_view type, int offset) {
        return std::find_if(props.begin(), props.end(), [&](const auto& p) {
            return p.key == key && p.type == type && p.offset == offset;
        });
    };
    const auto a = match(*component_properties, "bAutoActivate", "BoolProperty", 154);
    const auto b = match(*component_properties, "bIsActive", "BoolProperty", 154);
    return match(*glasses, "bIsOpenedToPlayer", "BoolProperty", 749) != glasses->end() &&
           match(*progress_properties, "CurrentCoins", "IntProperty", 568) != progress_properties->end() &&
           a != component_properties->end() && b != component_properties->end() &&
           a->bits.field_mask != b->bits.field_mask;
}

} // namespace

bool hand_widget_on_screen(Addr widget) {
    return widget && widget_on_screen(widget, ue::FindClass("UserWidget")).value_or(false);
}

std::optional<bool> widget_in_viewport(Addr widget) {
    // P0-1: the interaction latch only releases on a widget when it has provably left the
    // viewport; unknown visibility or a non-widget receiver keeps the latch held.
    const auto base = ue::FindClass("UserWidget");
    if (!widget || !base || !ue::is_instance(widget, base)) return std::nullopt;
    return widget_on_screen(widget, base);
}

bool widget_is_exiting(Addr widget) {
    // ISSUE-03: generalised from WB_Choise_C. A widget that is gone, not a UserWidget, off screen,
    // playing FadeOut/Fade Out or already transparent must never be pressed again.
    if (!widget) return true;
    const auto base = ue::FindClass("UserWidget");
    if (!base || !ue::is_instance(widget, base)) return true;
    const auto viewport = widget_in_viewport(widget);
    if (viewport && !*viewport) return true;
    auto animation = link(widget, "FadeOut");
    if (!animation) animation = link(widget, "Fade Out");
    if (animation) {
        const auto fn = ue::FindFunction(base, "IsAnimationPlaying");
        const auto sig = fn ? ue::signature(fn) : std::optional<ue::Signature>{};
        if (sig) {
            // The parameter name comes from reflection instead of a guessed literal.
            const auto param = std::find_if(sig->params.begin(), sig->params.end(), [](const auto& p) {
                return p.type == "ObjectProperty" && !(p.flags & (ue::cpf_out | ue::cpf_return));
            });
            if (param != sig->params.end()) {
                // A pure query: the side-effect gate is bypassed exactly like the other built-in
                // getters, and the returned bool is the only value consumed.
                const auto call = ue::InvokeUFunction(widget, fn,
                    Json{{param->key, ue::handle_json(animation)}}, rt.pe_index, true);
                if (!call.error && call.value.get("ret").flag()) return true;
            }
        }
    }
    const auto opacity = prop(widget, "RenderOpacity");
    if (opacity.number() && opacity.real() <= 0.05) return true;
    return false;
}

std::optional<bool> widget_input_ready(Addr control, Addr owner_widget) {
    const auto widget_class = ue::FindClass("Widget");
    const auto user_widget = ue::FindClass("UserWidget");
    const auto button_class = ue::FindClass("Button");
    if (!control || !widget_class || !user_widget || !ue::is_instance(control, widget_class))
        return std::nullopt;
    // A widget that is still leaving can never accept input, whatever its flags say.
    if (owner_widget && ue::is_instance(owner_widget, user_widget) && widget_is_exiting(owner_widget))
        return false;

    const auto enabled = widget_enabled(control);
    if (!enabled) return std::nullopt;
    if (!*enabled) return false;
    const auto shown = widget_visibility(control);
    if (!shown) return std::nullopt;
    // Collapsed/Hidden are not on screen; HitTestInvisible also blocks every child of the subtree.
    if (*shown == 1 || *shown == 2 || *shown == 3) return false;
    const bool nested = ue::is_instance(control, user_widget);
    if (!nested) {
        // A Button (or any plain widget) is only pressed when it is exactly Visible; its own
        // SelfHitTestInvisible state forwards the press to no child.
        if (*shown != 0) return false;
    } else {
        // ISSUE-04: a top level UserWidget that is itself in the viewport is already pressable;
        // it has no WidgetTree parent, so the ancestor walk below would otherwise reject it.
        if (widget_is_exiting(control)) return false;
        const auto viewport = get(control, "IsInViewport", true);
        if (viewport.boolean() && viewport.flag()) return true;
        if (!button_class) return std::nullopt; // Cannot enumerate Button children: fail closed.
        const auto ready = nested_button_ready(control, user_widget, button_class);
        if (ready && !*ready) return false;
    }

    // Walk up to the viewport top level UserWidget; 3/4 are visible, 4 alone can still be clicked
    // through to a child, so ancestors may be 0 or 4 but never 1/2/3.
    auto current = control;
    for (int depth = 0; depth < 32; ++depth) {
        const auto parent = widget_parent(current, user_widget);
        if (!parent) return false; // Root reached without IsInViewport: certainly not pressable.
        if (parent == current) return std::nullopt;
        const auto ancestor_shown = widget_visibility(parent);
        if (!ancestor_shown) return std::nullopt;
        if (*ancestor_shown == 1 || *ancestor_shown == 2 || *ancestor_shown == 3) return false;
        const auto ancestor_enabled = widget_enabled(parent);
        if (ancestor_enabled && !*ancestor_enabled) return false;
        if (ue::is_instance(parent, user_widget)) {
            if (widget_is_exiting(parent)) return false;
            const auto viewport = get(parent, "IsInViewport", true);
            if (!viewport.boolean()) return std::nullopt;
            if (viewport.flag()) return true;
        }
        current = parent;
    }
    return std::nullopt;
}

bool choice_widget_exiting(Addr widget) {
    return widget_is_exiting(widget);
}

namespace {
// ISSUE-04: readiness of the hand panel itself, not of one of its nested buttons. Exactly Visible
// or SelfHitTestInvisible, enabled unless provably disabled, in the viewport, not fading out, and
// no disabled/HitTestInvisible ancestor. Unreadable state fails closed.
bool panel_input_ready(Addr panel) {
    const auto user_widget = ue::FindClass("UserWidget");
    if (!panel || !user_widget || !ue::is_instance(panel, user_widget)) return false;
    if (widget_is_exiting(panel)) return false;
    const auto enabled = widget_enabled(panel);
    if (enabled && !*enabled) return false;
    const auto shown = widget_visibility(panel);
    if (!shown || (*shown != 0 && *shown != 4)) return false;
    // Walk to the viewport root, exactly like widget_input_ready: the panel may be top level or a
    // nested UserWidget, and only an ancestor UserWidget with IsInViewport proves reachability.
    bool has_parent = false;
    auto current = panel;
    for (int depth = 0; depth < 32; ++depth) {
        const auto parent = widget_parent(current, user_widget);
        if (!parent) break;
        if (parent == current) return false;
        has_parent = true;
        const auto ancestor_shown = widget_visibility(parent);
        if (!ancestor_shown) return false;
        if (*ancestor_shown == 1 || *ancestor_shown == 2 || *ancestor_shown == 3) return false;
        const auto ancestor_enabled = widget_enabled(parent);
        if (ancestor_enabled && !*ancestor_enabled) return false;
        if (ue::is_instance(parent, user_widget)) {
            if (widget_is_exiting(parent)) return false;
            const auto ancestor_viewport = get(parent, "IsInViewport", true);
            if (!ancestor_viewport.boolean()) return false;
            if (ancestor_viewport.flag()) return true;
        }
        current = parent;
    }
    if (has_parent) return false; // Detached subtree or an exhausted ancestor chain: fail closed.
    const auto viewport = get(panel, "IsInViewport", true);
    return viewport.boolean() && viewport.flag();
}
} // namespace

ModalDismissTarget resolve_modal_dismiss(Addr modal_obj, std::string_view kind) {
    // ISSUE-08: the one registry behind both the snapshot's "dismissable" flag and execute()'s real
    // close call. Confirm/choice/reward/game_menu/status_check/levelup are never auto-closable, and
    // only the registered tutorial/tips classes may be closed at all.
    ModalDismissTarget spec;
    if (!modal_obj) return spec;
    const auto normalized = hook::lower(kind);
    if (normalized != "tutorial" && normalized != "tips") return spec;
    // A verified close entry must take no input parameter. UFunction::NumParms == 0 is direct proof;
    // signature() rejects that case, so larger counts are cross-checked through reflection.
    const auto zero_input = [](Addr fn) {
        const auto count = fn ? ue::read<uint8_t>(fn + 0xb4) : std::optional<uint8_t>{};
        if (!count) return false;
        if (*count == 0) return true;
        const auto sig = ue::signature(fn);
        if (sig) {
            for (const auto& p : sig->params)
                if (!(p.flags & (ue::cpf_out | ue::cpf_return)) || hook::forbidden(p.key))
                    return false;
            return true;
        }
        const auto fields = ue::properties(fn);
        if (!fields) return false;
        for (const auto& p : *fields) {
            if (!(p.flags & ue::cpf_parm)) continue;
            if (!(p.flags & (ue::cpf_out | ue::cpf_return)) || hook::forbidden(p.key)) return false;
        }
        return true;
    };
    const auto self = ue::object(modal_obj);
    if (!self) return spec;
    Addr function = 0;
    // Path 1: the calibrated binding (for example WB_TutorialDialog_C::Confirm).
    const auto it = rt.bindings.values.find("dismiss_modal");
    if (it != rt.bindings.values.end() && it->second.verified && it->second.target == "modal" &&
        it->second.parameters.obj().empty() && !hook::forbidden(it->second.function) &&
        ue::is_instance(modal_obj, ue::FindClass(it->second.klass))) {
        const auto candidate = ue::FindFunction(self->klass, it->second.function);
        if (candidate && zero_input(candidate)) function = candidate;
    }
    // Path 2: help dialogs that do not derive from WB_TutorialDialog_C (for example
    // WB_MainGame_FamTrickHelpDialog_C / WB_SoulTrickHelpDialog_C). Only these exact classes are
    // registered, and only their reflected zero-argument close entries are accepted.
    if (!function) {
        const auto type = hook::lower(ue::class_name(modal_obj));
        if (type == "wb_maingame_famtrickhelpdialog_c" || type == "wb_soultrickhelpdialog_c") {
            for (const auto name : {"Confirm", "Close", "OnClose", "CloseDialog"}) {
                if (hook::forbidden(name)) continue;
                const auto candidate = ue::FindFunction(self->klass, name);
                if (candidate && zero_input(candidate)) { function = candidate; break; }
            }
        }
    }
    if (!function) return spec;
    spec.receiver = modal_obj;
    spec.fn = function;
    spec.supported = true;
    spec.exiting = widget_is_exiting(modal_obj);
    bool controls_ready = false;
    if (!spec.exiting) {
        controls_ready = panel_input_ready(modal_obj);
        if (controls_ready) {
            const auto widget_class = ue::FindClass("Widget");
            // A declared close/confirm button must itself be pressable; a missing or non-widget
            // member fails closed instead of being ignored.
            for (const auto member : {"ConfirmButton", "CloseButton", "OkButton",
                                      "Button_Confirm", "Button_Close"}) {
                if (!ue::FindProperty(self->klass, member)) continue;
                const auto button = link(modal_obj, member);
                const auto ready = ue::is_instance(button, widget_class)
                    ? widget_input_ready(button, modal_obj) : std::optional<bool>(false);
                if (!ready || !*ready) { controls_ready = false; break; }
            }
        }
    }
    spec.ready = spec.supported && !spec.exiting && controls_ready;
    return spec;
}

bool run_selftest() {
    if (!ue::on_gt()) return false;
    rt.selftested = true;
    rt.l2 = false;
    hook::drink_enabled.store(false);
    rt.next_world_scan = rt.next_modal_scan = 0;
    ue::reflection_ready = false;
    Json::Array checks;
    auto report = [&](std::string key, Addr off, bool passed, std::string evidence) {
        checks.push_back(Json{{"field", std::move(key)}, {"offset", off}, {"ok", passed},
                              {"evidence", std::move(evidence)}});
        return passed;
    };
    const auto objects = ue::object_array();
    rt.object_count = objects.count;
    const auto package = ue::item_at(objects, 0).object;
    const auto root = ue::item_at(objects, 1).object;
    const bool names = ue::object_name(package) == "/Script/CoreUObject" &&
                       ue::object_name(root) == "Object";
    const bool array_ok = report("GUObjectArray", ue::objects_rva, objects.chunks && names,
                                 std::to_string(objects.count) + " objects");
    if (array_ok) ue::index_classes();
    const auto progress = ue::FindClass("PlayerProgressSubsystem");
    const auto game = ue::FindClass("MainGameSubsystem");
    const auto blueprint = ue::FindClass("BlueprintGeneratedClass");
    const bool names_ok = report("FNamePool", ue::names_rva, names && game && blueprint,
                                 "CoreUObject, MainGameSubsystem, BlueprintGeneratedClass");
    const auto reroll = names_ok ? ue::FindFunction(game, "GetRerollCost") : 0;
    const bool struct_ok = report("UStruct.Children", 0x48, reroll && ue::FindClass("BCS_Glass") &&
                                  ue::at<Addr>(game + 0x40), "GetRerollCost and SuperStruct");
    bool fields_ok = false;
    if (names_ok && progress) {
        ue::layout = ue::preferred;
        fields_ok = example_layout(ue::layout);
        if (!fields_ok) {
            for (const unsigned child : {0x50u, 0x58u, 0x48u, 0x60u}) {
                for (const unsigned boolean : {0x68u, 0x70u}) {
                    const ue::Layout alternate{child, 0x08, 0x10, 0x20, 0x18,
                                               0x28, 0x2c, 0x30, 0x3c, boolean};
                    if (!example_layout(alternate)) continue;
                    ue::layout = alternate;
                    fields_ok = true;
                    break;
                }
                if (fields_ok) break;
            }
        }
    }
    report("FField/FProperty", ue::layout.child_props, fields_ok, "Glass and CurrentCoins property chains");
    report("FBoolProperty", ue::layout.bool_meta, fields_ok, "BCS_Glass reveal and packed ActorComponent masks");
    bool sig_ok = false;
    unsigned sig_count = 0;
    if (fields_ok && reroll) {
        const auto signature = ue::signature(reroll);
        sig_ok = signature && (signature->flags & ue::native) &&
                 ue::executable_image_address(ue::at<Addr>(reroll + 0xd8));
        for (const auto owner : {game, progress, ue::FindClass("ActorComponent"),
                                ue::FindClass("Object"), ue::FindClass("UserWidget")}) {
            if (!owner) continue;
            for (const auto fn : ue::functions(owner)) {
                if (ue::signature(fn) && ue::executable_image_address(ue::at<Addr>(fn + 0xd8)))
                    ++sig_count;
            }
        }
        if (const auto board = ue::FindClass("BP_Board_C")) {
            for (const auto fn : ue::functions(board)) {
                if (!ue::object_name(fn).starts_with("ExecuteUbergraph_")) continue;
                if ((ue::at<uint32_t>(fn + 0xb0) & ue::native) ||
                    !ue::executable_image_address(ue::at<Addr>(fn + 0xd8))) sig_ok = false;
            }
        }
    }
    report("UFunction", 0xb0, sig_ok && sig_count >= 20,
           std::to_string(sig_count) + " verified signatures");
    Addr pe_probe = root;
    if (array_ok) {
        ue::visit_objects([&](Addr p, int) {
            const auto o = ue::read<ue::Object>(p);
            if (o && o->klass == root && (o->flags & ue::default_object) &&
                ue::object_name(p) == "Default__Object") { pe_probe = p; return false; }
            return true;
        });
    }
    rt.pe_index = ue::pe_vtable_index(pe_probe, hook::entry);
    const auto probe = ue::object(pe_probe);
    const bool pe_ok = report("ProcessEvent", ue::pe_rva,
        rt.fingerprint && hook::installed.load() && probe && rt.pe_index >= 0 &&
        ue::at<Addr>(probe->vtable + sizeof(Addr) * rt.pe_index) == hook::entry,
        "Verified entry prologue, GameThread vtable slot " + std::to_string(rt.pe_index));
    ue::reflection_ready = array_ok && names_ok && struct_ok && fields_ok;
    rt.l2 = ue::reflection_ready && sig_ok && sig_count >= 20 && pe_ok;
    rt.selftest = std::move(checks);
    if (rt.l2) {
        hook::drink_listeners.clear();
        const auto function = ue::FindClass("Function");
        for (const auto fn : ue::FindLiveObjects(function, 250000)) {
            const auto name = ue::object_name(fn);
            if (name == "OnDrinked" || name.starts_with("OnPlayerDrinked") ||
                name.starts_with("OnBartenderDrinked") || name == "OnUpdatedAlcoholByDrink")
                hook::drink_listeners.push_back(fn);
        }
        hook::on_drink = &receive_drink;
        hook::drink_enabled.store(true);
    }
    return rt.l2;
}

void receive_drink(Addr self, Addr fn, Addr params) {
    if (!rt.l2) return;
    const auto game = select_instance("MainGameSubsystem");
    const auto board = link(game, "Board");
    const auto signature = ue::signature(fn);
    if (!board || !signature) return;
    const auto director = link(game, "MainGameDirector");
    const auto live_phase = get_phase(active_tags(link(director, "AbilitySystem")), true);
    if (live_phase == "play_board" || live_phase == "shuffle") return;

    const auto board_handle = ue::handle(board);
    if (!same_handle(board_handle, rt.board_handle)) {
        World w;
        w.board = board;
        update_context(w, live_phase, true);
    }
    const auto gph = link(game, "GlassPlacementHandler");
    auto glasses = ue::array_objects(gph, "GlassesOnBoard", 32);
    if (!glasses || glasses->empty()) glasses = ue::array_objects(board, "Glasses", 32);
    const auto player = link(game, "Player");
    const auto bartender = link(game, "Bartender");
    const auto player_status = link(player, "DrinkerStatus");
    const auto bartender_status = link(bartender, "DrinkerStatus");
    const auto name = ue::object_name(fn);
    const auto glass_type = ue::FindClass("BCS_Glass");
    const auto data_type = ue::FindClass("BCS_DrinkDataAsset");
    auto role_of = [&](Addr object) -> Addr {
        if (!object) return 0;
        if (object == player || object == player_status) return player;
        if (object == bartender || object == bartender_status) return bartender;
        return 0;
    };
    Addr who = name.starts_with("OnPlayerDrinked") ? player :
               name.starts_with("OnBartenderDrinked") ? bartender : role_of(self);
    Addr glass = 0, event_data = 0;
    if (params) for (const auto& p : signature->params) {
        if ((p.flags & (ue::cpf_out | ue::cpf_return)) || p.dim != 1 ||
            p.type != "ObjectProperty" || p.size != sizeof(Addr)) continue;
        const auto value = ue::at<Addr>(params + p.offset);
        if (const auto role = role_of(value)) {
            if (who && who != role) return;
            who = role;
        } else if (ue::is_instance(value, glass_type)) {
            if (glass && glass != value) return;
            glass = value;
        } else if (ue::is_instance(value, data_type)) {
            if (event_data && event_data != value) return;
            event_data = value;
        }
    }
    if (!who && glass) {
        who = role_of(link(glass, "SelectedBy"));
        if (!who) {
            if (rt.selected_glass_player && rt.selected_glass_player->second.ptr == glass) who = player;
            if (rt.selected_glass_bartender && rt.selected_glass_bartender->second.ptr == glass) who = bartender;
        }
    }
    if (!who) return;
    const bool is_player = who == player;
    const auto& remembered = is_player ? rt.selected_glass_player : rt.selected_glass_bartender;
    const bool explicit_glass = glass != 0;
    int slot = -1;
    std::optional<ue::Handle> identity;
    if (glasses) for (size_t i = 0; i < glasses->size(); ++i) {
        const auto actor = (*glasses)[i];
        if (!actor || (glass && glass != actor)) continue;
        if (!glass && role_of(link(actor, "SelectedBy")) != who) continue;
        slot = static_cast<int>(i);
        glass = actor;
        break;
    }
    if (glass) identity = ue::handle(glass);
    if (slot < 0 && remembered && (!glass || same_handle(identity, remembered->second))) {
        slot = remembered->first;
        identity = remembered->second;
        glass = ue::resolve(remembered->second);
    }

    const auto status = is_player ? player_status : bartender_status;
    const auto previous = prop(status, "AlcoholPrevious");
    const auto current = prop(status, "AlcoholCurrent");
    const auto alcohol = current.number() ? std::optional{current.real()} : std::nullopt;
    const auto signature_key = std::tuple{is_player, fn, alcohol};
    auto key = identity ? glass_key(*identity) : std::string{};
    if (!key.empty() && rt.consumed_degrees.contains(key)) {
        if (explicit_glass) return;
        // A callback without a glass can outlive the previous selection.
        key.clear();
        glass = 0;
        slot = -1;
    }
    if (key.empty() && rt.drink_signatures.contains(signature_key)) return;
    Json delta;
    if (previous.integer() && current.integer()) delta = current.i64() - previous.i64();
    else if (previous.number() && current.number()) delta = current.real() - previous.real();

    const auto data = drink_data(glass, glass_type);
    auto degree = prop(data ? data : event_data, "Alcohol");
    const bool nominal = degree.integer();
    if (!nominal) {
        degree = delta;
        if (!degree.number() || degree.real() <= 0) {
            auto last = get(status, "GetLastDrinkAlcoholSum", true);
            if (!last.number()) last = get(game, "GetLastDrinkAlcoholSum", true);
            if (last.number()) degree = std::move(last);
        }
    }
    if (!degree.number()) return;
    // ISSUE-14: a definite cup identity outranks the bounded callback association. Two different
    // cups of the same degree drunk by the same role within 750 ms are two real events and must
    // both be recorded; only a callback without any cup identity may be merged into its sibling.
    const auto now_us = hook::now_us();
    const auto actor_index = is_player ? 0 : 1;
    if (key.empty() && rt.last_drink_us[actor_index] &&
        now_us - rt.last_drink_us[actor_index] < 750000 &&
        std::abs(degree.real() - rt.last_drink_degree[actor_index]) < 0.001) return;
    rt.drink_signatures.insert(signature_key);
    if (!key.empty()) {
        rt.consumed_degrees[key] = degree;
    }
    const auto action_id = !rt.active_drink_action_id.empty() && rt.active_drink_deal_seq == rt.deal_seq
        ? Json(rt.active_drink_action_id) : Json{};
    const auto role = is_player ? "player" : "bartender";
    if (rt.drink_events.size() >= 256) rt.drink_events.pop_front();
    rt.drink_events.push_back(Json{{"event_id", ++rt.event_seq}, {"actor", role}, {"who", role},
        {"slot", slot >= 0 ? Json(slot) : Json{}}, {"glass_key", key.empty() ? Json{} : Json(key)},
        {"action_id", action_id}, {"degree", degree},
        {"deg_nominal", nominal ? degree : Json{}}, {"alcohol_delta", delta},
        {"match_id", "m-" + std::to_string(rt.match_seq)}, {"deal_id", "d-" + std::to_string(rt.deal_seq)}});
    // The association is only updated once the event is really recorded, so a rejected callback
    // never extends the window of the event it failed to duplicate.
    rt.last_drink_us[actor_index] = now_us;
    rt.last_drink_degree[actor_index] = degree.real();
    rt.last_drink_key[actor_index] = key;
}

Snapshot snapshot(int64_t after_event, bool refresh_modals) {
    Snapshot result;
    if (!ue::reflection_ready || rt.pe_index < 0) {
        result.value = error("ERR_SELFTEST_FAILED", "Public snapshot reflection checks have not passed");
        return result;
    }
    auto& w = result.world;
    Json tags;
    std::string phase;
    bool has_glasses = false;
    w = locate_world(tags, phase, has_glasses);
    const auto asc = link(w.director, "AbilitySystem");
    const auto discard_mode = prop(w.hand_widget, "bDiscardMode");
    if (discard_mode.flag() && phase != "post_game") phase = "discard";
    // ISSUE-02: resolve after the discard override so an unrelated phase never keeps an owner.
    resolve_choice(w, phase);
    // ISSUE-04: bind the hand panel to the SelectTrick GA that actually owns it, then derive the
    // real pressability of play_card / skip_trick. It runs before hand_cards() so the per-card
    // slot controls can veto cards the UI has disabled.
    resolve_hand_panel(w, phase);
    if (phase == "select_trick") {
        if (w.trick_cancel_active || discard_mode.flag() || w.hand_panel_exiting) {
            w.play_card_ready = false;
            w.skip_trick_ready = false;
        } else if (w.hand_panel && !w.hand_panel_ambiguous) {
            const auto panel_ok = panel_input_ready(w.hand_panel);
            w.play_card_ready = panel_ok;
            const auto widget_class = ue::FindClass("Widget");
            Addr button = 0;
            bool button_member = false;
            // ISSUE-04: probe the skip / battle-start control by its known member names. A declared
            // member that is missing or not a Widget fails closed; only when the panel exposes none
            // of the names at all does the readiness fall back to the panel itself.
            for (const auto member : {"NavButtonRight", "BattleStartButton", "SkipButton", "RightButton"}) {
                const auto self = ue::object(w.hand_panel);
                if (!self || !ue::FindProperty(self->klass, member)) continue;
                button_member = true;
                const auto candidate = link(w.hand_panel, member);
                if (ue::is_instance(candidate, widget_class)) button = candidate;
                break;
            }
            if (!panel_ok) w.skip_trick_ready = false;
            else if (!button_member) w.skip_trick_ready = true;
            else if (button) w.skip_trick_ready = widget_input_ready(button, w.hand_panel);
            else w.skip_trick_ready = false;
        }
    }
    const bool in_game = w.board && phase != "post_game" &&
        (has_glasses || w.ga_play_board || w.ga_select_trick || w.ga_select_glass ||
         w.ga_suggest_rules || w.choice_widget || w.hand_widget || !phase.empty() ||
         (rt.in_game && same_handle(ue::handle(w.board), rt.board_handle)));
    update_context(w, phase, in_game);
    remember_selected_glasses(w);

    // ISSUE-03: resolve the real input control behind each of the five choice/coin actions. The
    // readiness stays tri-state and is independent from the logical cost quote.
    if (w.choice_widget && !w.choice_exiting) {
        const auto choice = w.choice_widget;
        bool left_blocked = false;
        for (const auto key : {"Disable Press Left", "bDisablePressLeft"}) {
            const auto flag = prop(choice, key);
            if (flag.boolean() && flag.flag()) left_blocked = true;
        }
        if (left_blocked)
            w.choice_left_ready = false;
        else if (const auto left = link(choice, "NavButtonLeft"))
            w.choice_left_ready = widget_input_ready(left, choice);
        if (const auto right = link(choice, "NavButtonRight"))
            w.choice_right_ready = widget_input_ready(right, choice);
    }
    if (w.coin_flip_widget) {
        if (widget_is_exiting(w.coin_flip_widget)) {
            w.coin_flip_ready = false;
        } else {
            Addr button = link(w.coin_flip_widget, "Button_24");
            if (!button) {
                // The component bound event names Button_24 but the member name must be verified;
                // when it is absent only a single live Button child is unambiguous.
                const auto tree = link(w.coin_flip_widget, "WidgetTree");
                const auto children = tree ? ue::array_objects(tree, "AllWidgets", 128)
                                           : std::optional<std::vector<Addr>>{};
                const auto button_class = ue::FindClass("Button");
                std::vector<Addr> buttons;
                if (children && button_class) {
                    for (const auto child : *children)
                        if (ue::is_instance(child, button_class)) buttons.push_back(child);
                }
                if (buttons.size() == 1) button = buttons.front();
            }
            if (button) w.coin_flip_ready = widget_input_ready(button, w.coin_flip_widget);
        }
    }

    Json modal;
    const auto widgets = scan_widgets(w, modal, false, refresh_modals);
    auto menu_locked = w.menu_root ? get(w.menu_root, "IsMenuInputLocked", true) : Json{};
    if (!menu_locked.boolean()) {
        const auto mcls = ue::FindClass("BCS_MenuRootWidget");
        for (const auto candidate : {w.choice_widget, w.hand_widget}) {
            if (!candidate || !ue::is_instance(candidate, mcls)) continue;
            const auto v = get(candidate, "IsMenuInputLocked", true);
            if (v.boolean()) {
                menu_locked = v;
                if (v.flag()) break;
            }
        }
    }
    // ISSUE-05: keep the real input block separate from the skill-target selection convenience.
    const bool event_scene = prop(w.game, "bIsEventScene").flag();
    const bool ability_blocked = std::find(tags.arr().begin(), tags.arr().end(),
        Json("Bacchus.Ability.InputBlocked")) != tags.arr().end();
    w.explicit_input_blocked = event_scene || ability_blocked;
    auto input_locked = prop(asc, "UserAbilityActivationInhibited");
    if (w.explicit_input_blocked) input_locked = true;

    const auto player_status = link(w.player, "DrinkerStatus");
    const auto bartender_status = link(w.bartender, "DrinkerStatus");
    const auto rule = link(w.game, "MainGameRule");
    const auto trick = link(w.game, "CurrentFamSkill");
    const auto trick_id = prop(trick, "SkillItemID");
    const Json me{{"alcohol", prop(player_status, "AlcoholCurrent")},
                  {"max", prop(player_status, "AlcoholMax")}, {"coins", prop(w.progress, "CurrentCoins")},
                  {"level", prop(w.progress, "CurrentGameLevel")}};
    auto gauge_max = prop(rule, "FamRuleGaugeMax");
    if (!gauge_max.integer()) gauge_max = get(w.game, "GetFamRuleGaugeMax", true);
    const Json fam{{"alcohol", prop(bartender_status, "AlcoholCurrent")},
                   {"max", prop(bartender_status, "AlcoholMax")}, {"trick", trick_id},
                   {"trick_name", prop(trick, "ItemName")}, {"trick_gauge", prop(w.game, "FamRuleGauge")},
                   {"trick_gauge_max", gauge_max}};
    const auto hand = hand_cards(w, me, trick_id);
    const auto base = prop(w.progress, "BaseHandLimit");
    const auto total = get(w.progress, "GetHandLimit", true);
    const auto overflow = discard_mode.flag() ? get(w.progress, "GetHandOverflowCount", true) : Json{};
    const auto initial = prop(rule, "InitialCurrentSkillItemCount");
    const Json hand_limit{{"base", base}, {"total", total}, {"initial", initial},
                          {"bonus", base.integer() && total.integer() && total.i64() >= base.i64()
                                ? Json(total.i64() - base.i64()) : Json{}}};
    Json discard;
    if (phase == "discard") {
        const auto selected = discard_indices<Json::Array>(w.discard_selection, "SelectedItems", w.hand);
        auto eligible = discard_indices<Json::Array>(w.discard_selection, "AvailableItems", w.hand);
        if (eligible && selected)
            std::erase_if(*eligible, [&](const auto& item) {
                return std::find(selected->begin(), selected->end(), item) != selected->end();
            });
        auto required = get(w.discard_selection, "GetRequiredCount", true);
        if (!required.integer() || required.i64() < 0) required = overflow;
        // ISSUE-06: the native CanConfirm() verdict is kept as its own tri-state fact. A definite
        // false is never overridden by a selected count that happens to match the requirement.
        const auto can_confirm_raw = get(w.discard_selection, "CanConfirm", true);
        if (can_confirm_raw.boolean()) w.discard_can_confirm_raw = can_confirm_raw.flag();
        // ISSUE-06: the confirm path needs the real hand panel and the real confirm/discard button,
        // probed by reflected member name instead of an assumed literal.
        if (!w.hand_widget || widget_is_exiting(w.hand_widget)) {
            w.discard_confirm_ready = false;
        } else if (!panel_input_ready(w.hand_widget)) {
            w.discard_confirm_ready = false;
        } else {
            const auto widget_class = ue::FindClass("Widget");
            Addr button = 0;
            bool button_member = false;
            for (const auto member : {"ConfirmButton", "ConfirmDiscardButton", "NavButtonRight"}) {
                const auto self = ue::object(w.hand_widget);
                if (!self || !ue::FindProperty(self->klass, member)) continue;
                button_member = true;
                const auto candidate = link(w.hand_widget, member);
                if (ue::is_instance(candidate, widget_class)) button = candidate;
                break;
            }
            // Only when the panel declares none of the known member names does its own readiness
            // decide. A declared but missing/non-widget member fails closed.
            if (!button_member) w.discard_confirm_ready = true;
            else if (button) w.discard_confirm_ready = widget_input_ready(button, w.hand_widget);
            else w.discard_confirm_ready = false;
        }
        bool can_confirm = false;
        if (selected.has_value()) {
            if (w.discard_can_confirm_raw.has_value() && !*w.discard_can_confirm_raw) can_confirm = false;
            else if (!w.discard_confirm_ready.has_value() || !*w.discard_confirm_ready) can_confirm = false;
            else if (w.discard_can_confirm_raw.has_value()) can_confirm = *w.discard_can_confirm_raw;
            else can_confirm = required.integer() && required.i64() > 0 &&
                static_cast<int64_t>(selected->size()) == required.i64();
        }
        discard = Json{{"active", true}, {"need", required}, {"required", required},
                       {"selected", selected ? Json(*selected) : Json{}},
                       // ISSUE-06: an unreadable AvailableItems list stays unknown; the candidate
                       // set is never rebuilt from the hand.
                       {"eligible", eligible ? Json(*eligible) : Json{}},
                       {"selection_known", selected.has_value()},
                       {"can_confirm", can_confirm},
                       {"coin_per_card", prop(rule, "HandDiscardCoinPerCard")},
                       {"remaining", required.integer() && selected
                           ? Json(std::max<int64_t>(0, required.i64() - static_cast<int64_t>(selected->size())))
                           : Json{}}};
    }
    Json reroll_count;
    if (phase == "play_board") {
        reroll_count = prop(w.game, "RerollCount");
        if (!reroll_count.integer() && w.ga_play_board) reroll_count = prop(w.ga_play_board, "RerollCount");
    }
    auto change = phase == "play_board"
        ? settings(w, "reroll_board", "GetRerollCost", "CanReroll", reroll_count)
        : Json{{"cost", {}}, {"available", {}}};
    change["free_used"] = phase == "play_board" ? reroll_count : Json{};
    auto free_per_turn = phase == "play_board" ? get(w.game, "GetFreeChangeCountPerTurn", true) : Json{};
    change["free_remaining"] = (free_per_turn.integer() && reroll_count.integer())
        ? Json(std::max<int64_t>(0, free_per_turn.i64() - reroll_count.i64()))
        : free_per_turn;
    const auto trick_change = phase == "suggest_rules"
        ? settings(w, "change_trick", "GetFamRuleChangeCost", "CanChangeFamRule")
        : Json{{"cost", {}}, {"available", {}}};
    Json prompt;
    if (phase == "suggest_rules") {
        const auto suggested = link(w.game, "LastSuggestedFamSkill");
        prompt = Json{{"options", Json::Array{"accept", "change"}}, {"default", {}},
                      {"trick", prop(suggested, "SkillItemID")}, {"trick_name", prop(suggested, "ItemName")}};
    }

    Json focus_glass, allowed, focus_bottle, board_bonus;
    const auto glasses = public_glasses(w, phase, focus_glass, allowed);
    // ISSUE-05: select_glass has two explicit sub-states. TrickCancelSkillItem means the skill is
    // waiting for a target glass; without it this is a normal drink selection.
    if (phase == "select_glass") {
        const auto skill_item = link(w.game, "TrickCancelSkillItem");
        w.select_glass_mode = skill_item ? "skill_target" : "drink";
    }
    if (phase == "select_glass" && w.select_glass_mode == "skill_target") {
        // Skill target mode keeps SelectGlassPlayer active but clears bSelectableByScript, so the
        // flag alone cannot describe the valid targets. Only real, live, non-destroyed cups count;
        // empty placeholder rows and other classes are never offered, and when the actor selection
        // subsystem exposes a candidate list the target must be part of it.
        std::optional<std::vector<Addr>> candidates;
        if (w.actor_selection) {
            for (const auto member : {"SelectableActors", "TargetActors", "Candidates"}) {
                const auto list = ue::array_objects(w.actor_selection, member, 64);
                if (list && !list->empty()) {
                    candidates = *list;
                    break;
                }
            }
        }
        const auto glass_class = ue::FindClass("BCS_Glass");
        Json::Array slots;
        for (size_t slot = 0; slot < w.glasses.size(); ++slot) {
            const auto glass = w.glasses[slot];
            if (!ue::is_instance(glass, glass_class)) continue;
            const auto destroyed = prop(glass, "bIsDestroyed");
            if (!destroyed.boolean() || destroyed.flag()) continue;
            if (candidates && std::find(candidates->begin(), candidates->end(), glass) == candidates->end())
                continue;
            slots.emplace_back(slot);
        }
        allowed = std::move(slots);
        // Only an unlocked, modal-free window with at least one real target may lift the skill GA's
        // UserAbilityActivationInhibited. A real input block is never overridden.
        if (!w.explicit_input_blocked && modal.null() && allowed.array() && !allowed.arr().empty())
            input_locked = false;
    }
    if (phase == "select_glass" && !glasses.arr().empty() && allowed.array() && allowed.arr().empty())
        input_locked = true;
    const auto bottles = phase == "play_board" ? board_menu(w, focus_bottle, board_bonus) : Json{};
    Json menu = in_game ? rt.public_menu : Json{};
    if (phase != "play_board" && menu.array()) {
        auto values = menu.arr();
        std::sort(values.begin(), values.end(), [](const Json& a, const Json& b) { return a.i64() < b.i64(); });
        menu = std::move(values);
    }
    if (phase == "play_board") {
        const auto game = ue::object(w.game);
        const auto fn = game ? ue::FindFunction(game->klass, "CalcDrinkDeckBonus") : 0;
        if (fn) {
            const auto call = ue::InvokeUFunction(w.game, fn, empty_object, rt.pe_index, true);
            const auto& out = call.value.get("out");
            const auto& base = out.get("OutSumAlcohol");
            const auto& special = out.get("OutSpecialDrinkCount");
            const auto& same = out.get("OutSameAlcoholCount");
            const auto& bonus = out.get("OutBonusResult");
            if (!call.error && base.integer() && special.integer() && same.integer() && bonus.integer())
                board_bonus = Json{{"base_points", base}, {"special_count", special},
                                   {"same_type_multiplier", same.i64() >= 2 ? 1.5 : 1.0},
                                   {"coin_bonus", bonus}};
        }
    }
    if (phase == "play_board" && board_bonus.null())
        board_bonus = Json{{"base_points", prop(w.board, "BasePoints")},
                           {"same_type_multiplier", prop(w.board, "SameTypeMultiplier")},
                           {"special_count", prop(w.board, "SpecialDrinkCount")},
                           {"coin_bonus", prop(w.board, "CoinBonus")}};
    Json::Array effects;
    Json camera;
    for (const auto& t : tags.arr()) {
        if (t.str().starts_with("Bacchus.SkillEffect.")) effects.push_back(t);
        if (t.str().starts_with(camera_prefix))
            camera = hook::lower(std::string_view(t.str()).substr(camera_prefix.size()));
    }
    Json selected_card, focus_card;
    if (phase == "select_glass") {
        const auto picked = link(w.game, "TrickCancelSkillItem");
        const auto flags = prop(picked, "bIsFaceDown");
        if (flags.boolean() && !flags.flag()) selected_card = prop(picked, "SkillItemID");
        if (picked && selected_card.null()) selected_card = -1;
        if (w.select_glass_mode == "skill_target") effects.emplace_back("skill_target");
    }
    if (phase == "select_trick" || phase == "discard") focus_card = prop(w.hand_widget, "FocusedCardIndex");
    const Json focus = !modal.null() ? Json{{"group", "modal"}, {"target", modal.get("modal_id")}} :
        phase == "discard" ? Json{{"group", "discard"}, {"target", focus_card}} :
        phase == "play_board" && focus_bottle.i64(-1) >= 0 ? Json{{"group", "bottles"}, {"target", focus_bottle}} :
        phase == "select_glass" ? Json{{"group", "glasses"}, {"target", focus_glass}} :
        phase == "select_trick" ? Json{{"group", "hand"}, {"target", focus_card}} :
        phase == "suggest_rules" ? Json{{"group", "suggest_rules"}, {"target", {}}} :
        Json{{"group", "none"}, {"target", {}}};

    const auto turn = prop(w.game, "CurrentTurn");
    const auto round = prop(w.progress, "CurrentRound");
    const std::string match_id = "m-" + std::to_string(rt.match_seq);
    const std::string deal_id = "d-" + std::to_string(rt.deal_seq);
    auto hud_round = prop(w.game, "RoundIndexInLevel");
    if (!hud_round.integer()) hud_round = get(w.game, "GetCurrentRoundNumber", true);
    Json state{{"phase", phase.empty() ? Json{} : Json(phase)}, {"in_game", in_game},
               {"input_locked", input_locked}, {"menu_locked", menu_locked}, {"me", me}, {"fam", fam},
               {"turn", turn}, {"round", round}, {"hud_counters", {{"level", me.get("level")},
                    {"round", hud_round}, {"turn", turn}}},
               {"menu", menu}, {"board_bottles", bottles}, {"board_bonus", board_bonus},
               {"glasses", glasses}, {"allowed", allowed}, {"hand", hand}, {"hand_limit", hand_limit},
               {"card_selected", selected_card}, {"focus_glass", focus_glass}, {"focus_card", focus_card},
               {"focus", focus}, {"change", change}, {"trick_change", trick_change}, {"prompt", prompt},
               {"modal", modal}, {"discard", discard}, {"effects", effects}};
    // ISSUE-02: the interaction identity participates in the internal decision version only; it
    // is intentionally absent from the public state and meta objects. ISSUE-03 adds the tri-state
    // control readiness here so a button that becomes pressable advances decision_revision.
    const Json interaction{{"choice_owner", handle_token(w.choice_owner)},
                           {"choice_widget", handle_token(w.choice_widget)},
                           {"choice_ambiguous", w.choice_ambiguous},
                           {"choice_exiting", w.choice_exiting},
                           {"choice_left_ready", w.choice_left_ready ? Json(*w.choice_left_ready) : Json{}},
                           {"choice_right_ready", w.choice_right_ready ? Json(*w.choice_right_ready) : Json{}},
                           {"coin_flip_ready", w.coin_flip_ready ? Json(*w.coin_flip_ready) : Json{}},
                           {"hand_widget", handle_token(w.hand_widget)},
                           {"trick_owner", handle_token(w.trick_owner)},
                           {"hand_panel", handle_token(w.hand_panel)},
                           {"hand_panel_ambiguous", w.hand_panel_ambiguous},
                           {"hand_panel_exiting", w.hand_panel_exiting},
                           {"trick_cancel_active", w.trick_cancel_active},
                           {"play_card_ready", w.play_card_ready ? Json(*w.play_card_ready) : Json{}},
                           {"skip_trick_ready", w.skip_trick_ready ? Json(*w.skip_trick_ready) : Json{}},
                           // ISSUE-05: the select_glass sub-state and the real input block belong
                           // to the internal decision version only; the public snapshot still
                           // exposes "skill_target" through effects.
                           {"select_glass_mode", w.select_glass_mode},
                           {"explicit_input_blocked", w.explicit_input_blocked},
                           // ISSUE-06: the discard selection identity and the two readiness facts
                           // belong to the internal decision version only; the public state keeps
                           // just the derived "can_confirm" flag.
                           {"discard_selection", handle_token(w.discard_selection)},
                           {"discard_confirm_ready",
                            w.discard_confirm_ready ? Json(*w.discard_confirm_ready) : Json{}},
                           {"discard_can_confirm_raw",
                            w.discard_can_confirm_raw ? Json(*w.discard_can_confirm_raw) : Json{}},
                           {"coin_flip_widget", handle_token(w.coin_flip_widget)},
                           // ISSUE-07: an unproven modal stack or a partial scan is part of the
                           // internal decision version; the public context only exposes the scan flag.
                           {"modal_ambiguous", w.modal_ambiguous},
                           {"modal_scan_complete", w.modal_scan_complete},
                           // ISSUE-08: the validated dismissal capability belongs to the internal
                           // decision version; the public surface already carries it inside "modal".
                           {"modal_dismissable", w.modal_dismissable},
                           {"modal", handle_token(w.active_modal)}};
    Json decision{{"match", match_id}, {"deal", deal_id}, {"state", state},
                  {"interaction", interaction}, {"last_event_id", rt.event_seq}};
    if (rt.decision != decision) {
        rt.decision = std::move(decision);
        ++rt.revision;
    }
    Json::Array events;
    for (const auto& e : rt.drink_events)
        if (e.get("event_id").i64() > after_event) events.push_back(e);
    const bool gap = after_event >= 0 && !rt.drink_events.empty() &&
                     after_event < rt.drink_events.front().get("event_id").i64() - 1;
    state["drink_events"] = std::move(events);
    result.value = {{"context", {{"bridge_epoch", rt.epoch}, {"match_id", match_id}, {"deal_id", deal_id},
        {"decision_revision", rt.revision}, {"last_event_id", rt.event_seq}, {"event_gap", gap},
        {"modal_scan_complete", w.modal_scan_complete},
        {"capabilities", capabilities}}}, {"state", std::move(state)},
        {"meta", {{"active_tags", tags.array() ? tags : Json(Json::Array{})},
                  {"active_widgets", widgets}, {"camera_mode", camera}}}};
    return result;
}

Json inspect(const Json& params, bool dev) {
    const auto& what = params.get("what").str();
    if (what == "bindings") return Json{{"bindings", rt.bindings.json()}};
    if (!dev && what != "widgets") return error("ERR_FORBIDDEN", "Inspect mode requires dev");
    if (!ue::reflection_ready) return error("ERR_SELFTEST_FAILED", "Reflection checks have not passed");
    if (what == "widgets") {
        World world;
        if (GetTickCount64() >= rt.next_world_scan) refresh_world_instances();
        world.menu_root = select_instance("BCS_MenuRootWidget");
        world.status_check = select_instance("BCS_StatusCheckSubsystem");
        Json modal;
        const auto widgets = scan_widgets(world, modal, true);
        return {{"widgets", widgets}, {"modal", modal}, {"complete", world.modal_scan_complete}};
    }
    const auto& class_filter = params.get("class").string() ? params.get("class") : params.get("name");
    if (hook::forbidden(class_filter.str()) || hook::forbidden(params.get("prop").str()))
        return error("ERR_FORBIDDEN_FIELD", "Requested field or class is restricted");
    if (what == "objects") {
        const auto klass = ue::FindClass(class_filter.str());
        if (!klass) return error("ERR_NOT_FOUND", "Class not found");
        const size_t max = std::clamp<int64_t>(params.get("max").i64(128), 1, 512);
        Json::Array objects;
        for (const auto p : ue::FindLiveObjects(klass, max, !params.get("live_only").boolean() ||
                                               params.get("live_only").flag())) {
            const auto actual_class = ue::class_name(p);
            if (hook::forbidden(actual_class)) continue;
            objects.push_back(Json{{"name", ue::object_name(p)}, {"class", actual_class},
                                   {"handle", ue::handle_json(p)}});
        }
        return {{"objects", std::move(objects)}};
    }
    if (what == "class") {
        const auto klass = ue::FindClass(class_filter.str());
        if (!klass) return error("ERR_NOT_FOUND", "Class not found");
        Json::Array pp, ff;
        auto describe = [](const ue::Property& p) -> Json {
            return {{"name", p.key}, {"type", p.type}, {"offset", p.offset}, {"size", p.size},
                    {"flags", ue::hex(p.flags)}};
        };
        auto current = klass;
        for (int depth = 0; current && depth < 64 && pp.size() + ff.size() < 800;
             ++depth, current = ue::at<Addr>(current + 0x40)) {
            if (const auto properties = ue::properties(current))
                for (const auto& p : *properties)
                    if (!hook::forbidden(p.key)) pp.push_back(describe(p));
            for (const auto fn : ue::functions(current)) {
                const auto name = ue::object_name(fn);
                const auto sig = ue::signature(fn);
                if (hook::forbidden(name) || !sig) continue;
                Json::Array args;
                for (const auto& p : sig->params)
                    if (!hook::forbidden(p.key)) args.push_back(describe(p));
                ff.push_back(Json{{"name", name}, {"flags", sig->flags}, {"size", sig->size},
                                  {"params", std::move(args)}});
            }
            if (current == ue::at<Addr>(current + 0x40)) break;
        }
        return {{"class", class_filter}, {"properties", std::move(pp)}, {"functions", std::move(ff)}};
    }
    if (what == "read") {
        const auto obj = ue::resolve_json(params.get("obj"));
        if (!obj) return error("ERR_STALE_HANDLE", "Object handle is stale");
        if (hook::forbidden(ue::class_name(obj))) return error("ERR_FORBIDDEN_FIELD", "Class is restricted");
        const auto key = params.get("prop").str();
        const auto self = ue::object(obj);
        const auto field = self ? ue::FindProperty(self->klass, key) : std::nullopt;
        if (!field) return error("ERR_NOT_FOUND", "Property not found");
        return {{"property", key}, {"type", field->type}, {"value", ue::read_value(obj, *field, true)}};
    }
    return error("ERR_PROTO", "Invalid inspect selector");
}
} // namespace bridge
