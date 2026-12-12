# -*- coding: utf-8 -*-
"""Static card / Fam-rule names extracted from the game localisation data.

The tables below are generated from the shipped UE assets:

* ``_analysis/DA_LocalizeTextData_Trick.json``   -> ``SYS_00TRK_NN_00``
* ``_analysis/DA_LocalizeTextData_FamRule.json`` -> ``SYS_01RUL_NN_00``

Locale array layout (verified against both files):
``[0]=ja, [1]=en, [2]=zh-CN, [3]=zh-TW`` (the remaining entries are other
languages).  The dictionaries are inlined so runtime code never depends on
the ``_analysis`` directory.

Trick-card ids and Fam-rule ids are *separate* namespaces: ``9`` is the
trick "呕吐之吻" but the Fam rule "脑雾", and the trick namespace ends at 10
while rule 10 does not exist in this build.  Unknown ids and ``None`` return
``None`` instead of guessing.
"""

TRICK_CARDS = {
    1: {
        "ja": "チェック",
        "en": "Check",
        "zh-CN": "查验",
        "zh-TW": "檢查",
    },
    2: {
        "ja": "トゥーハンド",
        "en": "Double-Fist",
        "zh-CN": "双杯双饮",
        "zh-TW": "雙手",
    },
    3: {
        "ja": "クールダウン",
        "en": "Cool Off",
        "zh-CN": "冷静",
        "zh-TW": "醒酒",
    },
    4: {
        "ja": "悪魔の祝福",
        "en": "Demon's Blessing",
        "zh-CN": "恶魔的祝福",
        "zh-TW": "惡魔的祝福",
    },
    5: {
        "ja": "錯乱の鐘",
        "en": "Bell of Confusion",
        "zh-CN": "错乱之钟",
        "zh-TW": "錯亂之鐘",
    },
    6: {
        "ja": "ブレイクスルー",
        "en": "Breakthrough",
        "zh-CN": "碎杯破局",
        "zh-TW": "突破",
    },
    7: {
        "ja": "ドーピング",
        "en": "Doping",
        "zh-CN": "兴奋剂",
        "zh-TW": "禁藥",
    },
    8: {
        "ja": "天国地獄",
        "en": "Heaven or Hell",
        "zh-CN": "天堂地狱",
        "zh-TW": "天堂地獄",
    },
    9: {
        "ja": "ピューキーキス",
        "en": "Pukey Kiss",
        "zh-CN": "呕吐之吻",
        "zh-TW": "嘔吐之吻",
    },
    10: {
        "ja": "リセットショット",
        "en": "Resetting Shot",
        "zh-CN": "重置一饮",
        "zh-TW": "重置槍擊",
    },
}

FAM_RULES = {
    1: {
        "ja": "ダブル",
        "en": "Double",
        "zh-CN": "双倍",
        "zh-TW": "雙倍",
    },
    2: {
        "ja": "トリプル",
        "en": "Triple",
        "zh-CN": "三倍",
        "zh-TW": "三倍",
    },
    3: {
        "ja": "チェイサー",
        "en": "Water Chaser",
        "zh-CN": "酒后水",
        "zh-TW": "醒酒水",
    },
    4: {
        "ja": "ヘルスピリタス",
        "en": "Hellspirytus",
        "zh-CN": "地狱生命之水",
        "zh-TW": "地獄生命之水",
    },
    5: {
        "ja": "インフェルノセブン",
        "en": "Inferno Seven",
        "zh-CN": "炼狱七宗罪",
        "zh-TW": "煉獄七杯",
    },
    6: {
        "ja": "アスタキーラ",
        "en": "Astaquila",
        "zh-CN": "阿斯塔龙舌兰",
        "zh-TW": "亞斯塔祿龍舌蘭",
    },
    7: {
        "ja": "カオストリック",
        "en": "Chaos Trick",
        "zh-CN": "混沌诡计",
        "zh-TW": "混沌把戲",
    },
    8: {
        "ja": "サドンデス",
        "en": "Sudden Death",
        "zh-CN": "殊死一搏",
        "zh-TW": "殊死戰",
    },
    9: {
        "ja": "ブレインフォグ",
        "en": "Brain Fog",
        "zh-CN": "脑雾",
        "zh-TW": "腦霧",
    },
    11: {
        "ja": "ハルマゲドン",
        "en": "Armageddon",
        "zh-CN": "末日决战",
        "zh-TW": "哈米吉多頓",
    },
    12: {
        "ja": "制限",
        "en": "Limit",
        "zh-CN": "限制",
        "zh-TW": "限制",
    },
    13: {
        "ja": "悪魔のお触れ",
        "en": "Demon's Decree",
        "zh-CN": "恶魔谕令",
        "zh-TW": "惡魔諭令",
    },
    14: {
        "ja": "終杯宣告",
        "en": "Last Call",
        "zh-CN": "终杯宣告",
        "zh-TW": "終杯宣告",
    },
    15: {
        "ja": "ハングオーバー",
        "en": "Hangover",
        "zh-CN": "宿醉",
        "zh-TW": "宿醉",
    },
    16: {
        "ja": "ブラインドシャッフル",
        "en": "Blind Shuffle",
        "zh-CN": "障眼洗牌",
        "zh-TW": "盲洗牌",
    },
    17: {
        "ja": "ファムの祝福",
        "en": "Femme's Blessing",
        "zh-CN": "梵的祝福",
        "zh-TW": "法姆的祝福",
    },
    18: {
        "ja": "禁止",
        "en": "Prohibition",
        "zh-CN": "禁止",
        "zh-TW": "禁止",
    },
    19: {
        "ja": "トリック税",
        "en": "Trick Tax",
        "zh-CN": "诡计税",
        "zh-TW": "把戲稅",
    },
}

TRICK_CARD_IDS = tuple(sorted(TRICK_CARDS))
FAM_RULE_IDS = tuple(sorted(FAM_RULES))

_LOCALE_ALIASES = {
    "ja": "ja",
    "jp": "ja",
    "ja-jp": "ja",
    "en": "en",
    "en-us": "en",
    "en-gb": "en",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "cn": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "tw": "zh-TW",
}


def _normalize_id(value):
    """Accept int-ish ids only; bools and junk become ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _normalize_locale(locale):
    if locale is None:
        return "zh-CN"
    if not isinstance(locale, str):
        return None
    return _LOCALE_ALIASES.get(locale.strip().lower())


def _name(table, item_id, locale):
    key = _normalize_id(item_id)
    if key is None:
        return None
    names = table.get(key)
    if not names:
        return None
    code = _normalize_locale(locale)
    if code is None:
        return None
    return names.get(code)


def _info(table, item_id, kind):
    key = _normalize_id(item_id)
    if key is None:
        return None
    names = table.get(key)
    if not names:
        return None
    return {
        "id": key,
        "kind": kind,
        "name": names.get("zh-CN"),
        "name_en": names.get("en"),
        "names": dict(names),
    }


def card_name(card_id, locale="zh-CN"):
    """Simplified Chinese (or requested locale) name of a trick card."""
    return _name(TRICK_CARDS, card_id, locale)


def fam_rule_name(rule_id, locale="zh-CN"):
    """Simplified Chinese (or requested locale) name of a Fam rule."""
    return _name(FAM_RULES, rule_id, locale)


def card_info(card_id):
    """Static metadata for a trick card, or ``None`` when unknown."""
    return _info(TRICK_CARDS, card_id, "trick")


def fam_rule_info(rule_id):
    """Static metadata for a Fam rule, or ``None`` when unknown."""
    return _info(FAM_RULES, rule_id, "fam_rule")