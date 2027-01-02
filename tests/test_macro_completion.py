# -*- coding: utf-8 -*-
"""Regression coverage for container aliases introduced by object-like macros."""

import os
import sys
import types
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.dirname(os.path.abspath(__file__))
for path in (ROOT, TESTS):
    if path not in sys.path:
        sys.path.insert(0, path)

from cppassistant_core import ca_engine, ca_fast, ca_types
from test_plugin_smoke import _build_sublime_stub


def _marked(marked):
    text = marked.replace("|", "")
    return text, marked.index("|")


def _triggers(items):
    return [item["trigger"] for item in items]


class MacroContainerEngineTests(unittest.TestCase):
    def _fast(self, marked, prefix="", style=True):
        text, offset = _marked(marked)
        return ca_fast.complete(text, offset, prefix=prefix,
                                cache_key=id(text), version=1,
                                clangd_style=style)

    def _legacy(self, marked, prefix="", style=True):
        text, offset = _marked(marked)
        return ca_engine.analyze(text, offset, cache_key=id(text),
                                 cache_version=1, clangd_style=style)

    def test_direct_vector_baseline(self):
        empty = self._fast("void f(){ std::vector<int> v; v.|}")
        typed = self._fast("void f(){ vector<int> v; v.pu|}")
        self.assertIn("push_back", _triggers(empty))
        self.assertIn("size", _triggers(empty))
        self.assertIn("begin", _triggers(empty))
        self.assertIn("push_back", _triggers(typed))
        self.assertIn("push_back", _triggers(
            self._legacy("void f(){ vector<int> v; v.pu|}")))

    def test_object_macro_names_are_type_aliases(self):
        cases = (
            "#define V std::vector<int>\nvoid f(){ V v; v.|}",
            "#define vtype std::vector<int>\nvoid f(){ vtype v; v.pu|}",
        )
        for marked in cases:
            with self.subTest(marked=marked):
                self.assertIn("push_back", _triggers(self._fast(marked)))
                self.assertIn("push_back", _triggers(self._legacy(marked)))

    def test_function_macro_instantiation_and_nested_templates(self):
        cases = (
            ("#define Vec(T) std::vector<T>\nvoid f(){ Vec<int> v; v.|}",
             "push_back"),
            ("#define Vec(T) std::vector<T>\n"
             "void f(){ Vec<std::vector<int>> v; v.|}", "push_back"),
            ("#define Map(K,V) std::map<K,V>\n"
             "void f(){ Map<string, vector<int>> m; m.|}", "at"),
        )
        for marked, trigger in cases:
            with self.subTest(marked=marked):
                fast = self._fast(marked)
                legacy = self._legacy(marked)
                self.assertIn(trigger, _triggers(fast))
                self.assertIn(trigger, _triggers(legacy))

    def test_macro_aliases_cover_other_standard_containers(self):
        cases = (
            ("#define S std::string\nvoid f(){ S s; s.|}", "append"),
            ("#define M std::map<int,int>\nvoid f(){ M m; m.|}", "at"),
            ("#define U std::unordered_map<int,int>\n"
             "void f(){ U m; m.|}", "find"),
            ("#define D std::deque<int>\nvoid f(){ D d; d.|}", "push_back"),
        )
        for marked, trigger in cases:
            with self.subTest(marked=marked):
                self.assertIn(trigger, _triggers(self._fast(marked)))
                self.assertIn(trigger, _triggers(self._legacy(marked)))

    def test_unqualified_macro_body_works_with_using_namespace_std(self):
        marked = ("using namespace std;\n#define V vector<int>\n"
                  "void f(){ V v; v.|}")
        self.assertIn("push_back", _triggers(self._fast(marked)))
        self.assertIn("push_back", _triggers(self._legacy(marked)))

    def test_alias_macro_chains_and_cycles_terminate(self):
        marked = ("using V = std::vector<int>;\n#define A V\n#define B A\n"
                  "void f(){ B v; v.|}")
        self.assertIn("push_back", _triggers(self._fast(marked)))
        self.assertIn("push_back", _triggers(self._legacy(marked)))
        cyclic = ("#define A B\n#define B A\n"
                  "void f(){ A v; v.|}")
        self.assertEqual(self._fast(cyclic), [])
        self.assertEqual(self._legacy(cyclic), [])

    def test_whitespace_and_nested_template_arguments(self):
        marked = ("#define V std :: vector < std :: vector < int > >\n"
                  "void f(){ V v; v.|}")
        self.assertIn("push_back", _triggers(self._fast(marked)))
        self.assertIn("push_back", _triggers(self._legacy(marked)))

    def test_member_access_shapes(self):
        cases = (
            "#define V std::vector<int>\nvoid f(){ V v; v.|}",
            "#define V std::vector<int>\nvoid f(V v){ v.|}",
            "#define V std::vector<int>\nstruct S { V v; };\n"
            "void f(S s){ s.v.|}",
            "#define V std::vector<int>\nstruct S { V v; };\n"
            "void f(S* s){ s->v.|}",
            "#define V std::vector<int>\nvoid f(){ V* p; p->|}",
            "#define VV std::vector<std::vector<int>>\n"
            "void f(){ VV v; v[0].|}",
        )
        for marked in cases:
            with self.subTest(marked=marked):
                self.assertIn("push_back", _triggers(self._fast(marked)))

    def test_non_type_macros_do_not_create_container_members(self):
        for marked in ("#define MAXN 100\nvoid f(){ MAXN v; v.|}",
                       "#define rep(i,a,b) for(int i=a;i<b;i++)\n"
                       "void f(){ rep v; v.|}"):
            with self.subTest(marked=marked):
                self.assertEqual(self._fast(marked), [])
                self.assertEqual(self._legacy(marked), [])

    def test_object_macro_parenthesized_body_is_not_function_like(self):
        text = "#define F (x)\n"
        analysis = ca_fast.analyze(text, cache_key=id(text), version=1)
        macro = analysis.macros["F"]
        self.assertFalse(macro.is_function)
        self.assertEqual(macro.params, [])
        self.assertEqual(macro.body, "(x)")

    def test_macro_names_remain_completion_candidates(self):
        marked = "#define V std::vector<int>\nV|"
        items = self._fast(marked, prefix="V")
        hits = [item for item in items if item["trigger"] == "V"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["kind"], "d")

    def test_incremental_macro_metadata_matches_fresh_engine(self):
        engine = ca_fast.FastEngine()
        texts = (
            "#define V std::vector<int>\nvoid f(){ V v; v.pu }",
            "#define V std::vector<int>\nvoid f(){ V v; v.push }",
            "#define V std::vector<int>\nvoid f(){ V v; v.push_back }",
        )
        for version, text in enumerate(texts, 1):
            with self.subTest(version=version):
                offset = text.rfind("}") - 1
                prefix = text[text.rfind("v.") + 2:offset]
                got = engine.complete(text, offset, prefix=prefix,
                                      cache_key="incremental", version=version)
                fresh = ca_fast.FastEngine().complete(
                    text, offset, prefix=prefix, cache_key="fresh", version=1)
                self.assertEqual(got, fresh)
                analysis = engine.analyze(text, cache_key="incremental",
                                          version=version)
                self.assertIn("V", analysis.macros)

    def test_macro_edit_and_delete_invalidate_cached_analysis(self):
        engine = ca_fast.FastEngine()
        marked = "#define V std::vector<int>\nvoid f(){ V v; v.|}"
        text, offset = _marked(marked)
        self.assertIn("push_back", _triggers(engine.complete(
            text, offset, prefix="", cache_key="edit", version=1)))
        changed_marked = marked.replace("std::vector<int>", "std::string")
        changed, offset = _marked(changed_marked)
        self.assertIn("append", _triggers(engine.complete(
            changed, offset, prefix="", cache_key="edit", version=2)))
        deleted_marked = changed_marked.replace("#define V std::string\n", "")
        deleted, offset = _marked(deleted_marked)
        self.assertEqual(engine.complete(
            deleted, offset, prefix="", cache_key="edit", version=3), [])

    def test_completion_style_and_prefix_filtering(self):
        marked = "#define V std::vector<int>\nvoid f(){ V v; v.pu|}"
        self.assertEqual(_triggers(self._fast(marked, prefix="pu", style=True)),
                         ["push_back"])
        self.assertEqual(_triggers(self._fast(marked, prefix="pu", style=False)),
                         ["push_back"])


class _View(object):
    def __init__(self, text, vid=1):
        self.text = text
        self.vid = vid

    def id(self):
        return self.vid

    def buffer_id(self):
        return self.vid + 1000

    def change_count(self):
        return 1

    def size(self):
        return len(self.text)

    def score_selector(self, point, selector):
        return 1

    def file_name(self):
        return ""

    def substr(self, region):
        if isinstance(region, tuple) and len(region) == 2 and \
                isinstance(region[0], tuple):
            region = region[0]
        return self.text[region[0]:region[1]]


class MacroCompletionEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {}
        for name in ("sublime", "sublime_plugin", "ca_macro_test_plugin"):
            cls._saved[name] = sys.modules.get(name)
        sublime, plugin = _build_sublime_stub()
        sublime.COMPLETION_FORMAT_SNIPPET = 7
        sublime.COMPLETION_FORMAT_TEXT = 3
        sys.modules["sublime"] = sublime
        sys.modules["sublime_plugin"] = plugin
        pkg = types.ModuleType("ca_macro_test_plugin")
        pkg.__path__ = [ROOT]
        sys.modules["ca_macro_test_plugin"] = pkg
        import importlib.util
        path = os.path.join(ROOT, "CppAssistant.py")
        spec = importlib.util.spec_from_file_location(
            "ca_macro_test_plugin.CppAssistant", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["ca_macro_test_plugin.CppAssistant"] = module
        spec.loader.exec_module(module)
        cls.module = module

    @classmethod
    def tearDownClass(cls):
        for name, value in cls._saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def setUp(self):
        self.settings = sys.modules["sublime"].load_settings(None)
        self._saved_settings = self.settings.to_dict()
        self.settings.set("enable_clangd_engine", False)
        self.settings.set("enable_fast_engine", True)
        self.settings.set("enable_clangd_style_completion", True)

    def tearDown(self):
        self.settings._data = self._saved_settings

    def _query(self, marked, fast=True, vid=1):
        text, offset = _marked(marked)
        self.settings.set("enable_fast_engine", fast)
        result = self.module.CaEventListener().on_query_completions(
            _View(text, vid), "", [offset])
        self.assertIsNotNone(result)
        items, flags = result
        return items, flags

    def test_full_entry_returns_unique_snippet_for_macro_container(self):
        marked = "#define V std::vector<int>\nvoid f(){ V v; v.pu|}"
        items, flags = self._query(marked)
        hits = [item for item in items if item["trigger"] == "push_back"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["completion"], "push_back(${1:x})")
        self.assertEqual(hits[0]["completion_format"], 7)
        self.assertTrue(flags & self.module._INHIBIT_WORD)

    def test_full_entry_legacy_and_exception_fallback(self):
        marked = "#define V std::vector<int>\nvoid f(){ V v; v.pu|}"
        items, _ = self._query(marked, fast=False, vid=2)
        self.assertTrue(any(item["trigger"] == "push_back" for item in items))
        with mock.patch.object(self.module.ca_fast, "complete",
                               side_effect=RuntimeError("boom")):
            items, _ = self._query(marked, fast=True, vid=3)
        self.assertTrue(any(item["trigger"] == "push_back" for item in items))


class UndefMacroTests(unittest.TestCase):
    """#undef must remove macros from completion, typing and member lookup.

    Regression for the 2026-11-28 no-engine audit: #undef was silently
    ignored in ca_types.parse_macros, ca_fast._parse_pp and ca_engine.
    """

    def _fast(self, marked, prefix="", style=True):
        text, offset = _marked(marked)
        return ca_fast.complete(text, offset, prefix=prefix,
                                cache_key=id(text), version=1,
                                clangd_style=style)

    def _legacy(self, marked, prefix="", style=True):
        text, offset = _marked(marked)
        return ca_engine.analyze(text, offset, cache_key=id(text),
                                 cache_version=1, clangd_style=style)

    def test_parse_macros_undef_and_redefine_order(self):
        macros = ca_types.parse_macros(
            "#define ll 1\n#undef ll\n#define ll 2\n")
        self.assertEqual(macros["ll"].body, "2")
        self.assertEqual(ca_types.parse_macros(
            "#define ll long long\n#undef ll\n"), {})

    def test_parse_macros_limit_yields_state_at_offset(self):
        text = "#define W A\nW early;\n#undef W\nW late;\n"
        before = ca_types.parse_macros(text, limit=text.index("#undef"))
        self.assertIn("W", before)
        after = ca_types.parse_macros(text, limit=text.index("W late"))
        self.assertNotIn("W", after)

    def test_undef_stops_macro_completion_both_engines(self):
        marked = "#define ll long long\n#undef ll\nll y = 2;|"
        self.assertNotIn("ll", _triggers(self._fast(marked)))
        self.assertNotIn("ll", _triggers(self._legacy(marked)))

    def test_undef_keeps_earlier_typed_declarations(self):
        # Lowercase macro name: an undefined capitalized identifier would
        # still type via the capitalized-class heuristic, which is a
        # pre-existing (tolerant) parser behaviour unrelated to #undef.
        text = ("#define vtype vector<int>\n"
                "vtype good = 1;\n"
                "#undef vtype\n"
                "vtype bad = 2;\n")
        a = ca_fast.FastEngine().analyze(text, cache_key=1, version=1)
        names = set(sym.name for sym in a.symbols)
        self.assertIn("good", names)
        self.assertNotIn("bad", names)

    def test_fundamental_type_macro_registers_before_undef_only(self):
        text = ("#define ll long long\n"
                "ll count = 1;\n"
                "#undef ll\n"
                "ll gone = 2;\n")
        a = ca_fast.FastEngine().analyze(text, cache_key=1, version=1)
        names = set(sym.name for sym in a.symbols)
        self.assertIn("count", names)
        self.assertNotIn("gone", names)

    def test_undef_stops_member_resolution_both_engines(self):
        marked = "#define Vec vector<int>\n#undef Vec\nvoid f(){ Vec v; v.|}"
        self.assertNotIn("push_back", _triggers(self._fast(marked)))
        self.assertNotIn("push_back", _triggers(self._legacy(marked)))

    def test_undef_then_redefine_still_resolves_members(self):
        marked = ("#define Vec vector<int>\n#undef Vec\n"
                  "#define Vec std::vector<int>\nvoid f(){ Vec v; v.|}")
        self.assertIn("push_back", _triggers(self._fast(marked)))

    def test_macro_defined_after_cursor_not_offered_both_engines(self):
        marked = "void f(){ q(); |}\n#define later_macro 42\nint z = 1;\n"
        self.assertNotIn("later_macro", _triggers(self._fast(marked)))
        self.assertNotIn("later_macro", _triggers(self._legacy(marked)))
        # Positive control: a macro defined before the cursor stays offered.
        early = "int main(){ }\n#define early_m 1\n|"
        self.assertIn("early_m", _triggers(self._legacy(early)))
        self.assertIn("early_m", _triggers(self._fast(early)))

    def test_legacy_alias_decl_before_definition_not_registered(self):
        text = ("void g(){ W v; }\n"
                "#define W A\n"
                "using A = std::vector<int>;\n"
                "void h(){ W u; }\n")
        env = ca_engine.build_env(text)
        self.assertNotIn("v", env["var_types"])
        self.assertIn("u", env["var_types"])


class FunctionMacroCallFormTests(unittest.TestCase):
    """True call form ``VEC(int) v;`` must instantiate like ``Vec<int>``."""

    def _fast(self, marked):
        text, offset = _marked(marked)
        return ca_fast.complete(text, offset, cache_key=id(text), version=1)

    def test_call_form_instantiation(self):
        marked = "#define VEC(T) std::vector<T>\nvoid f(){ VEC(int) v; v.|}"
        self.assertIn("push_back", _triggers(self._fast(marked)))

    def test_call_form_nested_template_argument(self):
        marked = ("#define VEC(T) std::vector<T>\n"
                  "void f(){ VEC(std::map<int, int>) v; v.|}")
        self.assertIn("at", _triggers(self._fast(marked)))

    def test_call_form_arity_mismatch_creates_no_variable(self):
        marked = ("#define VEC(T) std::vector<T>\n"
                  "void f(){ VEC(int, int) v; v.|}")
        self.assertNotIn("push_back", _triggers(self._fast(marked)))

    def test_resolve_type_call_form(self):
        macros = ca_types.parse_macros("#define VEC(T) std::vector<T>\n")
        self.assertEqual(
            ca_types.resolve_type("VEC(int)", {}, macros, False),
            "std::vector<int>")
        # Non-macro parenthesised spellings stay untouched.
        self.assertEqual(
            ca_types.resolve_type("int (*)(int)", {}, macros, False),
            "int ()(int)")

    def test_param_name_spelled_by_other_argument_survives(self):
        # ``K``'s argument text is ``V``: single-pass substitution must keep
        # it verbatim instead of letting ``V``'s pass rewrite it.
        macros = ca_types.parse_macros("#define Map(K,V) std::map<K,V>\n")
        self.assertEqual(
            ca_types.resolve_type("Map<V, int>", {}, macros, False),
            "std::map<V, int>")

    def test_argument_with_parens_and_commas(self):
        macros = ca_types.parse_macros("#define Pair(A,B) std::pair<A, B>\n")
        self.assertEqual(
            ca_types.resolve_type(
                "Pair(std::function<void(int, int)>, char)", {}, macros,
                False),
            "std::pair<std::function<void(int, int)>, char>")

    def test_parameter_used_multiple_times_in_body(self):
        macros = ca_types.parse_macros(
            "#define Dup(X) std::pair<X, std::allocator<X> >\n")
        self.assertEqual(
            ca_types.resolve_type("Dup(long long)", {}, macros, False),
            "std::pair<long long, std::allocator<long long>>")

    def test_argument_naming_another_param_not_rewritten(self):
        macros = ca_types.parse_macros("#define Wrap(A,B) std::pair<A, B>\n")
        self.assertEqual(
            ca_types.resolve_type("Wrap(B, int)", {}, macros, False),
            "std::pair<B, int>")


if __name__ == "__main__":
    unittest.main()
