# -*- coding: utf-8 -*-
"""State.clear() 回归测试（WP5）。

防止 State.clear() 把固定键结构的状态字典清成空 {}，导致 plugin_unloaded
后再 plugin_loaded 时访问 _clangd_state["client"] 抛 KeyError。
"""

import unittest

from cppassistant_core import ca_state


class StateClearTests(unittest.TestCase):

    def test_clear_restores_structured_dict_keys(self):
        st = ca_state.State()
        st.clangd_state["client"] = object()
        st.clangd_state["extra_runtime_key"] = 1
        st.semantic_state["ready"] = True
        st.lint_state[123] = {"compiler": []}
        st.PCH_READY.add("x")
        st.clear()
        self.assertIsNone(st.clangd_state["client"])
        self.assertNotIn("extra_runtime_key", st.clangd_state)
        self.assertEqual(st.clangd_state["stats"],
                         {"clangd": 0, "builtin": 0, "libclang": 0})
        self.assertIn("async_cache", st.clangd_state)
        self.assertFalse(st.semantic_state["ready"])
        self.assertIn("engine", st.semantic_state)
        self.assertEqual(st.lint_state, {})
        self.assertEqual(st.PCH_READY, set())

    def test_clear_preserves_object_identity_for_aliases(self):
        st = ca_state.State()
        alias = st.clangd_state
        before_id = id(st.clangd_state)
        st.clear()
        self.assertIs(st.clangd_state, alias)
        self.assertEqual(id(st.clangd_state), before_id)

    def test_clear_does_not_mutate_templates(self):
        st = ca_state.State()
        st.clangd_state["client"] = "x"
        st.clear()
        st.clangd_state["stats"]["clangd"] = 99
        st.clear()
        self.assertEqual(st.clangd_state["stats"]["clangd"], 0)
        self.assertIsNone(ca_state.STATE.clangd_state.get("client"))


if __name__ == "__main__":
    unittest.main()
