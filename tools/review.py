"""CppAssistant long-term review gate (single maintenance entry point).

What the default run does, in order:

1. Syntax gate: every ``*.py`` under the plugin root is read in memory
   and checked with ``compile()`` plus ``ast.parse()``.  Nothing is
   imported and nothing is executed, so editor-host modules
   (``sublime``, ``sublime_plugin``) never matter in this step.
2. Full unittest suite: ``python -m unittest discover -s tests`` runs in
   a child process with the plugin root as its working directory; the
   child's output is streamed through unchanged.
3. Optional static checks (flake8 / mypy / ``--check TOOL``) run only
   when explicitly requested on the command line.  A requested tool
   that is not installed in the running interpreter is reported NOT RUN
   and fails the run -- it is never counted as a pass.

Exit codes:
  0  every requested check passed
  1  the syntax gate failed
  2  the unittest suite failed (the child's raw exit code is logged)
  3  an explicitly requested optional static check was not runnable or
     reported findings
  4  environment problem (root/tests directory missing, bad options)

Usage (works from any working directory):
  python tools/review.py                  # syntax gate + full unittest suite
  python tools/review.py --no-tests       # syntax gate only
  python tools/review.py --tests-only     # unittest suite only
  python tools/review.py --flake8         # + flake8 (optional, fails if absent)
  python tools/review.py --mypy           # + mypy (optional, fails if absent)
  # --flake8 / --mypy reuse the exact argument lists of the CI workflow
  # (.github/workflows/tests.yml), so they predict the build result.
  python tools/review.py --check NAME     # + any "python -m NAME" tool
  python tools/review.py --list           # print the files the gate checks
  python tools/review.py --root PATH      # review another tree

Only the standard library is used and the source sticks to Python 3.3
syntax (no f-strings, no annotations, no async), so this file can be
audited on old plugin hosts as well as the current interpreter.  The
grammar constraint is enforced by tests/test_review_tool.py.
"""
import argparse
import ast
import os
import subprocess
import sys
import tokenize

# tools/review.py -> plugin root (the directory holding CppAssistant.py,
# cppassistant_core/ and tests/).  Deriving it from __file__ is what makes the
# gate runnable from any working directory.
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIRNAME = "tests"

# Runtime junk that must never be treated as plugin source.
EXCLUDED_DIR_NAMES = frozenset(("__pycache__", "_fake_packages"))

EXIT_OK = 0
EXIT_SYNTAX = 1
EXIT_TESTS = 2
EXIT_OPTIONAL = 3
EXIT_ENV = 4


def _log(message):
    sys.stdout.write("[review] %s\n" % message)


def _log_err(message):
    sys.stderr.write("[review] %s\n" % message)


def _rel(root, path):
    try:
        return os.path.relpath(path, root)
    except ValueError:
        # Different drives on Windows: relpath raises; show the absolute path.
        return path


def collect_py_files(root):
    """All ``*.py`` under ``root`` in deterministic order.

    Skips ``__pycache__`` / ``_fake_packages`` and every dot-directory
    (``.git``, ``.mypy_cache``, ``.zcode``, ...).  Deterministic order
    keeps repeated runs comparable.
    """
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in EXCLUDED_DIR_NAMES and not d.startswith("."))
        for name in sorted(filenames):
            if name.endswith(".py"):
                found.append(os.path.join(dirpath, name))
    return found


def check_syntax_file(path):
    """In-memory syntax check of one file; ``None`` when clean.

    ``tokenize.open`` honours the PEP 263 coding cookie and the BOM, so
    UTF-8 sources with non-ASCII comments decode correctly.  Both
    ``compile()`` and ``ast.parse()`` run on the text only: no module is
    imported and no code executes.
    """
    try:
        with tokenize.open(path) as handle:
            source = handle.read()
    except (IOError, OSError) as exc:
        return "unreadable: %r" % (exc,)
    except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
        return "decoding: %r" % (exc,)
    try:
        compile(source, path, "exec", dont_inherit=True)
    except SyntaxError as exc:
        return "compile: %s (line %s)" % (exc.msg, exc.lineno)
    except (TypeError, ValueError) as exc:
        return "compile: %r" % (exc,)
    try:
        ast.parse(source, filename=path)
    except SyntaxError as exc:
        return "ast.parse: %s (line %s)" % (exc.msg, exc.lineno)
    return None


def check_syntax(root, files=None):
    """Return ``[(path, message), ...]`` for every file that fails."""
    if files is None:
        files = collect_py_files(root)
    failures = []
    for path in files:
        message = check_syntax_file(path)
        if message is not None:
            failures.append((path, message))
    return failures


def run_unittest_suite(root, interpreter=None, capture=False):
    """Run the full unittest suite in a child process.

    Equivalent to ``cd <root> && python -m unittest discover -s tests``,
    which is the layout the recorded test baseline used.  Any non-zero
    child exit code is normalised to EXIT_TESTS (the raw code is logged
    by the caller).  Returns ``(exit_code, output)``; ``output`` is only
    filled when ``capture`` is true, otherwise the child streams through.
    """
    exe = interpreter or sys.executable or "python"
    tests_dir = os.path.join(root, TESTS_DIRNAME)
    if not os.path.isdir(tests_dir):
        _log_err("no tests directory: %s" % tests_dir)
        return EXIT_ENV, ""
    cmd = [exe, "-m", "unittest", "discover", "-s", TESTS_DIRNAME]
    _log("unittest: %s (cwd=%s)" % (" ".join(cmd), root))
    if capture:
        child = subprocess.Popen(
            cmd, cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = child.communicate()[0]
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        code = child.returncode
        text = out or ""
    else:
        child = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL)
        code = child.wait()
        text = ""
    if code != EXIT_OK:
        code = EXIT_TESTS
    return code, text


def static_tool_available(name):
    """True when ``import name`` works in this interpreter.

    Used to tell "tool reported problems" apart from "tool is not
    runnable": the second case must surface as NOT RUN, never as a pass.
    """
    try:
        __import__(name)
    except ImportError:
        return False
    except Exception as exc:  # a broken install is equally not runnable
        _log("%s: import failed (%r); treating as not runnable" % (name, exc))
        return False
    return True


# CI parity: .github/workflows/tests.yml invokes flake8 and mypy with exactly
# these argument lists.  Reusing them here means ``--flake8`` / ``--mypy``
# report locally what the workflow will report, instead of a different
# (wider or narrower) check that can hide a red build.
CI_TOOL_ARGS = {
    "flake8": (
        (".", "--count", "--select=E9,F63,F7,F82",
         "--show-source", "--statistics"),
        (".", "--count", "--exit-zero", "--max-complexity=10",
         "--max-line-length=120", "--statistics"),
    ),
    "mypy": (
        ("--ignore-missing-imports", "--python-version", "3.10",
         "--disable-error-code=var-annotated",
         "cppassistant_core/", "CppAssistant.py"),
    ),
}


def ci_tool_args(name, root):
    """CI argument lists for ``name``, or None when they do not apply.

    They only apply when at least one of the paths the workflow passes
    exists under ``root``; a throwaway ``--root`` tree keeps the plain
    "check every collected file" behaviour.
    """
    arg_lists = CI_TOOL_ARGS.get(name)
    if arg_lists is None:
        return None
    for args in arg_lists:
        for arg in args:
            if os.path.exists(os.path.join(root, arg)):
                return arg_lists
    return None


def run_static_tool(name, root, files):
    """Run ``python -m <name> <args>`` from ``root``.

    ``args`` is the CI argument list for the known tools (see
    ``CI_TOOL_ARGS``) and ``files`` otherwise.  Returns
    ``(ran, exit_code, output)``.  ``ran`` is False when the tool module
    is not installed in the running interpreter; callers must treat that
    as NOT RUN.  Several argument lists run in order and the first
    non-zero exit code wins (flake8's second pass is ``--exit-zero``).
    """
    if not static_tool_available(name):
        return False, None, ""
    exe = sys.executable or "python"
    arg_lists = ci_tool_args(name, root) or [tuple(files)]
    exit_code = 0
    output = ""
    for args in arg_lists:
        cmd = [exe, "-m", name] + list(args)
        child = subprocess.Popen(
            cmd, cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = child.communicate()[0]
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        output += out or ""
        if child.returncode and not exit_code:
            exit_code = child.returncode
    return True, exit_code, output


def check_optional_tools(names, root, files):
    """Run the requested optional static tools; return an exit code.

    A tool that is not installed fails the run with EXIT_OPTIONAL: an
    explicitly requested check that cannot run is a failure, never a
    silent pass.
    """
    exit_code = EXIT_OK
    for name in names:
        ran, code, output = run_static_tool(name, root, files)
        if not ran:
            _log("%s: NOT RUN (module '%s' is not installed in %s)"
                 % (name, name, sys.executable or "python"))
            _log("     an explicitly requested check that cannot run "
                 "fails this gate; it is never counted as a pass")
            exit_code = EXIT_OPTIONAL
            continue
        _log("%s: exit %s" % (name, code))
        if output:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
        if code:
            exit_code = EXIT_OPTIONAL
    return exit_code


def build_parser():
    parser = argparse.ArgumentParser(
        prog="review.py",
        description="CppAssistant long-term review gate: in-memory syntax "
                    "check of every plugin .py file, then the full unittest "
                    "suite from the plugin root. flake8/mypy are optional "
                    "and only run when explicitly requested; a requested "
                    "but missing tool is NOT RUN and fails the gate.")
    parser.add_argument(
        "--root", default=None, metavar="PATH",
        help="plugin root to review (default: this plugin's root)")
    parser.add_argument(
        "--no-tests", action="store_true",
        help="skip the unittest suite (syntax gate only)")
    parser.add_argument(
        "--tests-only", action="store_true",
        help="skip the syntax gate (unittest suite only)")
    parser.add_argument(
        "--flake8", action="store_true",
        help="also run flake8 over the sources (optional check)")
    parser.add_argument(
        "--mypy", action="store_true",
        help="also run mypy over the sources (optional check)")
    parser.add_argument(
        "--check", action="append", default=None, metavar="TOOL",
        help="also run 'python -m TOOL' over the sources (repeatable)")
    parser.add_argument(
        "--list", action="store_true",
        help="print every file the syntax gate would check, then exit")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.no_tests and args.tests_only:
        _log_err("--no-tests and --tests-only are mutually exclusive")
        return EXIT_ENV

    root = os.path.abspath(args.root) if args.root else PLUGIN_ROOT
    if not os.path.isdir(root):
        _log_err("plugin root not found: %s" % root)
        return EXIT_ENV

    tools = list(args.check) if args.check else []
    if args.flake8 and "flake8" not in tools:
        tools.append("flake8")
    if args.mypy and "mypy" not in tools:
        tools.append("mypy")

    files = collect_py_files(root)

    if args.list:
        for path in files:
            sys.stdout.write("%s\n" % _rel(root, path))
        _log("%d file(s) under %s" % (len(files), root))
        return EXIT_OK

    syntax_failed = False
    tests_rc = None

    if not args.tests_only:
        _log("syntax gate: %d file(s) under %s" % (len(files), root))
        failures = check_syntax(root, files)
        for path, message in failures:
            sys.stdout.write("[review] SYNTAX FAIL %s\n         %s\n"
                             % (_rel(root, path), message))
        if failures:
            _log("syntax gate: FAIL (%d of %d file(s))"
                 % (len(failures), len(files)))
            syntax_failed = True
        else:
            _log("syntax gate: OK (%d file(s))" % len(files))

    if not args.no_tests:
        tests_rc, _ = run_unittest_suite(root)
        if tests_rc == EXIT_OK:
            _log("unittest: OK (exit 0)")
        else:
            _log("unittest: FAIL (mapped exit %s)" % tests_rc)

    if tools:
        optional_rc = check_optional_tools(tools, root, files)
        if optional_rc != EXIT_OK:
            _log("optional static checks: FAIL (exit %s)" % optional_rc)
        else:
            _log("optional static checks: OK")
    else:
        optional_rc = EXIT_OK
        _log("optional static checks (flake8/mypy): not requested, not run")

    if syntax_failed:
        exit_code = EXIT_SYNTAX
    elif tests_rc is not None and tests_rc != EXIT_OK:
        exit_code = tests_rc
    elif optional_rc != EXIT_OK:
        exit_code = EXIT_OPTIONAL
    else:
        exit_code = EXIT_OK

    _log("RESULT: %s (exit %s)"
         % ("PASS" if exit_code == EXIT_OK else "FAIL", exit_code))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
