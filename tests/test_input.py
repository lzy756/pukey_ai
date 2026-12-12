# -*- coding: utf-8 -*-
import unittest

from pukey_ai import input as input_mod
from pukey_ai.input import FakeBackend


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        self.b = FakeBackend()
        self._old = input_mod.backend
        input_mod.backend = self.b

    def tearDown(self):
        input_mod.backend = self._old

    def test_tap_press_release_by_name_and_vk(self):
        input_mod.Keyboard.tap("left")
        input_mod.Keyboard.tap(0x0D, ms=0)
        self.assertEqual(self.b.events, [("key_down", 0x25), ("key_up", 0x25),
                                        ("key_down", 0x0D), ("key_up", 0x0D)])
        input_mod.Keyboard.press("a")
        input_mod.Keyboard.release("a")
        self.assertEqual(self.b.events[-2:], [("key_down", 0x41), ("key_up", 0x41)])
        self.assertEqual(self.b.keys_down, set())

    def test_foreground(self):
        old_pid = input_mod.GAME_PID
        try:
            input_mod.GAME_PID = 4242
            self.b.fg_pid = 4242
            self.assertTrue(input_mod.foreground_is_game())
            self.b.fg_pid = 7
            self.assertFalse(input_mod.foreground_is_game())
            self.b.fg_pid = None
            self.assertFalse(input_mod.foreground_is_game())
        finally:
            input_mod.GAME_PID = old_pid


if __name__ == "__main__":
    unittest.main()
