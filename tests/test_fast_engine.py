# -*- coding: utf-8 -*-
"""Unit tests for the zero-dependency FastEngine (cppassistant_core/ca_fast.py).

Run from the repository root:

    python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cppassistant_core import ca_fast


SAMPLE = u"""\
#include <bits/stdc++.h>
using namespace std;

#define rep(i,a,b) for (int i=(a);i<=(b);++i)
using ll = long long;
typedef pair<int, int> pii;

namespace ns {
int K = 7;

struct Base {
    int b;
};

class Box : public Base {
public:
    T value;
    Box(T v) : value(v) {}
    T get() { return value; }
    int count;
};

template <typename T>
T twice(T x) { return x * 2; }
}

enum class Color { Red, Green, Blue };

int main() {
    ns::Box<int> box;
    ll x = 1;
    Color c = Color::Red;
    for (int i = 0; i < 10; ++i) {
        x += i;
    }
    return 0;
}
"""


class LexerTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def test_token_kinds_and_positions(self):
        a = self.engine.analyze(u"int main() {\n    return 0;\n}\n")
        kinds = [t.kind for t in a.tokens]
        self.assertEqual(kinds[0], "kw")
        self.assertEqual(a.tokens[0].line, 1)
        self.assertEqual(a.tokens[0].col, 0)
        ret = [t for t in a.tokens if t.kind == "kw"
               and a.text[t.start:t.end] == "return"][0]
        self.assertEqual(ret.line, 2)
        self.assertEqual(ret.col, 4)
        num = [t for t in a.tokens if t.kind == "num"][0]
        self.assertEqual(a.text[num.start:num.end], "0")

    def test_comments_and_literals_are_skipped(self):
        src = u'// int hidden;\nchar *s = "int not_a_token";\n/* int x; */\n'
        a = self.engine.analyze(src)
        words = [a.text[t.start:t.end] for t in a.tokens]
        self.assertNotIn("hidden", words)
        self.assertNotIn("not_a_token", words)
        self.assertEqual(len(a.comment_ranges), 2)
        self.assertTrue(a.in_comment(src.index("hidden")))
        self.assertFalse(a.in_comment(src.index("char")))

    def test_raw_string_spans_lines(self):
        src = u'auto s = R"tag(line1\nline2)tag";\nint x;\n'
        a = self.engine.analyze(src)
        x = [t for t in a.tokens if a.text[t.start:t.end] == "x"][0]
        self.assertEqual(x.line, 3)
        self.assertFalse([d for d in a.diags if d.code == "unterminated-raw"])

    def test_crlf_line_numbers(self):
        src = u"int a;\r\nint b;\r\nint c;\r\n"
        a = self.engine.analyze(src)
        c = [t for t in a.tokens if a.text[t.start:t.end] == "c"][0]
        self.assertEqual(c.line, 3)

    def test_preprocessor_is_one_token(self):
        src = u"#define F(x) \\\n  ((x) + 1)\nint y;\n"
        a = self.engine.analyze(src)
        pp = [t for t in a.tokens if t.kind == "pp"]
        self.assertEqual(len(pp), 1)
        self.assertIn("F(x)", a.text[pp[0].start:pp[0].end])
        y = [t for t in a.tokens if a.text[t.start:t.end] == "y"][0]
        self.assertEqual(y.line, 3)

    def test_numbers_include_suffixes_and_exponents(self):
        src = u"auto a = 1e-9; auto b = 0xFFu; auto c = 1'000;"
        a = self.engine.analyze(src)
        nums = [a.text[t.start:t.end] for t in a.tokens if t.kind == "num"]
        self.assertEqual(nums, [u"1e-9", u"0xFFu", u"1'000"])


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()
        self.a = self.engine.analyze(SAMPLE)

    def _kind(self, name):
        return [s.kind for s in self.a.by_name.get(name, [])]

    def test_namespace_and_includes(self):
        self.assertEqual(self._kind("ns"), ["namespace"])
        self.assertIn("bits/stdc++.h", self.a.includes)
        self.assertTrue(self.a.using_std)

    def test_types_and_members(self):
        self.assertIn("type", self._kind("Box"))
        self.assertIn("type", self._kind("Base"))
        self.assertIn("member variable", self._kind("value"))
        self.assertIn("member variable", self._kind("b"))
        self.assertIn("method", self._kind("get"))
        self.assertIn("Box", self.a.type_scopes)
        self.assertIn("Base", self.a.type_scopes["Box"].base_types)

    def test_function_parameters_and_locals(self):
        self.assertIn("function", self._kind("main"))
        self.assertIn("parameter", self._kind("x"))
        self.assertIn("variable", self._kind("box"))
        self.assertIn("variable", self._kind("x"))
        self.assertIn("variable", self._kind("i"))
        twice = [s for s in self.a.by_name["twice"]
                 if s.kind == "function"][0]
        self.assertEqual([p.name for p in twice.params], ["x"])
        self.assertTrue(twice.is_definition)

    def test_aliases_macros_and_templates(self):
        self.assertIn("alias", self._kind("ll"))
        self.assertIn("alias", self._kind("pii"))
        self.assertIn("macro", self._kind("rep"))
        self.assertIn("template type", self._kind("T"))

    def test_enum_class_enumerators(self):
        self.assertIn("enum", self._kind("Color"))
        for name in ("Red", "Green", "Blue"):
            self.assertIn("enumerator", self._kind(name))
        self.assertIn("Color", self.a.type_scopes)

    def test_qualified_type_recorded(self):
        box = [s for s in self.a.by_name["box"]
               if s.kind == "variable"][0]
        self.assertIn("Box", box.type)
        self.assertIn("int", box.type)

    def test_constructor_initializer_list(self):
        ctor = [s for s in self.a.by_name["Box"]
                if s.kind == "method"][0]
        self.assertTrue(ctor.is_definition)

    def test_type_body_followed_by_declarators(self):
        text = (u"struct P { int x; } p;\n"
                u"struct Node { int l, r; } tr[400];\n"
                u"typedef struct { int y; } Anon;\n"
                u"Anon an;\n")
        a = self.engine.analyze(text)
        self.assertIn("variable", [s.kind for s in a.by_name.get("p", [])])
        tr = [s for s in a.by_name.get("tr", []) if s.kind == "variable"]
        self.assertTrue(tr)
        self.assertEqual(tr[0].array_size, 400)
        self.assertIn("Anon", a.type_scopes)
        self.assertIn("type", [s.kind for s in a.by_name.get("Anon", [])])

    def test_second_declarator_reuses_full_type(self):
        text = u"std::vector<int> a, b;\nlong long c, d;\n"
        a = self.engine.analyze(text)
        types = {}
        for sym in a.symbols:
            types.setdefault(sym.name, sym.type)
        self.assertEqual(types["a"], types["b"])
        self.assertIn("vector", types["b"])
        self.assertEqual(types["c"], types["d"])
        self.assertIn("long", types["d"])


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def _triggers(self, text, offset, prefix=None):
        items = self.engine.complete(text, offset, prefix=prefix)
        return [d["trigger"] for d in items]

    def test_locals_and_parameters(self):
        src = (u"int add(int left, int right) {\n"
               u"    int total = left + right;\n"
               u"    \n"
               u"}\n")
        offset = src.index(u"    \n", src.index(u"int total")) + 4
        triggers = self._triggers(src, offset)
        self.assertIn("total", triggers)
        self.assertIn("left", triggers)
        self.assertIn("right", triggers)

    def test_member_completion(self):
        src = (u"struct Point { int x; int y; void norm(); };\n"
               u"int main() { Point p; p. }\n")
        offset = src.index(u"p. ") + 2
        triggers = self._triggers(src, offset)
        for name in ("x", "y", "norm"):
            self.assertIn(name, triggers)

    def test_arrow_completion(self):
        src = (u"struct Node { int value; };\n"
               u"int main() { Node *n; n-> }\n")
        offset = src.index(u"n-> ") + 3
        triggers = self._triggers(src, offset)
        self.assertIn("value", triggers)

    def test_range_for_element_member_completion(self):
        src = (u"vector<pair<int, int>> v;\n"
               u"for (auto& e : v) { e. }\n")
        offset = src.index(u"e. ") + 2
        triggers = self._triggers(src, offset)
        self.assertIn("first", triggers)
        self.assertIn("second", triggers)

    def test_call_result_member_completion(self):
        src = u"vector<int> make();\nint main() { make(). }\n"
        offset = src.index(u"make(). ") + len(u"make().")
        triggers = self._triggers(src, offset)
        self.assertIn("push_back", triggers)

    def test_same_scope_redeclaration_prefers_latest(self):
        # The for-init variable leaks into the enclosing scope in this
        # tolerant parser, so the later `vector<int> i` shares one scope
        # with the earlier `int i`: completion must prefer the latest.
        src = (u"void f() {\n"
               u"    for (int i = 0; i < 3; i++) {}\n"
               u"    vector<int> i;\n"
               u"    i.\n"
               u"}\n")
        offset = src.rindex(u"i.") + 2
        triggers = self._triggers(src, offset)
        self.assertIn("push_back", triggers)

    def test_scope_completion(self):
        src = (u"namespace geo {\n"
               u"struct Vec { int x; };\n"
               u"int origin;\n"
               u"}\n"
               u"void f() { geo:: }\n")
        offset = src.index(u"geo:: ") + 5
        triggers = self._triggers(src, offset)
        self.assertIn("Vec", triggers)
        self.assertIn("origin", triggers)

    def test_enum_scope_completion(self):
        src = (u"enum class Color { Red, Green, Blue };\n"
               u"Color c = Color::\n")
        offset = len(src) - 1
        triggers = self._triggers(src, offset)
        for name in ("Red", "Green", "Blue"):
            self.assertIn(name, triggers)

    def test_prefix_filter(self):
        src = (u"int apple = 1; int apricot = 2; int banana = 3;\n"
               u"ap\n")
        offset = len(src) - 1
        triggers = self._triggers(src, offset)
        self.assertIn("apple", triggers)
        self.assertIn("apricot", triggers)
        self.assertNotIn("banana", triggers)

    def test_no_completion_inside_comment_or_string(self):
        src = u"int alpha;\n// al\nconst char *s = \"al\";\n"
        comment_off = src.index(u"// al") + 5
        string_off = src.index(u"\"al\"") + 3
        self.assertEqual(self._triggers(src, comment_off), [])
        self.assertEqual(self._triggers(src, string_off), [])

    def test_line_comment_with_trailing_backslash_spans_lines(self):
        src = u"int a; // comment \\\nint hidden = 1;\nint visible;\n"
        a = self.engine.analyze(src)
        words = [src[t.start:t.end] for t in a.tokens]
        self.assertNotIn("hidden", words)
        self.assertIn("visible", words)

    def test_include_completion(self):
        src = u"#include <vec\n"
        offset = len(src) - 1
        triggers = self._triggers(src, offset)
        self.assertIn("vector", triggers)

    def test_completion_items_have_plugin_shape(self):
        src = u"struct S { int member; };\nvoid f() { S s; s.mem }\n"
        offset = src.index(u"s.mem") + 5
        items = self.engine.complete(src, offset)
        self.assertTrue(items)
        for d in items:
            for key in ("trigger", "insert", "annotation", "annotation_en",
                        "kind", "detail", "detail_en"):
                self.assertIn(key, d)

    def test_auto_iterator_type_is_inferred(self):
        src = (u"vector<int> v;\n"
               u"int main() {\n"
               u"    auto it = v.find(1);\n"
               u"    it\n"
               u"}\n")
        offset = src.rindex(u"it") + 2
        items = self.engine.complete(src, offset)
        by_trigger = dict((d["trigger"], d) for d in items)
        self.assertEqual(by_trigger["it"]["detail"],
                         "vector<int>::iterator")

    def test_auto_value_type_from_at(self):
        src = (u"map<string, int> m;\n"
               u"void f() { auto value = m.at(\"k\"); value; }\n")
        offset = src.rindex(u"value") + 5
        items = self.engine.complete(src, offset)
        by_trigger = dict((d["trigger"], d) for d in items)
        self.assertEqual(by_trigger["value"]["detail"], "int")

    def test_macro_kind_is_macro(self):
        src = u"#define MAXN 100\nint a[MAXN];\nint main() { MAX }\n"
        offset = src.rindex(u"MAX") + 3
        items = self.engine.complete(src, offset)
        by_trigger = dict((d["trigger"], d) for d in items)
        self.assertEqual(by_trigger["MAXN"]["kind"], "d")

    def test_pbds_namespace_completion(self):
        src = u"int main() {\n    __gnu_pbds::\n}\n"
        offset = src.index(u"__gnu_pbds::") + len(u"__gnu_pbds::")
        triggers = self._triggers(src, offset)
        for name in ("tree", "gp_hash_table", "rb_tree_tag"):
            self.assertIn(name, triggers)

    def test_include_completion_details(self):
        src = u"#include <ext/pb_ds/assoc\n"
        offset = len(src) - 1
        items = self.engine.complete(src, offset)
        by_trigger = dict((d["trigger"], d) for d in items)
        entry = by_trigger["ext/pb_ds/assoc_container.hpp"]
        self.assertIn("PBDS", entry["detail"])


class CallInfoTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def test_signature_and_argument_index(self):
        src = (u"void solve(int n, vector<int>& a) {\n}\n"
               u"int main() {\n"
               u"    solve(n, a);\n"
               u"}\n")
        offset = src.index(u"a);") + 1
        info = self.engine.call_info(src, offset)
        self.assertIsNotNone(info)
        self.assertEqual(info.name, "solve")
        self.assertEqual(info.arg_index, 1)
        self.assertEqual(info.arg_count, 2)
        self.assertEqual(info.param, "vector<int>& a")
        self.assertEqual(info.signature,
                         "void solve(int n, vector<int>& a)")

    def test_first_argument(self):
        src = (u"void solve(int n, vector<int>& a) {\n}\n"
               u"int main() { solve(|); }\n")
        offset = src.index(u"|")
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.arg_index, 0)
        self.assertEqual(info.param, "int n")

    def test_unknown_function_still_reports_name(self):
        src = u"int main() { helper(1, 2); }\n"
        offset = src.index(u"2")
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.name, "helper")
        self.assertEqual(info.arg_index, 1)
        self.assertEqual(info.signature, "")

    def test_outside_call_returns_none(self):
        src = u"int main() { int x = 1; }\n"
        offset = src.index(u"1;")
        self.assertIsNone(self.engine.call_info(src, offset))

    def test_nested_call_counts_only_outer_commas(self):
        src = (u"void f(int a, int b, int c) {}\n"
               u"int main() { f(g(1, 2), 3, 4); }\n")
        offset = src.index(u"3,") + 1
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.name, "f")
        self.assertEqual(info.arg_index, 1)

    def test_template_call_name(self):
        src = (u"template <class T> void go(int a, int b) {}\n"
               u"int main() { go<int>(1, 2); }\n")
        offset = src.index(u"2)")
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.name, "go")
        self.assertEqual(info.arg_index, 1)

    def test_template_args_with_call_parens_do_not_shift_arguments(self):
        # 显式模板实参 + 调用括号：make_pair<int,int>(...) 的实参逗号不能
        # 被当成外层 f(...) 的实参分隔符（XC-new-10 回归）。
        src = (u"void f(int a, int b, int c, int d) {}\n"
               u"int main() { f(make_pair<int,int>(1,2), Q); }\n")
        offset = src.index(u"Q)")
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.name, "f")
        self.assertEqual(info.arg_index, 1)
        self.assertEqual(info.param, "int b")

    def test_comparison_commas_are_not_swallowed(self):
        # 实参里的比较运算 x < y, z > (w) 的逗号要保持为外层实参分隔符。
        src = (u"void f(int a, int b, int c, int d) {}\n"
               u"int main() { f(x < y, z > (w), Q); }\n")
        offset = src.index(u"Q)")
        info = self.engine.call_info(src, offset)
        self.assertEqual(info.arg_index, 2)
        self.assertEqual(info.param, "int c")


class DefinitionTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def test_find_function_definition(self):
        src = (u"int helper(int x);\n"
               u"int helper(int x) { return x; }\n"
               u"int main() { return helper(1); }\n")
        hits = self.engine.find_definitions(
            src, "helper", src.index(u"helper(1)"))
        self.assertTrue(hits)
        self.assertEqual(hits[0]["line"], 2)
        self.assertEqual(hits[0]["kind"], "function")

    def test_find_type_and_member(self):
        src = (u"struct Widget { int size; };\n"
               u"int main() { Widget w; return w.size; }\n")
        hits = self.engine.find_definitions(
            src, "Widget", src.index(u"Widget w"))
        self.assertTrue(hits)
        self.assertEqual(hits[0]["line"], 1)
        hits = self.engine.find_definitions(
            src, "size", src.index(u"w.size"))
        self.assertTrue(hits)
        self.assertEqual(hits[0]["line"], 1)

    def test_find_enum_enumerator(self):
        src = (u"enum class Mode { Fast, Slow };\n"
               u"Mode m = Mode::Fast;\n")
        hits = self.engine.find_definitions(
            src, "Fast", src.index(u"Mode::Fast") + 6)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["line"], 1)

    def test_missing_symbol_returns_empty(self):
        hits = self.engine.find_definitions(
            u"int main() { return 0; }\n", "does_not_exist")
        self.assertEqual(hits, [])

    def test_definition_offsets_point_at_names(self):
        src = u"int counter = 0;\nint main() { return counter; }\n"
        hits = self.engine.find_definitions(
            src, "counter", src.index(u"return counter"))
        self.assertTrue(hits)
        off = hits[0]["offset"]
        self.assertEqual(src[off:off + len("counter")], "counter")
        self.assertEqual(hits[0]["line"], 1)


class ArrayBoundsTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def _bounds(self, src):
        return [d for d in self.engine.diagnostics(src)
                if d["code"] == "array-bounds"]

    def test_declaration_is_not_an_access(self):
        self.assertEqual(self._bounds(u"int a[10];\n"), [])

    def test_in_bounds_and_out_of_bounds(self):
        self.assertEqual(
            self._bounds(u"int a[10];\nint main() { a[9]; }\n"), [])
        diags = self._bounds(u"int a[10];\nint main() { a[10]; }\n")
        self.assertEqual(len(diags), 1)
        self.assertEqual(diags[0]["line"], 2)

    def test_negative_suffix_hex_and_octal_indices(self):
        self.assertEqual(
            len(self._bounds(u"int a[10];\nint main() { a[-1]; }\n")), 1)
        self.assertEqual(
            len(self._bounds(u"int a[10];\nint main() { a[10u]; }\n")), 1)
        self.assertEqual(
            len(self._bounds(u"int a[10];\nint main() { a[0xA]; }\n")), 1)
        # C-style octal: 010 == 8 (valid), 077 == 63 (out of bounds).
        self.assertEqual(
            self._bounds(u"int a[10];\nint main() { a[010]; }\n"), [])
        self.assertEqual(
            len(self._bounds(u"int a[10];\nint main() { a[077]; }\n")), 1)

    def test_multidimensional_chain(self):
        self.assertEqual(
            len(self._bounds(
                u"int a[2][3];\nint main() { a[2][0]; }\n")), 1)
        self.assertEqual(
            len(self._bounds(
                u"int a[2][3];\nint main() { a[0][3]; }\n")), 1)
        self.assertEqual(
            self._bounds(u"int a[2][3];\nint main() { a[1][2]; }\n"), [])
        self.assertEqual(
            len(self._bounds(
                u"int a[2][3];\nint main() { a[2][3]; }\n")), 2)

    def test_shadowing_non_array_stops_the_search(self):
        src = (u"int a[10];\n"
               u"void f() { int *a = nullptr; a[10]; }\n")
        self.assertEqual(self._bounds(src), [])

    def test_inner_array_shadows_outer_size(self):
        src = (u"void f() { int a[2]; a[1]; }\n"
               u"void g() { int a[10]; a[9]; }\n")
        self.assertEqual(self._bounds(src), [])
        src = u"void f() { int a[2]; a[2]; }\n"
        self.assertEqual(len(self._bounds(src)), 1)

    def test_member_array_is_not_resolved_through_scope(self):
        src = (u"int a[10];\n"
               u"struct S { int a[2]; };\n"
               u"void f() { S s; s.a[10]; }\n")
        self.assertEqual(self._bounds(src), [])


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def _codes(self, src):
        return [d["code"] for d in self.engine.diagnostics(src)]

    def test_balanced_code_has_no_diagnostics(self):
        self.assertEqual(self._codes(u"int main() { return 0; }\n"), [])

    def test_unclosed_and_extra_brackets(self):
        self.assertIn("unclosed-bracket", self._codes(u"int main() {\n"))
        self.assertIn("extra-bracket", self._codes(u"int main() { return 0; }}\n"))

    def test_unterminated_string_and_comment(self):
        self.assertIn("unterminated-string", self._codes(u'const char *s = "x;\n'))
        self.assertIn("unterminated-comment", self._codes(u"/* never closed\n"))

    def test_fullwidth_punctuation(self):
        src = u"int main() ｛ return 0; ｝\n"
        diags = self.engine.diagnostics(src)
        codes = [d["code"] for d in diags]
        self.assertEqual(codes.count("fullwidth"), 2)
        self.assertEqual(diags[0]["line"], 1)

    def test_malformed_include(self):
        self.assertIn("malformed-include", self._codes(u"#include <vector\n"))

    def test_unterminated_if_and_extra_endif(self):
        self.assertIn("unterminated-if", self._codes(u"#if 1\nint x;\n"))
        self.assertIn("extra-endif", self._codes(u"#endif\n"))

    def test_basic_checks_tuple_shape(self):
        problems = self.engine.basic_checks(u"int main() {\n")
        self.assertTrue(problems)
        self.assertEqual(len(problems[0]), 5)
        line, col, severity, en, zh = problems[0]
        self.assertEqual(line, 1)
        self.assertIn(severity, ("error", "warning"))
        self.assertTrue(en)
        self.assertTrue(zh)

    def test_basic_checks_include_preprocessor_diagnostics(self):
        problems = self.engine.basic_checks(u"#include <vector\n#if 1\n")
        messages = [p[3] for p in problems]
        self.assertTrue(any("Malformed #include" in m for m in messages))
        self.assertTrue(any("#if" in m for m in messages))

    def test_basic_checks_cache_returns_same_result(self):
        src = u"int main() {\n"
        first = self.engine.basic_checks(src, cache_key=5, version=1)
        second = self.engine.basic_checks(src, cache_key=5, version=1)
        self.assertIs(first, second)
        # Same text under a new version hits the content key: identical
        # problems without a second lex pass (deliberate 2026-11-28 change).
        third = self.engine.basic_checks(src, cache_key=5, version=2)
        self.assertIs(first, third)


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.engine = ca_fast.FastEngine()

    def test_same_text_hits_cache(self):
        a1 = self.engine.analyze(SAMPLE, cache_key=1, version=1)
        a2 = self.engine.analyze(SAMPLE, cache_key=1, version=1)
        self.assertIs(a1, a2)
        self.assertEqual(self.engine.stats["incremental"], 0)

    def test_same_text_with_different_version_hits_content_cache(self):
        src = u"int a[2]; int main(){a[1];}\n"
        first = self.engine.analyze(src, cache_key=10, version=1)
        second = self.engine.analyze(src, cache_key=10, version=2)
        self.assertIs(first, second)
        self.assertEqual(second.version, 2)
        self.assertEqual(self.engine.stats["analyses"], 1)

    def test_crc32_collision_cannot_reuse_analysis_for_changed_text(self):
        bad = u"int a[2]; int main(){a[2];} // 2P0lFAJ!"
        good = u"int a[2]; int main(){a[1];} // AAAAAAAA"
        self.assertEqual(len(bad), len(good))
        import zlib
        version = zlib.crc32(bad.encode("utf-8"))
        self.assertEqual(version, 1022282438)
        self.assertEqual(version, zlib.crc32(good.encode("utf-8")))
        self.assertTrue(any(d["code"] == "array-bounds"
                            for d in self.engine.diagnostics(
                                bad, cache_key="view", version=version)))
        self.assertEqual(self.engine.diagnostics(
            good, cache_key="view", version=version), [])
        analysis = self.engine.analyze(good, cache_key="view", version=version)
        self.assertEqual(analysis.text, good)

    def test_edit_one_line_keeps_prefix_tokens(self):
        src = u"int a;\nint b;\nint c;\n"
        a1 = self.engine.analyze(src, cache_key=7, version=1)
        src2 = u"int a;\nint b;\nint changed;\n"
        a2 = self.engine.analyze(src2, cache_key=7, version=2)
        self.assertTrue(a2.incremental)
        self.assertGreater(a2.reused_tokens, 0)
        self.assertLess(len(a2.tokens), len(a1.tokens) + 4)
        names = [t for t in a2.tokens
                 if a2.text[t.start:t.end] == "changed"]
        self.assertEqual(len(names), 1)
        self.assertEqual(names[0].line, 3)

    def test_edit_before_symbols_updates_line_numbers(self):
        src = u"int a;\nint target;\n"
        self.engine.analyze(src, cache_key=8, version=1)
        src2 = u"// new line\n// another\nint a;\nint target;\n"
        a2 = self.engine.analyze(src2, cache_key=8, version=2)
        hits = self.engine.find_definitions(
            src2, "target", src2.index(u"target"), cache_key=8, version=2)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["line"], 4)

    def test_edit_inside_multiline_comment_is_correct(self):
        src = u"/* one\ntwo\nthree */\nint value;\n"
        self.engine.analyze(src, cache_key=9, version=1)
        src2 = u"/* one\ntwo changed\nthree */\nint value;\n"
        a2 = self.engine.analyze(src2, cache_key=9, version=2)
        value = [t for t in a2.tokens
                 if a2.text[t.start:t.end] == "value"][0]
        self.assertEqual(value.line, 4)
        self.assertEqual(a2.diags, [])

    def test_edit_inside_backslash_continued_string_matches_full(self):
        src = u'const char* s = "abc\\\ndef";\nint x = 1;\n'
        self.engine.analyze(src, cache_key=11, version=1)
        src2 = src.replace(u'def";', u'dez";')
        a2 = self.engine.analyze(src2, cache_key=11, version=2)
        self.assertTrue(a2.incremental)
        fresh = ca_fast.FastEngine().analyze(src2)
        self.assertEqual(
            [(t.kind, src2[t.start:t.end]) for t in a2.tokens],
            [(t.kind, src2[t.start:t.end]) for t in fresh.tokens])
        self.assertEqual([(d.line, d.code) for d in a2.diags],
                         [(d.line, d.code) for d in fresh.diags])

    def test_edit_inside_spliced_line_comment_matches_full(self):
        src = u"int a; // comment \\\nstill comment\nint b;\n"
        self.engine.analyze(src, cache_key=12, version=1)
        src2 = src.replace(u"still comment", u"changed comment")
        a2 = self.engine.analyze(src2, cache_key=12, version=2)
        self.assertTrue(a2.incremental)
        fresh = ca_fast.FastEngine().analyze(src2)
        self.assertEqual(
            [(t.kind, src2[t.start:t.end]) for t in a2.tokens],
            [(t.kind, src2[t.start:t.end]) for t in fresh.tokens])
        self.assertEqual([(d.line, d.code) for d in a2.diags],
                         [(d.line, d.code) for d in fresh.diags])

    def _assert_matches_full(self, engine, text):
        a_inc = engine.analyze(text, cache_key="eq", version=99)
        a_full = ca_fast.FastEngine().analyze(text)
        self.assertEqual(
            [(t.kind, text[t.start:t.end]) for t in a_inc.tokens],
            [(t.kind, text[t.start:t.end]) for t in a_full.tokens])
        self.assertEqual(
            [(d.line, d.col, d.code, d.en) for d in a_inc.diags],
            [(d.line, d.col, d.code, d.en) for d in a_full.diags])
        self.assertEqual(
            sorted((s.name, s.kind, s.type) for s in a_inc.symbols),
            sorted((s.name, s.kind, s.type) for s in a_full.symbols))
        self.assertEqual(
            sorted((n, m.body, dead)
                   for (n, m, dead) in a_inc.macro_events),
            sorted((n, m.body, dead)
                   for (n, m, dead) in a_full.macro_events))
        self.assertEqual(sorted(a_inc.type_scopes),
                         sorted(a_full.type_scopes))
        self.assertEqual(sorted(a_inc.includes), sorted(a_full.includes))
        self.assertEqual(a_inc.using_std, a_full.using_std)

    def test_incremental_equivalence_across_edits(self):
        # Snapshot sharing (closed scopes) and checkpoint resume must be
        # observationally identical to a fresh full parse.
        eng = ca_fast.FastEngine()
        text = (u"#include <vector>\n"
                u"struct P { int x; };\n"
                u"#define N 4\n"
                u"void f(vector<P>& v) {\n"
                u"    for (auto& e : v) { e. }\n"
                u"    int a[N];\n"
                u"    a[N] = 1;\n"
                u"}\n")
        eng.analyze(text, cache_key="eq", version=1)
        edits = [
            text.replace(u"e. }", u"e.x }"),
            text.replace(u"int a[N];", u"int a[8];"),
            text.replace(u"N 4", u"N 10"),
            text.replace(u"struct P { int x; };", u"struct P { int x, y; };"),
            text.replace(u"a[N] = 1;", u"a[0] = 1;"),
            text.replace(u"#define N 10\n", u""),
        ]
        for i, edited in enumerate(edits):
            eng.analyze(edited, cache_key="eq", version=i + 2)
            self._assert_matches_full(eng, edited)

    def test_cache_limit_evicts_old_entries(self):
        eng = ca_fast.FastEngine(cache_limit=2)
        eng.analyze(u"int a;\n", cache_key=1, version=1)
        eng.analyze(u"int b;\n", cache_key=2, version=1)
        eng.analyze(u"int c;\n", cache_key=3, version=1)
        self.assertNotIn(1, eng._cache)
        self.assertIn(3, eng._cache)

    def test_clear_drops_cache(self):
        self.engine.analyze(u"int a;\n", cache_key=1, version=1)
        self.engine.clear()
        self.assertEqual(self.engine._cache, {})


class ModuleApiTests(unittest.TestCase):
    def test_module_level_helpers(self):
        src = u"struct Foo { int n; };\nFoo f;\n"
        a = ca_fast.analyze(src)
        self.assertIn("Foo", a.by_name)
        items = ca_fast.complete(src, len(src), prefix=u"F")
        self.assertIn("Foo", [d["trigger"] for d in items])
        hits = ca_fast.find_definitions(src, "Foo")
        self.assertTrue(hits)
        self.assertEqual(ca_fast.basic_checks(u"int x;\n"), [])

    def test_engine_singleton_is_stable(self):
        self.assertIs(ca_fast.engine(), ca_fast.engine())


class MacroUndefTests(unittest.TestCase):
    """#undef removes the macro and its symbol; earlier uses stay typed."""

    def _names(self, text):
        a = ca_fast.FastEngine().analyze(text, cache_key=1, version=1)
        return set(sym.name for sym in a.symbols)

    def test_undef_stops_macro_symbol_and_typing(self):
        # lowercase macro name so the capitalized-class heuristic cannot
        # re-type the post-undef declaration (pre-existing tolerance).
        text = (u"#define wtype std::vector<int>\n"
                u"wtype good = 1;\n"
                u"#undef wtype\n"
                u"wtype bad = 2;\n")
        names = self._names(text)
        self.assertIn("good", names)
        self.assertNotIn("bad", names)

    def test_undef_stops_member_resolution(self):
        marked = (u"#define Vec vector<int>\n"
                  u"#undef Vec\n"
                  u"void f(){ Vec v; v.|}")
        items = ca_fast.complete(marked.replace("|", ""), marked.index("|"),
                                 cache_key=1, version=1)
        self.assertNotIn("push_back", [d["trigger"] for d in items])

    def test_undef_then_redefine_resolves_members(self):
        marked = (u"#define Vec vector<int>\n"
                  u"#undef Vec\n"
                  u"#define Vec std::vector<int>\n"
                  u"void f(){ Vec v; v.|}")
        items = ca_fast.complete(marked.replace("|", ""), marked.index("|"),
                                 cache_key=2, version=1)
        self.assertIn("push_back", [d["trigger"] for d in items])

    def test_macro_defined_after_cursor_not_offered(self):
        marked = u"void f(){ q(); |}\n#define later_macro 42\nint z = 1;\n"
        items = ca_fast.complete(marked.replace("|", ""), marked.index("|"),
                                 cache_key=3, version=1)
        self.assertNotIn("later_macro", [d["trigger"] for d in items])


class AliasMapCacheTests(unittest.TestCase):
    """One alias map per parse, rebuilt exactly when the parser state moves.

    ``_alias_map`` memoises its ``by_name`` walk so macro-typed
    declarations stop rebuilding it per statement; a new ``alias`` symbol
    (or a fresh/checkpoint-restored parser) must force a rebuild with the
    latest state instead of reusing a stale map.  Declaration-order
    semantics (before/after a ``using``) must survive the memo.
    """

    def _count_builds(self):
        """Monkeypatch ``_build_alias_map`` and return a resettable counter."""
        orig = ca_fast._Parser._build_alias_map
        counter = {"builds": 0}

        def counting(self_parser):
            counter["builds"] += 1
            return orig(self_parser)

        ca_fast._Parser._build_alias_map = counting

        def reset():
            counter["builds"] = 0

        def restore():
            ca_fast._Parser._build_alias_map = orig

        return counter, reset, restore

    def _variables(self, analysis):
        return [(s.name, s.type) for s in analysis.symbols
                if s.kind == "variable"]

    def test_macro_decl_before_using_not_registered_after_registered(self):
        marked = (u"#define W A\n"
                  u"void early(){ W v; }\n"
                  u"using A = std::vector<int>;\n"
                  u"void late(){ W u; u.|}")
        text = marked.replace("|", "")
        a = ca_fast.FastEngine().analyze(text, cache_key=1, version=1)
        names = set(sym.name for sym in a.symbols)
        self.assertNotIn("v", names)
        self.assertIn("u", names)
        items = ca_fast.complete(text, marked.index("|"),
                                 cache_key=2, version=1)
        self.assertIn("push_back", [d["trigger"] for d in items])

    def test_alias_before_macro_decl_still_resolves(self):
        marked = (u"using A = std::vector<int>;\n"
                  u"#define W A\n"
                  u"void f(){ W u; u.|}")
        items = ca_fast.complete(marked.replace("|", ""), marked.index("|"),
                                 cache_key=3, version=1)
        self.assertIn("push_back", [d["trigger"] for d in items])

    def test_alias_map_built_once_per_parse(self):
        src = (u"#include <vector>\n"
               u"using V = std::vector<int>;\n"
               u"#define W V\n" +
               u"".join(u"W v%d;\n" % i for i in range(30)))
        counter, reset, restore = self._count_builds()
        try:
            a = ca_fast.FastEngine().analyze(src, cache_key=1, version=1)
        finally:
            restore()
        self.assertEqual(counter["builds"], 1)
        variables = [(n, t) for (n, t) in self._variables(a)
                     if n.startswith("v")]
        self.assertEqual(len(variables), 30)
        # Every macro-typed declaration resolved identically.
        self.assertEqual(len(set(t for (_, t) in variables)), 1)
        self.assertEqual(variables[0][1], u"W")

    def test_alias_map_rebuilt_when_alias_added_midparse(self):
        # ``W a;`` parses before ``using V`` exists (macro expands to an
        # unknown name, not type-like -> skipped); once the alias symbol is
        # added the map must be rebuilt so ``W b;`` resolves as before.
        src = (u"#define W V\n"
               u"W a;\n"
               u"using V = std::vector<int>;\n"
               u"W b;\n")
        counter, reset, restore = self._count_builds()
        try:
            a = ca_fast.FastEngine().analyze(src, cache_key=1, version=1)
        finally:
            restore()
        self.assertEqual(counter["builds"], 2)
        self.assertEqual(self._variables(a), [(u"b", u"W")])

    def test_alias_map_not_reused_across_parses(self):
        counter, reset, restore = self._count_builds()
        resumes = []
        orig_fc = ca_fast._Parser.from_checkpoint
        ca_fast._Parser.from_checkpoint = classmethod(
            lambda cls, *args, **kwargs:
                resumes.append(1) or orig_fc.__func__(cls, *args, **kwargs))
        eng = ca_fast.FastEngine()
        try:
            t1 = u"using V = std::vector<int>;\n#define W V\nW a;\n"
            eng.analyze(t1, cache_key=7, version=1)
            # Append-only edit: the engine re-parses (fresh parser here) and
            # must rebuild from the new state instead of reusing parse 1's
            # map.
            reset()
            t2 = t1 + u"W b;\n"
            a2 = eng.analyze(t2, cache_key=7, version=2)
            self.assertGreaterEqual(counter["builds"], 1)
            self.assertIn((u"b", u"W"), self._variables(a2))
            # Same-boundary edit: parse 2 captured a checkpoint at this
            # token boundary, so the engine resumes from it; the restored
            # parser must start with a cleared alias map.
            reset()
            t3 = t1 + u"W x;\n"
            a3 = eng.analyze(t3, cache_key=7, version=3)
            # WP3: the append-only edit above now also resumes from parse 1's
            # tail checkpoint (prefix-verified), so both edits resume.  The
            # correctness assertions below are the real guard: no symbol
            # from the other revision may leak into the resumed parse.
            self.assertEqual(resumes, [1, 1])
            self.assertGreaterEqual(counter["builds"], 1)
            self.assertIn((u"x", u"W"), self._variables(a3))
            self.assertNotIn((u"b", u"W"), self._variables(a3))
        finally:
            ca_fast._Parser.from_checkpoint = orig_fc
            restore()

    def test_alias_map_cache_matches_uncached_build(self):
        src = (u"#include <vector>\n"
               u"#define W V\n"
               u"W a;\n"
               u"using V = std::vector<int>;\n"
               u"W b;\n"
               u"#define N I\n"
               u"N c;\n"
               u"using I = int;\n"
               u"N d;\n"
               u"using P = std::pair<int, int>;\n"
               u"P e;\n"
               u"W f;\n")

        def snapshot(a):
            return ([(s.name, s.kind, s.type, s.signature, s.offset,
                      s.name_offset, s.end_offset, s.array_size,
                      s.is_definition) for s in a.symbols],
                    [(d.get("code"), d.get("offset"), d.get("en"))
                     for d in a.diags])

        cached = snapshot(
            ca_fast.FastEngine().analyze(src, cache_key=1, version=1))
        # Old behaviour: every caller rebuilds the map from ``by_name``.
        orig = ca_fast._Parser._alias_map
        ca_fast._Parser._alias_map = \
            lambda self: ca_fast._Parser._build_alias_map(self)
        try:
            uncached = snapshot(
                ca_fast.FastEngine().analyze(src, cache_key=1, version=1))
        finally:
            ca_fast._Parser._alias_map = orig
        self.assertEqual(cached, uncached)


class MacroArrayBoundsTests(unittest.TestCase):
    def _bounds(self, src):
        return [d for d in ca_fast.FastEngine().diagnostics(src)
                if d["code"] == "array-bounds"]

    def test_macro_size_out_of_bounds_reported(self):
        src = (u"#define N 10\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        diags = self._bounds(src)
        self.assertEqual(len(diags), 1)
        self.assertIn("index 10", diags[0]["en"])
        self.assertIn("size 10", diags[0]["en"])

    def test_macro_size_in_bounds_not_reported(self):
        src = (u"#define N 10\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N - 1] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        self.assertEqual(self._bounds(src), [])

    def test_macro_size_after_undef_not_flagged(self):
        src = (u"#define N 10\n"
               u"#undef N\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        self.assertEqual(self._bounds(src), [])

    def test_macro_size_after_redefine_reports_new_value(self):
        # define 10 -> undef -> define 20: the subscript past the
        # redefinition must be checked against the *new* value 20.
        src = (u"#define N 10\n"
               u"#undef N\n"
               u"#define N 20\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        diags = self._bounds(src)
        self.assertEqual(len(diags), 1)
        self.assertIn("index 20", diags[0]["en"])
        self.assertIn("size 20", diags[0]["en"])

    def test_early_window_use_reported_after_redefine(self):
        # define 10 -> a[N]=1 (window 1) -> undef -> define 20 -> b[N]=1:
        # both subscripts are out of bounds, each against the definition
        # live at its own offset (10 for the early window, 20 after).
        src = (u"#define N 10\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N] = 1;\n"
               u"#undef N\n"
               u"#define N 20\n"
               u"    int b[N];\n"
               u"    b[N] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        diags = self._bounds(src)
        self.assertEqual(len(diags), 2)
        self.assertIn("index 10", diags[0]["en"])
        self.assertIn("size 10", diags[0]["en"])
        self.assertIn("index 20", diags[1]["en"])
        self.assertIn("size 20", diags[1]["en"])

    def test_bare_redefinition_keeps_window_values(self):
        # Same shape without #undef: a bare later #define closes window 1,
        # so a[N]=1 must still report index 10 vs size 10 (not the later
        # value 20) while b[N]=1 reports against 20.
        src = (u"#define N 10\n"
               u"int main() {\n"
               u"    int a[N];\n"
               u"    a[N] = 1;\n"
               u"#define N 20\n"
               u"    int b[N];\n"
               u"    b[N] = 1;\n"
               u"    return 0;\n"
               u"}\n")
        diags = self._bounds(src)
        self.assertEqual(len(diags), 2)
        self.assertIn("index 10", diags[0]["en"])
        self.assertIn("size 10", diags[0]["en"])
        self.assertIn("index 20", diags[1]["en"])
        self.assertIn("size 20", diags[1]["en"])

    def test_incremental_matches_full_after_undef_removal(self):
        # v1 (define) -> v2 (append #undef) -> v3 (undef removed, uses
        # added after its old offset).  The checkpoint must not carry the
        # continuing parse's undef offset into the resume, and the
        # incremental result must equal a fresh full parse of v3.
        eng = ca_fast.FastEngine()
        v1 = u"#define N 10\nint main() {\n"
        eng.analyze(v1, cache_key=11, version=1)
        eng.analyze(v1 + u"#undef N\n", cache_key=11, version=2)
        v3 = v1 + u"    int a[N];\n    a[N] = 1;\n}\n"
        a_inc = eng.analyze(v3, cache_key=11, version=3)
        inc = [d.en for d in a_inc.diags if d.code == "array-bounds"]
        a_full = ca_fast.FastEngine().analyze(v3, cache_key=12, version=1)
        full = [d.en for d in a_full.diags if d.code == "array-bounds"]
        self.assertEqual(
            full,
            [u"Array subscript out of bounds: index 10 exceeds size 10"])
        self.assertEqual(inc, full)
        # The restored macro must not carry a stale dead-zone offset.
        self.assertIsNone(a_inc.macros["N"].undefined_at)
        # The interval view and the dict view must agree: N live in v3.
        self.assertTrue(ca_fast._macro_interval_active(
            a_inc.macro_events, u"N", len(v1) + 5))

    def test_non_numeric_macro_size_stays_exempt(self):
        src = (u"#define N n\n"
               u"int main() { int n = 4; int a[N]; a[N] = 1; return 0; }\n")
        self.assertEqual(self._bounds(src), [])


class EngineCachePolicyTests(unittest.TestCase):
    def test_text_cache_bounded_across_revisions(self):
        eng = ca_fast.FastEngine()
        base = u"int a;\nint b;\n"
        for i in range(20):
            eng.analyze(base + u"// pad%d\n" % i, cache_key=1, version=i)
        self.assertLessEqual(len(eng._text_cache), 2)

    def test_basic_checks_content_key_skips_relex_on_same_text(self):
        calls = []
        orig = ca_fast._lex

        def counting(*args, **kwargs):
            calls.append(1)
            return orig(*args, **kwargs)

        text = u"int a[10];\nint main(){ a[10] = 1; }\n"
        eng = ca_fast.FastEngine()
        ca_fast._lex = counting
        try:
            p1 = eng.basic_checks(text, cache_key="a", version="v1")
            first = len(calls)
            p2 = eng.basic_checks(text, cache_key="a", version="v2")
            second = len(calls)
            # A genuinely different buffer must re-lex (no false content hit).
            eng.basic_checks(text + u"x", cache_key="a", version="v3")
        finally:
            ca_fast._lex = orig
        self.assertEqual(p1, p2)
        self.assertEqual(second, first)
        self.assertGreater(len(calls), second)


class LegacyFallbackGateTests(unittest.TestCase):
    """The legacy re-scan only runs when the fast engine has no prefix hit."""

    def test_strict_prefix_hit_skips_legacy(self):
        calls = []
        import cppassistant_core.ca_fast as cf

        orig = cf._legacy_engine

        def counting():
            calls.append(1)
            return orig()

        text = (u"#include <vector>\n"
                u"using namespace std;\n"
                u"void work(vector<int>& v) {\n"
                u"    vector<int> values;\n"
                u"    va|")
        offset = text.index("|")
        cf._legacy_engine = counting
        try:
            items = ca_fast.complete(text.replace("|", ""), offset,
                                     cache_key=1, version=1)
        finally:
            cf._legacy_engine = orig
        self.assertEqual(calls, [])
        self.assertTrue(any(d["trigger"].startswith("va")
                            for d in items))

    def test_no_fast_prefix_hit_still_falls_back(self):
        import cppassistant_core.ca_fast as cf
        orig = cf._legacy_engine
        calls = []

        def counting():
            calls.append(1)
            return orig()

        text = u"void f(){ }\nqq|"
        offset = text.index("|")
        cf._legacy_engine = counting
        try:
            ca_fast.complete(text.replace("|", ""), offset,
                             cache_key=2, version=1)
        finally:
            cf._legacy_engine = orig
        self.assertEqual(len(calls), 1)

class HotPathReuseTests(unittest.TestCase):
    """WP3: prefix reuse on the keystroke path must be observationally
    identical to a fresh full pass."""

    def _full(self, text):
        return ca_fast.FastEngine().analyze(text)

    def _inc(self, text, edited, key="hot"):
        eng = ca_fast.FastEngine()
        eng.analyze(text, cache_key=key, version=1)
        return eng.analyze(edited, cache_key=key, version=2)

    def _assert_same(self, a_inc, a_full, text):
        self.assertEqual(
            [(t.kind, text[t.start:t.end]) for t in a_inc.tokens],
            [(t.kind, text[t.start:t.end]) for t in a_full.tokens])
        self.assertEqual(
            [(d.line, d.col, d.code, d.en) for d in a_inc.diags],
            [(d.line, d.col, d.code, d.en) for d in a_full.diags])
        self.assertEqual(
            sorted((s.name, s.kind, s.type) for s in a_inc.symbols),
            sorted((s.name, s.kind, s.type) for s in a_full.symbols))
        self.assertEqual(
            sorted((n, m.body, dead) for (n, m, dead) in a_inc.macro_events),
            sorted((n, m.body, dead) for (n, m, dead) in a_full.macro_events))
        self.assertEqual(sorted(a_inc.type_scopes), sorted(a_full.type_scopes))
        self.assertEqual(sorted(a_inc.includes), sorted(a_full.includes))
        self.assertEqual(a_inc.using_std, a_full.using_std)

    def test_append_edit_matches_full(self):
        text = (u"#include <vector>\n"
                u"struct P { int x; };\n"
                u"int f(int a) { return a; }\n")
        edited = text + u"int g(int b) { return b + 1; }\n"
        a_inc = self._inc(text, edited)
        self.assertTrue(a_inc.incremental)
        self._assert_same(a_inc, self._full(edited), edited)

    def test_middle_edit_matches_full(self):
        text = (u"#define N 4\n"
                u"int a[N];\n"
                u"void f() { a[N] = 1; }\n"
                u"int tail = 2;\n")
        edited = text.replace(u"int a[N];", u"int a[8];")
        a_inc = self._inc(text, edited)
        self._assert_same(a_inc, self._full(edited), edited)

    def test_new_bracket_imbalance_after_prefix_reuse_matches_full(self):
        text = u"void f() { int a = (1 + 2); }\nint z = 3;\n"
        edited = u"void f() { int a = (1 + 2)); }\nint z = 3;\n"
        a_inc = self._inc(text, edited)
        self._assert_same(a_inc, self._full(edited), edited)

    def test_bracket_scan_resume_matches_full_scan(self):
        text = (u"int a = f(g(1), h[2]);\n"
                u"struct S { int m; };\n"
                u"void q() { S s; s.m = (a[0]); }\n")
        eng = ca_fast.FastEngine()
        a = eng.analyze(text)
        full_diags, full_match = ca_fast._bracket_scan(text, a.tokens)
        boundary = len(a.tokens) // 2
        state = ca_fast._bracket_scan_state(text, a.tokens, boundary)
        diags, match = ca_fast._bracket_scan_resume(
            text, a.tokens, boundary, state)
        self.assertEqual([(d.offset, d.code) for d in diags],
                         [(d.offset, d.code) for d in full_diags])
        self.assertEqual(match, full_match)

    def test_in_comment_matches_linear_scan(self):
        text = (u"int a; // one\n"
                u"/* two\n three */\n"
                u"int b;\n"
                u"// four\n"
                u"int c;\n")
        a = ca_fast.FastEngine().analyze(text)
        for off in range(len(text) + 1):
            expected = any(s <= off < e for (s, e) in a.comment_ranges)
            self.assertEqual(a.in_comment(off), expected,
                             "offset %d" % off)

    def test_legacy_fallback_not_reused_across_revisions(self):
        import cppassistant_core.ca_fast as cf
        orig = cf._legacy_engine
        calls = []

        class _Stub(object):
            def analyze(self, text, offset, cache_key=None,
                        cache_version=None, clangd_style=True):
                calls.append(cache_version)
                return [{"trigger": "rev%d" % cache_version,
                         "insert": "x", "annotation": "", "kind": "f",
                         "detail": "", "detail_en": ""}]

        cf._legacy_engine = lambda: _Stub()
        try:
            eng = ca_fast.FastEngine()
            text1 = u"void f(){ mystery_t m; m. }\n"
            text2 = u"void f(){ mystery_t m; m. }\nint extra;\n"
            items1 = eng.complete(text1, text1.index("m.") + 2,
                                  cache_key=77, version=1)
            items2 = eng.complete(text2, text2.index("m.") + 2,
                                  cache_key=77, version=2)
        finally:
            cf._legacy_engine = orig
        self.assertEqual(len(calls), 2)
        self.assertTrue(any(d["trigger"] == "rev1" for d in items1))
        self.assertTrue(any(d["trigger"] == "rev2" for d in items2))



class PrewarmCacheTests(unittest.TestCase):
    """Background prewarm must be a pure cache fill: identical results."""

    def test_prewarm_fills_cache_and_avoids_reparse(self):
        from cppassistant_core import ca_fast as cf
        text = 'struct S { int a; };\n' + \
            '\n'.join('int var_%d = %d;' % (i, i) for i in range(60)) + \
            '\nS s;\n'
        self.assertFalse(cf.is_warm(text))
        self.assertTrue(cf.prewarm(text))
        self.assertTrue(cf.is_warm(text))
        eng = cf.engine()
        before = eng.stats['analyses']
        got = eng.complete(text, len(text), prefix='', cache_key=('pw', 1),
                           version=99)
        self.assertEqual(eng.stats['analyses'], before,
                         'prewarmed text must hit cache, not re-analyse')
        self.assertIsInstance(got, list)

    def test_prewarm_results_match_fresh_complete(self):
        from cppassistant_core import ca_fast as cf
        text = 'std::vector<int> items;\nvoid f() {\n    items\n}\n'
        cf.prewarm(text)
        eng = cf.engine()
        off = text.index('items\n}') + 6
        got = eng.complete(text, off, prefix='',
                           cache_key=('pw2', 1), version=1)
        fresh = cf.FastEngine().complete(text, off, prefix='',
                                         cache_key=('fr', 1), version=1)
        self.assertEqual(sorted(d['trigger'] for d in got),
                         sorted(d['trigger'] for d in fresh))

if __name__ == "__main__":
    unittest.main()

