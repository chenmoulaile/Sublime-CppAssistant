# -*- coding: utf-8 -*-
"""Tests for tools/review.py, the long-term review gate.

These tests never run the plugin's full unittest suite: they exercise
the syntax gate, the exit-code mapping and the optional-check honesty
path on the real tree with ``--no-tests``, and on throwaway trees for
the negative cases.  Running the full gate is the maintainer's job
(``python tools/review.py``), not a test's.
"""

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import token as _token
import tokenize
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REVIEW_PY = os.path.join(ROOT, "tools", "review.py")

_spec = importlib.util.spec_from_file_location("ca_review_tool", REVIEW_PY)
review = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(review)

# Tool name that cannot exist in any environment: drives the "requested
# check is not runnable" path deterministically.
_MISSING_TOOL = "__ca_no_such_static_tool__"

_OK_TEST_SRC = (
    "import unittest\n"
    "\n"
    "\n"
    "class Ok(unittest.TestCase):\n"
    "    def test_ok(self):\n"
    "        self.assertTrue(True)\n"
)

_FAIL_TEST_SRC = (
    "import unittest\n"
    "\n"
    "\n"
    "class DeliberateFailure(unittest.TestCase):\n"
    "    def test_always_fails(self):\n"
    "        self.fail(\"intentional failure for exit-code mapping\")\n"
)


def _make_tree(files):
    """Create a temp directory tree from ``{relpath: text}``."""
    root = tempfile.mkdtemp(prefix="ca_review_tool_")
    for relpath, text in files.items():
        path = os.path.join(root, relpath)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    return root


class SyntaxGateTests(unittest.TestCase):
    def test_real_tree_is_clean(self):
        files = review.collect_py_files(ROOT)
        self.assertGreaterEqual(len(files), 25)
        self.assertIn(REVIEW_PY, files)
        self.assertEqual(review.check_syntax(ROOT, files), [])

    def test_broken_file_is_reported_with_line(self):
        root = _make_tree({"good.py": "x = 1\n", "broken.py": "def f(:\n"})
        try:
            failures = review.check_syntax(root)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        names = [os.path.basename(p) for p, _ in failures]
        self.assertEqual(names, ["broken.py"])
        self.assertIn("line 1", failures[0][1])

    def test_pycache_and_hidden_dirs_are_excluded(self):
        root = _make_tree({
            "good.py": "x = 1\n",
            "__pycache__/junk.py": "def f(:\n",
            ".git/junk.py": "def f(:\n",
        })
        try:
            files = review.collect_py_files(root)
            self.assertEqual(
                [os.path.basename(p) for p in files], ["good.py"])
            self.assertEqual(review.check_syntax(root, files), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)


class GateExitCodeTests(unittest.TestCase):
    def test_real_tree_no_tests_passes(self):
        self.assertEqual(review.main(["--no-tests"]), review.EXIT_OK)

    def test_broken_tree_fails_syntax(self):
        root = _make_tree({"broken.py": "def f(:\n"})
        try:
            rc = review.main(["--root", root, "--no-tests"])
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(rc, review.EXIT_SYNTAX)

    def test_failing_suite_fails_tests(self):
        root = _make_tree({"tests/test_fail.py": _FAIL_TEST_SRC})
        try:
            rc = review.main(["--root", root])
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(rc, review.EXIT_TESTS)

    def test_clean_tiny_suite_passes(self):
        root = _make_tree({"tests/test_ok.py": _OK_TEST_SRC})
        try:
            rc = review.main(["--root", root])
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(rc, review.EXIT_OK)

    def test_missing_optional_tool_is_not_run_and_fails(self):
        ran, code, _ = review.run_static_tool(_MISSING_TOOL, ROOT, [])
        self.assertFalse(ran)
        self.assertIsNone(code)
        rc = review.main(["--no-tests", "--check", _MISSING_TOOL])
        self.assertEqual(rc, review.EXIT_OPTIONAL)


class EntryPointTests(unittest.TestCase):
    def test_runs_from_any_working_directory(self):
        workdir = tempfile.mkdtemp(prefix="ca_review_cwd_")
        try:
            child = subprocess.Popen(
                [sys.executable, REVIEW_PY, "--no-tests"],
                cwd=workdir, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            out = child.communicate()[0]
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        self.assertEqual(
            child.returncode, review.EXIT_OK, out)
        self.assertIn("RESULT: PASS", out)

    def test_unit_test_child_output_is_captured(self):
        root = _make_tree({"tests/test_ok.py": _OK_TEST_SRC})
        try:
            code, text = review.run_unittest_suite(root, capture=True)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(code, review.EXIT_OK)
        self.assertIn("OK", text)


class HostGrammarTests(unittest.TestCase):
    """review.py must stay Python 3.3-syntax compatible.

    Two mechanisms, because neither alone is sufficient on modern
    interpreters:

    * ``ast.parse(..., feature_version=(3, 3))`` rejects async (3.5),
      variable annotations (3.6), walrus and positional-only params
      (3.8) and match (3.10) -- but f-strings are tokenised before the
      parser, so it cannot see them;
    * the token stream is therefore scanned for f-string starts
      (FSTRING_START tokens on 3.12+, or STRING tokens carrying an
      f/F prefix on older interpreters).
    """

    def test_review_py_sticks_to_python33_grammar(self):
        with tokenize.open(REVIEW_PY) as handle:
            source = handle.read()
        try:
            ast.parse(source, REVIEW_PY, "exec", feature_version=(3, 3))
        except SyntaxError as exc:
            self.fail("review.py uses non-3.3 grammar: %s (line %s)"
                      % (exc.msg, exc.lineno))
        fstring_start = getattr(_token, "FSTRING_START", None)
        hits = []
        with tokenize.open(REVIEW_PY) as handle:
            for tok in tokenize.generate_tokens(handle.readline):
                if fstring_start is not None and tok.type == fstring_start:
                    hits.append((tok.start[0], tok.string))
                elif tok.type == _token.STRING and re.match(
                        r"^[bBuUrR]{0,2}[fF]", tok.string):
                    hits.append((tok.start[0], tok.string))
        self.assertEqual(hits, [], "f-strings are not Python 3.3 syntax")


if __name__ == "__main__":
    unittest.main()
