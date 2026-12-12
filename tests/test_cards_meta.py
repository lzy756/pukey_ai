# -*- coding: utf-8 -*-
"""Static card / Fam-rule name table tests."""

import unittest

from pukey_ai import cards_meta
from pukey_ai.cards_meta import (
    FAM_RULES,
    TRICK_CARDS,
    card_info,
    card_name,
    fam_rule_info,
    fam_rule_name,
)


class TrickCardNameTests(unittest.TestCase):
    def test_known_simplified_chinese_names(self):
        expected = {
            1: "查验",
            2: "双杯双饮",
            3: "冷静",
            6: "碎杯破局",
            8: "天堂地狱",
        }
        for card_id, name in expected.items():
            self.assertEqual(card_name(card_id), name)
            self.assertEqual(card_name(str(card_id)), name)

    def test_remaining_card_names(self):
        self.assertEqual(card_name(4), "恶魔的祝福")
        self.assertEqual(card_name(5), "错乱之钟")
        self.assertEqual(card_name(7), "兴奋剂")
        self.assertEqual(card_name(9), "呕吐之吻")
        self.assertEqual(card_name(10), "重置一饮")

    def test_english_and_japanese_names(self):
        self.assertEqual(card_name(1, "en"), "Check")
        self.assertEqual(card_name(2, "en"), "Double-Fist")
        self.assertEqual(card_name(1, "ja"), "チェック")
        self.assertEqual(card_name(8, "ja"), "天国地獄")

    def test_traditional_chinese_names(self):
        self.assertEqual(card_name(3, "zh-TW"), "醒酒")
        self.assertEqual(card_name(8, "zh-TW"), "天堂地獄")

    def test_alias_locales(self):
        self.assertEqual(card_name(1, "zh-cn"), "查验")
        self.assertEqual(card_name(1, "CN"), "查验")
        self.assertEqual(card_name(1, "en-US"), "Check")

    def test_unknown_ids_and_none_return_none(self):
        for value in (0, 11, 99, 101,  201, None, "", "abc", True, 1.5, object()):
            self.assertIsNone(card_name(value), repr(value))

    def test_unknown_locale_returns_none(self):
        self.assertIsNone(card_name(1, "fr"))
        # ``None`` means "default locale" rather than unknown.
        self.assertEqual(card_name(1, None), "查验")

    def test_card_info_shape_and_copy(self):
        info = card_info(1)
        self.assertEqual(
            info,
            {
                "id": 1,
                "kind": "trick",
                "name": "查验",
                "name_en": "Check",
                "names": {
                    "ja": "チェック",
                    "en": "Check",
                    "zh-CN": "查验",
                    "zh-TW": "檢查",
                },
            },
        )
        info["names"]["zh-CN"] = "changed"
        self.assertEqual(card_name(1), "查验")
        self.assertIsNone(card_info(999))

    def test_all_cards_have_all_four_locales(self):
        self.assertEqual(tuple(sorted(TRICK_CARDS)), tuple(range(1, 11)))
        for card_id, names in TRICK_CARDS.items():
            for locale in ("ja", "en", "zh-CN", "zh-TW"):
                self.assertTrue(names[locale], (card_id, locale))


class FamRuleNameTests(unittest.TestCase):
    def test_known_fam_rule_names(self):
        expected = {
            1: "双倍",
            2: "三倍",
            3: "酒后水",
            4: "地狱生命之水",
            5: "炼狱七宗罪",
            6: "阿斯塔龙舌兰",
            7: "混沌诡计",
            8: "殊死一搏",
            9: "脑雾",
            11: "末日决战",
            12: "限制",
            13: "恶魔谕令",
            14: "终杯宣告",
            15: "宿醉",
            16: "障眼洗牌",
            17: "梵的祝福",
            18: "禁止",
            19: "诡计税",
        }
        for rule_id, name in expected.items():
            self.assertEqual(fam_rule_name(rule_id), name)

    def test_english_names(self):
        self.assertEqual(fam_rule_name(9, "en"), "Brain Fog")
        self.assertEqual(fam_rule_name(11, "en"), "Armageddon")
        self.assertEqual(fam_rule_name(17, "en"), "Femme's Blessing")

    def test_rule_ten_is_absent(self):
        self.assertIsNone(fam_rule_name(10))
        self.assertIsNone(fam_rule_info(10))
        self.assertNotIn(10, FAM_RULES)

    def test_unknown_rule_ids(self):
        for value in (0, -1, 20, 99, None, "abc", False):
            self.assertIsNone(fam_rule_name(value))
            self.assertIsNone(fam_rule_info(value))

    def test_fam_rule_info(self):
        info = fam_rule_info(11)
        self.assertEqual(info["id"], 11)
        self.assertEqual(info["kind"], "fam_rule")
        self.assertEqual(info["name"], "末日决战")
        self.assertEqual(info["name_en"], "Armageddon")
        self.assertEqual(info["names"]["zh-TW"], "哈米吉多頓")

    def test_all_rules_have_all_four_locales(self):
        self.assertEqual(
            tuple(sorted(FAM_RULES)), (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 17, 18, 19)
        )
        for rule_id, names in FAM_RULES.items():
            for locale in ("ja", "en", "zh-CN", "zh-TW"):
                self.assertTrue(names[locale], (rule_id, locale))


class NamespaceTests(unittest.TestCase):
    def test_trick_and_fam_namespaces_are_independent(self):
        self.assertEqual(card_name(9), "呕吐之吻")
        self.assertEqual(fam_rule_name(9), "脑雾")
        self.assertEqual(card_name(11), None)
        self.assertEqual(fam_rule_name(11), "末日决战")
        self.assertEqual(card_name(1), "查验")
        self.assertEqual(fam_rule_name(1), "双倍")

    def test_tables_are_plain_dicts_without_analysis_dependency(self):
        self.assertIsInstance(cards_meta.TRICK_CARDS, dict)
        self.assertIsInstance(cards_meta.FAM_RULES, dict)
        self.assertEqual(len(cards_meta.TRICK_CARDS), 10)
        self.assertEqual(len(cards_meta.FAM_RULES), 18)


if __name__ == "__main__":
    unittest.main()