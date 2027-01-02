# -*- coding: utf-8 -*-
"""Regression tests for the host lint pipeline, using real plugin functions."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


DEFAULT_SETTINGS = {
    "enable_completions": True,
    "enable_clangd_engine": False,
    "enable_fast_engine": True,
    "show_status_hint": False,
    "display_language": "en",
    "menu_language": "en",
    "cxx_standard": "c++14",
    "lint_engine": "compiler",
    "lint_timeout": 12,
    "lint_debounce": 0.1,
    "instant_basic_check": False,
    "enable_linting": True,
    "enable_pch": False,
    "show_phantoms": False,
    "compiler_path": "",
    "compiler_extra_args": [],
    "include_paths": [],
}


class _Settings(object):
    def __init__(self, data):
        self._data = dict(data)

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value

    def has(self, key):
        return key in self._data

    def to_dict(self):
        return dict(self._data)


class _Region(object):
    def __init__(self, a, b=None):
        self.a = a
        self.b = a if b is None else b

    def begin(self):
        return min(self.a, self.b)

    def end(self):
        return max(self.a, self.b)

    def empty(self):
        return self.a == self.b

    def __iter__(self):
        return iter((self.a, self.b))


class _Any(object):
    def __getattr__(self, name):
        return _Any()

    def __call__(self, *args, **kwargs):
        return _Any()

    def __iter__(self):
        return iter(())

    def __bool__(self):
        return True


def _build_sublime_stub():
    sublime = types.ModuleType("sublime")
    settings = _Settings(DEFAULT_SETTINGS)

    def _getattr(name):
        if name.isupper():
            return 1
        return _Any()

    sublime.__getattr__ = _getattr
    sublime.Region = _Region
    sublime.CompletionItem = lambda **kwargs: kwargs
    sublime.CompletionList = lambda items, flags=0: (items, flags)
    sublime.load_settings = lambda name: settings
    sublime.save_settings = lambda name: None
    sublime.packages_path = lambda: os.path.join(ROOT, "_fake_packages")
    sublime.platform = lambda: "linux"
    sublime.windows = lambda: []
    sublime.set_timeout = lambda fn, ms=0: None
    sublime.set_timeout_async = lambda fn, ms=0: None
    sublime.status_message = lambda msg: None
    sublime.error_message = lambda msg: None
    sublime.ok_cancel_dialog = lambda msg, ok="OK": True
    sublime.active_window = lambda: None
    sublime.find_resources = lambda pattern: []
    sublime.load_resource = lambda path: ""
    sublime.version = lambda: "4000"

    plugin = types.ModuleType("sublime_plugin")

    class _Command(object):
        def __init__(self, *args, **kwargs):
            self.view = None
            self.window = None

    plugin.TextCommand = _Command
    plugin.WindowCommand = _Command
    plugin.ApplicationCommand = _Command
    plugin.EventListener = _Command
    plugin.ViewEventListener = _Command
    return sublime, plugin


class _FakeView(object):
    def __init__(self, text="", point=None, fname="test.cpp", vid=1):
        self.text = text
        self.point = len(text) if point is None else point
        self.fname = fname
        self.vid = vid
        self.status = {}
        self.regions = {}

    def id(self):
        return self.vid

    def buffer_id(self):
        return self.vid + 1000

    def is_valid(self):
        return True

    def score_selector(self, point, selector):
        return 1

    def size(self):
        return len(self.text)

    def change_count(self):
        return 1

    def file_name(self):
        return self.fname

    def substr(self, region):
        return self.text[region.begin():region.end()]

    def line(self, point):
        start = self.text.rfind("\n", 0, point) + 1
        end = self.text.find("\n", point)
        if end < 0:
            end = len(self.text)
        return _Region(start, end)

    def text_point(self, row, col):
        starts = [0]
        starts.extend(i + 1 for i, ch in enumerate(self.text) if ch == "\n")
        if row >= len(starts):
            return len(self.text)
        return min(starts[row] + col, len(self.text))

    def rowcol(self, point):
        before = self.text[:point]
        return before.count("\n"), point - (before.rfind("\n") + 1)

    def sel(self):
        return [_Region(self.point)]

    def set_status(self, key, value):
        self.status[key] = value

    def erase_status(self, key):
        self.status.pop(key, None)

    def erase_regions(self, key):
        self.regions.pop(key, None)

    def add_regions(self, key, regions, *args):
        self.regions[key] = regions


class _FakeTimer(object):
    live = []

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        self.daemon = False
        self.cancelled = False
        self.fired = False
        self.live.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if self.cancelled or self.fired:
            return
        self.fired = True
        self.function()


class _ReadyClient(object):
    def __init__(self, has_document=True):
        self._has_document = has_document

    def is_ready(self):
        return True

    def has_document(self, path):
        return self._has_document


class LintPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {}
        for name in ("sublime", "sublime_plugin", "ca_lint_test_plugin"):
            cls._saved[name] = sys.modules.get(name)
        sublime, plugin = _build_sublime_stub()
        sys.modules["sublime"] = sublime
        sys.modules["sublime_plugin"] = plugin
        pkg = types.ModuleType("ca_lint_test_plugin")
        pkg.__path__ = [ROOT]
        sys.modules["ca_lint_test_plugin"] = pkg
        path = os.path.join(ROOT, "CppAssistant.py")
        spec = importlib.util.spec_from_file_location(
            "ca_lint_test_plugin.CppAssistant", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["ca_lint_test_plugin.CppAssistant"] = module
        spec.loader.exec_module(module)
        cls.m = module

    @classmethod
    def tearDownClass(cls):
        for name, value in cls._saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def setUp(self):
        self.m = type(self).m
        self.settings = sys.modules["sublime"].load_settings(None)
        self._saved_settings = self.settings.to_dict()
        self.ui_calls = []
        sys.modules["sublime"].set_timeout = \
            lambda fn, ms=0: self.ui_calls.append(fn)
        _FakeTimer.live = []
        for name in ("_lint_timers", "_basic_timers", "_clangd_sync_timers"):
            getattr(self.m, name).clear()
        for name in ("_lint_state", "_diag_items", "_diag_store", "_lint_gen",
                     "_basic_gen", "_LINT_CACHE"):
            getattr(self.m, name).clear()
        self.m._clangd_state["client"] = None

    def tearDown(self):
        self.settings._data = self._saved_settings
        for name in ("_lint_timers", "_basic_timers", "_clangd_sync_timers"):
            getattr(self.m, name).clear()
        for name in ("_lint_state", "_diag_items", "_diag_store", "_lint_gen",
                     "_basic_gen", "_LINT_CACHE"):
            getattr(self.m, name).clear()
        self.m._clangd_state["client"] = None
        _FakeTimer.live = []

    def _drain_ui(self):
        while self.ui_calls:
            self.ui_calls.pop(0)()

    def _fire_timers(self):
        for timer in list(_FakeTimer.live):
            timer.fire()
        self._drain_ui()

    def _wait_for(self, predicate, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._drain_ui()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("timed out waiting for lint worker")

    @staticmethod
    def _diag(line, col, msg, code="", tier="compiler", severity="error"):
        return {"line": line, "col": col, "sev_en": severity,
                "msg": msg, "zh": msg, "ctx": "", "ctx_zh": "",
                "notes": [], "tier": tier, "code": code}

    def test_complete_statement_before_semicolon_is_not_incomplete(self):
        text = "obj.missing;"
        view = _FakeView(text, point=text.index(";"))
        self.assertFalse(self.m._is_incomplete_member(view))

    def test_incomplete_member_gets_trailing_full_check_and_timer_cleanup(self):
        view = _FakeView("obj.pu")
        listener = self.m.CaEventListener()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            listener._maybe_lint(view, debounce=True)
            self.assertEqual(len(self.m._lint_timers), 1)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 1)
            self.assertEqual(self.m._lint_timers, {})

    def test_incomplete_member_replaces_active_timer_without_duplicate_checks(self):
        view = _FakeView("obj")
        listener = self.m.CaEventListener()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            listener._maybe_lint(view, debounce=True)
            old = self.m._lint_timers[view.id()]
            view.text = "obj.pu"
            view.point = len(view.text)
            listener._maybe_lint(view, debounce=True)
            self.assertTrue(old.cancelled)
            self.assertEqual(len(self.m._lint_timers), 1)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 1)
            self.assertEqual(self.m._lint_timers, {})

    def test_old_fired_timer_does_not_block_later_incomplete_member_check(self):
        view = _FakeView("obj")
        listener = self.m.CaEventListener()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            listener._maybe_lint(view, debounce=True)
            self._fire_timers()
            view.text = "obj.pu"
            view.point = len(view.text)
            listener._maybe_lint(view, debounce=True)
            self.assertEqual(len(self.m._lint_timers), 1)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 2)
            self.assertEqual(self.m._lint_timers, {})

    def test_incomplete_member_only_suppresses_transient_member_diagnostic(self):
        text = "obj.pu"
        view = _FakeView(text, point=len(text))
        member = self._diag(1, 5, "'obj' has no member named 'pu'")
        other = self._diag(1, 1, "expected ';' before '}' token")
        self.m._lint_state[view.id()] = {"compiler": [member, other]}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        self.assertEqual(self.m._diag_items[view.id()], [other])

        view.text = "obj.missing;"
        view.point = view.text.index(";")
        self.m._lint_state[view.id()] = {"compiler": [member]}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        self.assertEqual(self.m._diag_items[view.id()], [member])

    def test_clangd_warm_failure_falls_back_to_compiler_for_unsaved_view(self):
        view = _FakeView("int main() {", fname="")
        self.settings.set("lint_engine", "clangd")
        self.settings.set("enable_clangd_engine", True)
        self.m._clangd_state["client"] = _ReadyClient()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "_warm_clangd_document",
                                  return_value=False) as warm, \
                mock.patch.object(self.m, "run_lint") as run_lint:
            self.m.CaEventListener()._maybe_lint(view, debounce=True)
            self._fire_timers()
            warm.assert_called_once_with(view)
            self.assertEqual(run_lint.call_count, 1)
            self.assertEqual(self.m._clangd_sync_timers, {})

    def test_clangd_warm_failure_falls_back_to_compiler_for_oversized_view(self):
        view = _FakeView("x" * (self.m._CLANGD_MAX_CHARS + 1))
        self.settings.set("lint_engine", "clangd")
        self.settings.set("enable_clangd_engine", True)
        self.m._clangd_state["client"] = _ReadyClient()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "_warm_clangd_document",
                                  return_value=False), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            self.m.CaEventListener()._maybe_lint(view, debounce=True)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 1)
            self.assertEqual(self.m._clangd_sync_timers, {})

    def test_successful_clangd_sync_does_not_start_compiler(self):
        view = _FakeView("int main() {")
        self.settings.set("lint_engine", "clangd")
        self.settings.set("enable_clangd_engine", True)
        self.m._clangd_state["client"] = _ReadyClient()
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "_warm_clangd_document",
                                  return_value=True), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            self.m.CaEventListener()._maybe_lint(view, debounce=True)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 0)
            self.assertEqual(self.m._clangd_sync_timers, {})

    def test_unchanged_clangd_document_keeps_existing_diagnostics(self):
        view = _FakeView("int main() {")
        self.settings.set("lint_engine", "clangd")
        self.settings.set("enable_clangd_engine", True)
        self.m._clangd_state["client"] = _ReadyClient(has_document=True)
        with mock.patch.object(self.m.threading, "Timer", _FakeTimer), \
                mock.patch.object(self.m, "_warm_clangd_document",
                                  return_value=False), \
                mock.patch.object(self.m, "run_lint") as run_lint:
            self.m.CaEventListener()._maybe_lint(view, debounce=True)
            self._fire_timers()
            self.assertEqual(run_lint.call_count, 0)
            self.assertEqual(self.m._clangd_sync_timers, {})

    def test_renderer_keeps_independent_same_line_diagnostics(self):
        view = _FakeView("int a[10]; a[10] = missing;")
        compiler = self._diag(1, 16, "'missing' was not declared in this scope")
        fast = self._diag(1, 12, "array index 10 is out of bounds for array of 10",
                          "array-bounds", "basic")
        self.m._lint_state[view.id()] = {
            "compiler": [compiler], "basic": [fast]}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        self.assertEqual(self.m._diag_items[view.id()], [fast, compiler])

    def test_renderer_deduplicates_only_exact_diagnostic_identity(self):
        view = _FakeView("int x;")
        compiler = self._diag(1, 5, "unclosed bracket", "unclosed-bracket")
        duplicate = self._diag(1, 5, "unclosed bracket", "unclosed-bracket",
                               "basic")
        other_code = self._diag(1, 5, "unclosed bracket", "other-code",
                                "basic")
        self.m._lint_state[view.id()] = {
            "compiler": [compiler], "basic": [duplicate, other_code]}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        self.assertEqual(self.m._diag_items[view.id()], [compiler, other_code])

    @unittest.skipUnless(shutil.which("g++"), "g++ is required for merge regression")
    def test_real_gcc_and_fast_same_line_diagnostics_survive(self):
        src = ("int main() {\n"
               "    int a[10];\n"
               "    a[10] = missing;\n"
               "    return 0\n"
               "}\n")
        proc = subprocess.run(
            [shutil.which("g++"), "-fsyntax-only", "-std=c++14", "-Wall",
             "-fno-diagnostics-show-caret", "-x", "c++", "-"],
            input=src.encode("utf-8"), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, check=False)
        compiler = self.m.ca_engine.parse_compiler_output(
            proc.stdout.decode("utf-8", "replace"))
        fast = self.m.ca_fast.diagnostics(src)
        view = _FakeView(src)
        self.m._lint_state[view.id()] = {
            "compiler": compiler,
            "basic": self.m._merge_fast_diags([], fast)}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        items = self.m._diag_items[view.id()]
        self.assertTrue(any(d["line"] == 3 and d.get("code") == "array-bounds"
                            for d in items))
        self.assertTrue(any(d["line"] == 3 and "missing" in d.get("msg", "")
                            for d in items))

    @unittest.skipUnless(shutil.which("g++"), "g++ is required for timeout regression")
    def test_real_compiler_timeout_preserves_stale_diagnostics_and_status(self):
        src = "// pad\n" * 45000 + "int main() {\n"
        view = _FakeView(src, fname="")
        old = self._diag(1, 1, "old compiler error")
        self.m._lint_state[view.id()] = {
            "compiler": [old], "compiler_src_hash": "old",
            "compiler_stale": False}
        self.settings.set("instant_basic_check", True)
        self.settings.set("lint_timeout", 0.001)
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.run_basic_check(view)
            self._wait_for(lambda: "basic" in self.m._lint_state.get(view.id(), {}))
            self.assertEqual(self.m._lint_state[view.id()]["compiler"], [old])
            self.assertTrue(self.m._lint_state[view.id()]["compiler_stale"])

            gen = self.m._lint_gen.get(view.id(), 0) + 1
            self.m._lint_gen[view.id()] = gen
            self.m._lint_work(view.id(), src, tempfile.gettempdir(), "", gen,
                              ("timeout-test",))
            self._wait_for(lambda: self.m._lint_state[view.id()].get(
                "compiler_status") == "timeout")
        self.assertEqual(self.m._lint_state[view.id()]["compiler"], [old])
        status_key = self.m.ca_ui.STATUS_KEY
        self.assertIn("timed out", view.status[status_key].lower())
        self.assertNotIn("no syntax errors", view.status[status_key].lower())

    def test_successful_compiler_result_clears_stale_state(self):
        src = "int main() {}\n"
        view = _FakeView(src)
        old = self._diag(1, 1, "old compiler error")
        self.m._lint_state[view.id()] = {
            "compiler": [old], "compiler_stale": True,
            "compiler_status": "pending"}
        gen = self.m._lint_gen.get(view.id(), 0) + 1
        self.m._lint_gen[view.id()] = gen
        with mock.patch.object(self.m, "find_compiler", return_value="g++"), \
                mock.patch.object(self.m, "_compile_with_cmd",
                                  return_value=b""), \
                mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m._lint_work(view.id(), src, tempfile.gettempdir(),
                              view.file_name(), gen, ("success-test",))
            self._drain_ui()
        state = self.m._lint_state[view.id()]
        self.assertEqual(state["compiler"], [])
        self.assertFalse(state["compiler_stale"])
        self.assertEqual(state["compiler_status"], "ok")

    def test_instant_check_reads_tail_beyond_old_300k_limit(self):
        src = "// pad\n" * 45000 + "int a[2]; int main(){a[2];}\n"
        view = _FakeView(src)
        self.settings.set("instant_basic_check", True)
        self.m.run_basic_check(view)
        self._wait_for(lambda: "basic" in self.m._lint_state.get(view.id(), {}))
        bounds = [d for d in self.m._lint_state[view.id()]["basic"]
                  if d.get("code") == "array-bounds"]
        self.assertEqual([(d["line"], d["col"]) for d in bounds], [(45001, 23)])

    def test_full_check_reads_tail_beyond_old_800k_limit(self):
        src = "// pad\n" * 130000 + "int main() {}\n"
        view = _FakeView(src)
        captured = []

        def fake_work(vid, text, *args):
            captured.append(text)

        with mock.patch.object(self.m, "find_compiler", return_value=None), \
                mock.patch.object(self.m, "_lint_work", side_effect=fake_work):
            self.m.run_lint(view)
            deadline = time.time() + 5
            while not captured and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(captured, [src])

    def test_no_compiler_marks_basic_only_and_keeps_fast_diags(self):
        # 无编译器时：tier 不得伪装成 compiler，状态不得伪装 ok，
        # FastEngine 结构诊断（数组越界）必须保留。
        src = ("int main() {\n"
               "    int a[10];\n"
               "    a[10] = 1;\n"
               "    int b[10;\n"
               "    return 0;\n"
               "}\n")
        view = _FakeView(src)
        gen = self.m._lint_gen.get(view.id(), 0) + 1
        self.m._lint_gen[view.id()] = gen
        with mock.patch.object(self.m, "find_compiler", return_value=None), \
                mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m._lint_work(view.id(), src, tempfile.gettempdir(),
                              view.file_name(), gen, ("no-compiler-test",))
            self._drain_ui()
        state = self.m._lint_state[view.id()]
        self.assertEqual(state["compiler_status"], "basic_only")
        tiers = set(d.get("tier") for d in state["compiler"])
        self.assertEqual(tiers, {"basic"})
        self.assertTrue(any("Unclosed bracket" in d.get("msg", "")
                            for d in state["compiler"]))
        self.assertTrue(any(d.get("code") == "array-bounds"
                            for d in state["compiler"]))

    def test_no_compiler_cache_hit_keeps_basic_only_status(self):
        src = "int main() { return 0; }\n"
        view = _FakeView(src)
        ckey = ("no-compiler-cache",)
        with mock.patch.object(self.m, "find_compiler", return_value=None), \
                mock.patch.object(self.m, "_view_by_id", return_value=view):
            for _ in range(2):
                gen = self.m._lint_gen.get(view.id(), 0) + 1
                self.m._lint_gen[view.id()] = gen
                self.m._lint_work(view.id(), src, tempfile.gettempdir(),
                                  view.file_name(), gen, ckey)
                self._drain_ui()
        state = self.m._lint_state[view.id()]
        self.assertEqual(state["compiler_status"], "basic_only")

    def test_no_compiler_clean_file_shows_basic_only_status(self):
        src = "int main() { return 0; }\n"
        view = _FakeView(src)
        gen = self.m._lint_gen.get(view.id(), 0) + 1
        self.m._lint_gen[view.id()] = gen
        with mock.patch.object(self.m, "find_compiler", return_value=None), \
                mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m._lint_work(view.id(), src, tempfile.gettempdir(),
                              view.file_name(), gen, ("no-compiler-clean",))
            self._drain_ui()
        status = view.status.get(self.m.ca_ui.STATUS_KEY, "")
        self.assertIn("basic checks only", status)
        self.assertNotEqual(status.strip(), "")


class Wp5DiagnosticTypeTests(unittest.TestCase):
    """WP5：Diagnostic 具名类型与 _commit_compiler_diags 抽取。"""

    @classmethod
    def setUpClass(cls):
        LintPipelineTests.setUpClass()
        cls.m = LintPipelineTests.m

    @classmethod
    def tearDownClass(cls):
        LintPipelineTests.tearDownClass()

    def setUp(self):
        LintPipelineTests.setUp(self)
        self.m = self.__class__.m

    def tearDown(self):
        LintPipelineTests.tearDown(self)

    def test_diagnostic_has_named_fields_and_dict_access(self):
        from cppassistant_core import ca_types
        d = ca_types.Diagnostic(line=3, col=7, sev_en="error", code="-Wunused",
                                msg="unused variable 'x'", zh="未使用变量 x",
                                tier="compiler")
        self.assertEqual(d.line, 3)
        self.assertEqual(d.col, 7)
        self.assertEqual(d.sev_en, "error")
        self.assertEqual(d.code, "-Wunused")
        self.assertEqual(d["line"], 3)
        self.assertEqual(d["msg"], "unused variable 'x'")
        self.assertEqual(d.get("zh"), "未使用变量 x")
        self.assertEqual(d.get("missing", "fallback"), "fallback")
        self.assertIn("tier", d)

    def test_diagnostic_defaults_for_optional_fields(self):
        from cppassistant_core import ca_types
        d = ca_types.Diagnostic(line=1, col=1, msg="boom")
        self.assertEqual(d.ctx, "")
        self.assertEqual(d.ctx_zh, "")
        self.assertEqual(d.notes, [])
        self.assertEqual(d.tier, "basic")
        self.assertEqual(d.file, "")
        self.assertEqual(d.sev, 0)

    def test_commit_compiler_diags_drops_stale_generation(self):
        vid = 424242
        self.m._lint_gen[vid] = 5
        out = self.m._commit_compiler_diags(
            vid, 4, "int main(){}\n", [], "ok", ("k",))
        self.assertIsNone(out)
        self.assertNotIn(vid, self.m._lint_state)
        self.assertNotIn(vid, self.m._LINT_CACHE)

    def test_commit_compiler_diags_writes_state_and_schedules_render(self):
        vid = 434343
        self.m._lint_gen[vid] = 7
        src = "int main(){}\n"
        diags = [self.m._basic_diags([(1, 0, "error", "e", "e")])[0]]
        scheduled = []
        orig = sys.modules["sublime"].set_timeout
        sys.modules["sublime"].set_timeout = lambda fn, ms=0: scheduled.append(fn)
        try:
            self.assertIsNone(self.m._commit_compiler_diags(
                vid, 7, src, diags, "basic_only", ("k",)))
            for fn in scheduled:
                fn()
        finally:
            sys.modules["sublime"].set_timeout = orig
        st = self.m._lint_state[vid]
        self.assertEqual(st["compiler"], diags)
        self.assertFalse(st["compiler_stale"])
        self.assertEqual(st["compiler_status"], "basic_only")
        self.assertEqual(self.m._LINT_CACHE[vid][0], ("k",))
        self.assertEqual(self.m._LINT_CACHE[vid][2], "basic_only")


class Wp4DiagnosticSlotTests(unittest.TestCase):
    """WP4：clangd/compiler 分槽、诚实 stale、合并优先级与 region 指纹。"""

    @classmethod
    def setUpClass(cls):
        LintPipelineTests.setUpClass()
        cls.m = LintPipelineTests.m

    @classmethod
    def tearDownClass(cls):
        LintPipelineTests.tearDownClass()

    _diag = staticmethod(LintPipelineTests._diag)

    def setUp(self):
        LintPipelineTests.setUp(self)
        self.m = self.__class__.m

    def tearDown(self):
        LintPipelineTests.tearDown(self)

    def _render(self, view):
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())

    def test_clangd_push_does_not_overwrite_compiler_slot(self):
        view = _FakeView("int main() { return 0; }")
        self.settings.set("lint_engine", "clangd")
        comp = self._diag(1, 1, "old compiler error")
        self.m._lint_state[view.id()] = {"compiler": [comp]}
        client = mock.Mock()
        client.diagnostics_for.return_value = [(0, 4, 1, "use of undeclared identifier 'x'")]
        self.m._clangd_state["client"] = client
        with mock.patch.object(self.m, "_view_for_uri", return_value=view):
            self.m._apply_clangd_diagnostics_ui("file:///t.cpp")
        st = self.m._lint_state[view.id()]
        self.assertEqual(st["compiler"], [comp])
        self.assertEqual(len(st["clangd"]), 1)
        self.assertEqual(st["clangd"][0]["line"], 1)
        self.assertEqual(st["clangd"][0]["col"], 5)

    def test_same_position_confirmed_diags_prefer_clangd(self):
        view = _FakeView("int main() { return 0; }")
        comp = self._diag(1, 5, "compiler msg")
        cl = self._diag(1, 5, "clangd msg")
        self.m._lint_state[view.id()] = {"compiler": [comp], "clangd": [cl]}
        self._render(view)
        self.assertEqual(self.m._diag_items[view.id()], [cl])

    def test_dead_clangd_client_marks_diagnostics_stale(self):
        view = _FakeView("int main() { return 0; }")
        self.settings.set("lint_engine", "clangd")
        self.m._lint_state[view.id()] = {
            "clangd": [self._diag(1, 1, "err")], "compiler_stale": False}
        dead = mock.Mock()
        dead.is_ready.return_value = False
        self.m._clangd_state["client"] = dead
        self._render(view)
        status = view.status.get(self.m.ca_ui.STATUS_KEY, "")
        self.assertIn("stale", status)

    def test_clangd_push_older_than_30s_marks_stale(self):
        view = _FakeView("int main() { return 0; }")
        self.settings.set("lint_engine", "clangd")
        self.m._lint_state[view.id()] = {
            "clangd": [self._diag(1, 1, "err")], "compiler_stale": False}
        ready = mock.Mock()
        ready.is_ready.return_value = True
        self.m._clangd_state["client"] = ready
        self.m._CLANGD_PUSH_AT[view.id()] = time.time() - 31.0
        self._render(view)
        status = view.status.get(self.m.ca_ui.STATUS_KEY, "")
        self.assertIn("stale", status)

    def test_fresh_clangd_push_is_not_stale(self):
        view = _FakeView("int main() { return 0; }")
        self.settings.set("lint_engine", "clangd")
        self.m._lint_state[view.id()] = {
            "clangd": [self._diag(1, 1, "err")], "compiler_stale": False}
        ready = mock.Mock()
        ready.is_ready.return_value = True
        self.m._clangd_state["client"] = ready
        self.m._CLANGD_PUSH_AT[view.id()] = time.time()
        self._render(view)
        status = view.status.get(self.m.ca_ui.STATUS_KEY, "")
        self.assertNotIn("stale", status)

    def test_render_fingerprint_skips_unchanged_add_regions(self):
        view = _FakeView("int main() { return 0; }")
        self.m._lint_state[view.id()] = {
            "compiler": [self._diag(1, 5, "err")]}
        self._render(view)
        calls = []
        orig_add = view.add_regions
        orig_erase = view.erase_regions

        def add(key, regions, *args):
            calls.append(("add", key))
            return orig_add(key, regions, *args)

        def erase(key):
            calls.append(("erase", key))
            return orig_erase(key)

        view.add_regions = add
        view.erase_regions = erase
        self.m._CLANGD_PUSH_AT[view.id()] = time.time()
        self._render(view)
        self.assertEqual(calls, [])

    def test_clangd_diagnostics_apply_is_debounced(self):
        self.settings.set("lint_engine", "clangd")
        self.m._CLANGD_DIAG_TIMERS.clear()
        self.m._CLANGD_DIAG_SEEN.clear()
        fired = []

        class _RecTimer(_FakeTimer):
            def start(self):
                fired.append(self)

        with mock.patch.object(self.m.threading, "Timer", _RecTimer):
            self.m._apply_clangd_diagnostics("file:///a.cpp", version=3)
            self.m._apply_clangd_diagnostics("file:///a.cpp", version=4)
        self.assertEqual(len(self.m._CLANGD_DIAG_TIMERS), 1)
        self.assertTrue(fired[0].cancelled)
        # 版本号去重：已应用版本不重复排队
        self.m._CLANGD_DIAG_TIMERS.clear()
        self.m._CLANGD_DIAG_SEEN["file:///a.cpp"] = [4]
        with mock.patch.object(self.m.threading, "Timer", _RecTimer):
            self.m._apply_clangd_diagnostics("file:///a.cpp", version=4)
        self.assertEqual(self.m._CLANGD_DIAG_TIMERS, {})


class InlineDiagnosticsTests(unittest.TestCase):
    """行末内联诊断消息（LAYOUT_INLINE phantom，Sublime 构建输出风格）。"""

    @classmethod
    def setUpClass(cls):
        LintPipelineTests.setUpClass()
        cls.m = LintPipelineTests.m

    @classmethod
    def tearDownClass(cls):
        LintPipelineTests.tearDownClass()

    _diag = staticmethod(LintPipelineTests._diag)

    def setUp(self):
        LintPipelineTests.setUp(self)
        self.m = self.__class__.m
        self.settings = sys.modules["sublime"].load_settings(None)

    def tearDown(self):
        self.settings._data.pop("inline_diagnostics", None)
        LintPipelineTests.tearDown(self)

    def _render_capture(self, view):
        made = []
        updated = []

        def _phantom(region, html, layout):
            item = {"region": region, "html": html, "layout": layout}
            made.append(item)
            return item

        class _PhantomSet(object):
            def __init__(self, v, name):
                pass

            def update(self, items):
                updated.extend(items)

        sub = self.m.sublime
        with mock.patch.object(self.m, "_view_by_id", return_value=view), \
                mock.patch.object(sub, "Phantom", _phantom, create=True), \
                mock.patch.object(sub, "PhantomSet", _PhantomSet, create=True), \
                mock.patch.object(sub, "LAYOUT_INLINE", 1, create=True):
            self.m._phantom_sets.pop(view.id(), None)
            self.m.render_diagnostics(view.id())
        return made, updated

    def test_inline_shows_errors_and_warnings_by_default(self):
        view = _FakeView("int main() {\n    int x = y;\n}\n")
        err = self._diag(2, 5, "expected ';'")
        warn = self._diag(2, 13, "unused variable 'x'", severity="warning")
        self.m._lint_state[view.id()] = {"compiler": [err, warn]}
        made, updated = self._render_capture(view)
        htm = " ".join(i["html"] for i in made if i["layout"] == 1)
        self.assertIn("expected &#39;;&#39;", htm)
        self.assertIn("unused variable", htm)
        end2 = view.line(view.text_point(1, 0)).b
        inline_regions = [i["region"] for i in made if i["layout"] == 1]
        self.assertTrue(any(r.begin() == end2 and r.end() == end2
                            for r in inline_regions))
        self.assertTrue(updated)

    def test_inline_errors_only_hides_warnings(self):
        view = _FakeView("int main() {\n    int x = y;\n}\n")
        err = self._diag(2, 5, "expected ';'")
        warn = self._diag(2, 13, "unused variable 'x'", severity="warning")
        self.settings.set("inline_diagnostics", "errors")
        self.m._lint_state[view.id()] = {"compiler": [err, warn]}
        made, _upd = self._render_capture(view)
        htm = " ".join(i["html"] for i in made if i["layout"] == 1)
        self.assertIn("expected", htm)
        self.assertNotIn("unused variable", htm)

    def test_inline_off_produces_no_phantom(self):
        view = _FakeView("int main() {\n    int x = y;\n}\n")
        self.settings.set("inline_diagnostics", "off")
        self.m._lint_state[view.id()] = {"compiler": [self._diag(2, 5, "boom")]}
        made, _upd = self._render_capture(view)
        self.assertEqual(made, [])

    def test_punctuation_squiggle_covers_token_run(self):
        view = _FakeView("int a = f(x);\n")
        d = self._diag(1, 10, "invalid call")
        self.m._lint_state[view.id()] = {"compiler": [d]}
        with mock.patch.object(self.m, "_view_by_id", return_value=view):
            self.m.render_diagnostics(view.id())
        regs = view.regions.get("ca_errors") or []
        self.assertTrue(regs)
        self.assertGreater(regs[0].end() - regs[0].begin(), 1)


class PrewarmScheduleTests(unittest.TestCase):
    """宿主侧后台预热的设置开关与防抖定时器。"""

    @classmethod
    def setUpClass(cls):
        LintPipelineTests.setUpClass()
        cls.m = LintPipelineTests.m

    @classmethod
    def tearDownClass(cls):
        LintPipelineTests.tearDownClass()

    def setUp(self):
        LintPipelineTests.setUp(self)
        self.m = self.__class__.m
        self.settings = sys.modules["sublime"].load_settings(None)
        self.m._prewarm_timers.clear()

    def tearDown(self):
        self.m._prewarm_timers.clear()
        self.settings._data.pop("prewarm_analysis", None)
        LintPipelineTests.tearDown(self)

    def test_disabled_setting_skips_scheduling(self):
        self.settings.set("prewarm_analysis", False)
        view = _FakeView("int main() { return 0; }\n")
        self.m._schedule_prewarm(view)
        self.assertEqual(self.m._prewarm_timers, {})

    def test_enabled_setting_schedules_and_replaces_previous(self):
        self.settings.set("prewarm_analysis", True)
        view = _FakeView("int main() { return 0; }\n")
        with mock.patch.object(self.m.threading, 'Timer', _FakeTimer):
            self.m._schedule_prewarm(view)
            self.assertEqual(len(self.m._prewarm_timers), 1)
            t1 = _FakeTimer.live[-1]
            self.m._schedule_prewarm(view)
            self.assertTrue(t1.cancelled, 'previous debounce timer cancelled')

if __name__ == "__main__":
    unittest.main()
