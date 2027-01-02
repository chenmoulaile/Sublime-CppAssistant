# -*- coding: utf-8 -*-
"""SemanticEngine: optional libclang C API bindings for CppAssistant.

This is the "phase two" advanced engine described in the project blueprint.
It talks to the installed ``libclang`` shared library through ctypes; it does
not need the ``clangd`` executable, a compiler driver, or any third-party
Python package.

The module is deliberately self-contained and tolerant:

* :func:`find_libclang` looks in common install locations, the plugin's
  ``libs`` directory, ``LIBCLANG_PATH`` and the configured path.
* :class:`SemanticEngine` parses an unsaved buffer, returns diagnostics,
  code-completion items and go-to-definition locations.
* Every entry point raises :class:`SemanticError` on failure; callers should
  fall back to FastEngine instead of crashing the plugin.

The source keeps Python 3.3 compatible syntax because older Sublime Text 4
builds embed Python 3.3.
"""

import ctypes
import ctypes.util
import glob
import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time

try:
    from ctypes import wintypes
except Exception:  # pragma: no cover - non-Windows
    wintypes = None  # type: ignore


# ---------------------------------------------------------------------------
# ctypes structures (clang-c/Index.h)
# ---------------------------------------------------------------------------

class CXString(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p),
                ("private_flags", ctypes.c_uint)]


class CXSourceLocation(ctypes.Structure):
    _fields_ = [("ptr_data", ctypes.c_void_p * 2),
                ("int_data", ctypes.c_uint)]


class CXSourceRange(ctypes.Structure):
    _fields_ = [("ptr_data", ctypes.c_void_p * 2),
                ("begin_int_data", ctypes.c_uint),
                ("end_int_data", ctypes.c_uint)]


class CXCursor(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int),
                ("xdata", ctypes.c_int),
                ("data", ctypes.c_void_p * 3)]


class CXType(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int),
                ("data", ctypes.c_void_p * 2)]


class CXUnsavedFile(ctypes.Structure):
    _fields_ = [("Filename", ctypes.c_char_p),
                ("Contents", ctypes.c_char_p),
                # The C API declares `unsigned long` (4 bytes on Windows,
                # 8 on LP64 Unix); c_ulonglong happened to work on 64-bit
                # little-endian but is not the declared type.
                ("Length", ctypes.c_ulong)]


class CXCompletionResult(ctypes.Structure):
    _fields_ = [("CursorKind", ctypes.c_int),
                ("CompletionString", ctypes.c_void_p)]


class CXCodeCompleteResults(ctypes.Structure):
    _fields_ = [("Results", ctypes.POINTER(CXCompletionResult)),
                ("NumResults", ctypes.c_uint)]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CXDiagnostic_Ignored = 0
CXDiagnostic_Note = 1
CXDiagnostic_Warning = 2
CXDiagnostic_Error = 3
CXDiagnostic_Fatal = 4

CXTranslationUnit_DetailedPreprocessingRecord = 0x01
CXTranslationUnit_PrecompiledPreamble = 0x04
CXTranslationUnit_CacheCompletionResults = 0x08
CXTranslationUnit_IncludeBriefCommentsInCodeCompletion = 0x80
CXTranslationUnit_CreatePreambleOnFirstParse = 0x100
CXTranslationUnit_KeepGoing = 0x200
CXTranslationUnit_SingleFileParse = 0x400

CXCodeComplete_IncludeMacros = 0x01
CXCodeComplete_IncludeCodePatterns = 0x02
CXCodeComplete_IncludeBriefComments = 0x04

CXCompletionChunk_Optional = 0
CXCompletionChunk_TypedText = 1
CXCompletionChunk_Text = 2
CXCompletionChunk_Placeholder = 3
CXCompletionChunk_Informative = 4
CXCompletionChunk_CurrentParameter = 5
CXCompletionChunk_LeftParen = 6
CXCompletionChunk_RightParen = 7
CXCompletionChunk_LeftBracket = 8
CXCompletionChunk_RightBracket = 9
CXCompletionChunk_LeftBrace = 10
CXCompletionChunk_RightBrace = 11
CXCompletionChunk_LeftAngle = 12
CXCompletionChunk_RightAngle = 13
CXCompletionChunk_Comma = 14
CXCompletionChunk_ResultType = 15
CXCompletionChunk_Colon = 16
CXCompletionChunk_Semicolon = 17
CXCompletionChunk_Equal = 18
CXCompletionChunk_HorizontalSpace = 19
CXCompletionChunk_VerticalSpace = 20

CXAvailability_Available = 0
CXAvailability_Deprecated = 1
CXAvailability_NotAvailable = 2
CXAvailability_NotAccessible = 3

# CXCursorKind values used by completion/definition mapping.
_CURSOR_KIND_LABELS = {
    2: ("t", u"类型", "type"),
    3: ("t", u"类型", "type"),
    4: ("t", u"类型", "type"),
    5: ("t", u"枚举", "enum"),
    6: ("v", u"成员变量", "member"),
    7: ("c", u"枚举值", "enumerator"),
    8: ("f", u"函数", "function"),
    9: ("v", u"变量", "variable"),
    10: ("v", u"参数", "parameter"),
    20: ("t", u"类型别名", "type alias"),
    21: ("m", u"成员函数", "method"),
    22: ("u", u"命名空间", "namespace"),
    24: ("m", u"构造函数", "constructor"),
    25: ("m", u"析构函数", "destructor"),
    26: ("m", u"转换函数", "conversion"),
    27: ("t", u"模板参数", "template parameter"),
    30: ("f", u"函数模板", "function template"),
    31: ("t", u"类模板", "class template"),
    36: ("t", u"类型别名", "type alias"),
    70: ("u", u"符号", "symbol"),
    72: ("k", u"关键字", "keyword"),
    501: ("u", u"宏", "macro"),
    502: ("u", u"宏展开", "macro expansion"),
}

_DEFINITION_KIND = {
    "f": "function",
    "m": "method",
    "v": "variable",
    "t": "type",
    "c": "enumerator",
    "u": "symbol",
}


class SemanticError(Exception):
    """Raised when libclang is missing, cannot be loaded, or fails to parse."""


# A PCH directory untouched for this long may be swept.  The PCH cache is
# shared by every Sublime window, so age (not "not mine") decides.
_PCH_MAX_AGE = 3 * 24 * 3600.0


def _char_column(text, line, byte_col):
    """Convert libclang's 1-based UTF-8 byte column to a character column.

    libclang reports byte offsets, while Sublime's ``text_point`` counts
    characters; non-ASCII text earlier on the line otherwise shifts every
    underline and F12 target to the right.
    """
    if byte_col <= 1 or not text:
        return max(byte_col, 1)
    start = 0
    for _ in range(max(int(line or 1) - 1, 0)):
        nl = text.find("\n", start)
        if nl < 0:
            return byte_col
        start = nl + 1
    nl = text.find("\n", start)
    end = nl if nl >= 0 else len(text)
    prefix = text[start:end].encode("utf-8")[:max(byte_col - 1, 0)]
    return len(prefix.decode("utf-8", "replace")) + 1


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _plugin_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _library_names():
    if os.name == "nt":
        return ["libclang.dll", "clang.dll"]
    if platform.system() == "Darwin":
        return ["libclang.dylib"]
    return ["libclang.so", "libclang.so.1"]


def _add_dir(out, path):
    if not path:
        return
    for name in _library_names():
        out.append(os.path.join(path, name))


def _add_glob(out, pattern):
    try:
        # Newest LLVM first: a plain reverse string sort puts llvm-9 before
        # llvm-18, and find_libclang returns the first loadable candidate.
        out.extend(sorted(glob.glob(pattern), key=_version_key,
                          reverse=True))
    except Exception:
        pass


def _version_key(path):
    """Natural sort key for clang resource directories (18 < 21)."""
    parts = []
    for piece in re.split(r"(\d+)", path):
        if piece.isdigit():
            parts.append((1, int(piece)))
        elif piece:
            parts.append((0, piece.lower()))
    return parts


def find_resource_dir(libclang_path):
    """Return clang's resource directory (the one containing ``include/``).

    libclang locates its builtin headers relative to the *executable* that
    loaded it.  When embedded in Sublime Text that executable is Sublime
    itself, so ``<bits/stdc++.h>`` fails with ``'mm_malloc.h' file not
    found`` and ``'float.h' file not found``.  Passing ``-resource-dir``
    explicitly makes parsing independent of the host executable.
    """
    if not libclang_path:
        return None
    env = os.environ.get("CLANG_RESOURCE_DIR")
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    lib_dir = os.path.dirname(os.path.abspath(libclang_path))
    roots = [
        os.path.join(lib_dir, "clang"),
        os.path.join(lib_dir, "..", "lib", "clang"),
        os.path.join(lib_dir, "..", "lib64", "clang"),
        os.path.join(lib_dir, "..", "..", "lib", "clang"),
    ]
    found = []
    for root in roots:
        try:
            for name in os.listdir(root):
                path = os.path.join(root, name)
                inc = os.path.join(path, "include")
                if os.path.isdir(inc) and (
                        os.path.isfile(os.path.join(inc, "stddef.h")) or
                        os.path.isfile(os.path.join(
                            inc, "__stddef_max_align_t.h"))):
                    found.append(os.path.abspath(path))
        except OSError:
            continue
    if not found:
        return None
    found.sort(key=_version_key)
    return found[-1]


def find_libclang(configured=None):
    """Return a loadable libclang path, or ``None``.

    Search order: explicit setting, ``LIBCLANG_PATH``, the plugin's ``libs``
    directory, the directory containing clangd/clang, ``ctypes.util`` and
    common LLVM/MSYS2/Xcode/Homebrew locations.
    """
    out = []
    if configured:
        configured = os.path.expanduser(os.path.expandvars(configured))
        if os.path.isdir(configured):
            _add_dir(out, configured)
        elif os.path.isabs(configured) and not os.path.isfile(configured):
            # An explicit absolute path that does not exist should fail
            # instead of silently loading a different libclang.
            return None
        else:
            out.append(configured)

    env = os.environ.get("LIBCLANG_PATH")
    if env:
        env = os.path.expanduser(os.path.expandvars(env))
        if os.path.isdir(env):
            _add_dir(out, env)
        else:
            out.append(env)

    _add_dir(out, os.path.join(_plugin_root(), "libs"))

    for exe in ("clangd", "clang", "clang++"):
        found = shutil.which(exe)
        if found:
            _add_dir(out, os.path.dirname(os.path.abspath(found)))

    try:
        found = ctypes.util.find_library("clang")
        if found:
            out.append(found)
    except Exception:
        pass

    system = platform.system()
    if os.name == "nt":
        for root in (os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("ProgramW6432")):
            if root:
                _add_dir(out, os.path.join(root, "LLVM", "bin"))
        for root in (r"C:\msys64", r"D:\msys64", r"C:\MSYS2",
                     r"D:\MSYS2"):
            for env_name in ("mingw64", "clang64", "ucrt64"):
                _add_dir(out, os.path.join(root, env_name, "bin"))
    elif system == "Darwin":
        out.append("/Library/Developer/CommandLineTools/usr/lib/"
                   "libclang.dylib")
        out.append("/Applications/Xcode.app/Contents/Developer/"
                   "Toolchains/XcodeDefault.xctoolchain/usr/lib/"
                   "libclang.dylib")
        _add_glob(out, "/opt/homebrew/opt/llvm/lib/libclang*.dylib")
        _add_glob(out, "/usr/local/opt/llvm/lib/libclang*.dylib")
    else:
        _add_glob(out, "/usr/lib/llvm-*/lib/libclang.so*")
        _add_glob(out, "/usr/lib/*/libclang-*.so*")
        _add_glob(out, "/usr/lib/libclang.so*")
        _add_glob(out, "/usr/local/lib/libclang.so*")

    seen = set()
    for path in out:
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path) or (
                not os.path.isabs(path) and not os.path.exists(path)):
            # Try to load it - a stale or wrong-architecture libclang in
            # libs/ must not shadow a working LLVM install further down the
            # list, and find_library may return a loader-resolvable soname.
            try:
                loader = ctypes.WinDLL if os.name == "nt" else ctypes.CDLL
                loader(path)
                return path
            except OSError:
                continue
    return None


def clang_version(path=None):
    """Return the libclang version string, or ``None`` when unavailable."""
    try:
        lib = _load_library(path or find_libclang())
        return _version_of(lib)
    except Exception:
        return None


def find_clangpp(configured=None, libclang_path=None):
    """Return a clang++ driver compatible with libclang, or ``None``.

    The driver is only needed for optional PCH precompilation; the semantic
    engine itself talks to libclang directly.
    """
    out = []
    if configured:
        configured = os.path.expanduser(os.path.expandvars(configured))
        if os.path.isdir(configured):
            for name in ("clang++.exe", "clang++", "clang.exe", "clang"):
                out.append(os.path.join(configured, name))
        else:
            out.append(configured)
    if libclang_path:
        d = os.path.dirname(os.path.abspath(libclang_path))
        for name in ("clang++.exe", "clang++", "clang.exe", "clang"):
            out.append(os.path.join(d, name))
        for sub in ("bin", os.path.join("..", "bin")):
            for name in ("clang++.exe", "clang++", "clang.exe", "clang"):
                out.append(os.path.join(d, sub, name))
    for name in ("clang++", "clang"):
        found = shutil.which(name)
        if found:
            out.append(found)
    seen = set()
    for path in out:
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return os.path.abspath(path)
    return None


def _version_tuple(text):
    if not text:
        return None
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)),
            int(match.group(3) or 0))


def _clangpp_version(path):
    proc = None
    try:
        creationflags = 0x08000000 if os.name == "nt" else 0
        startupinfo = _hidden_startupinfo()
        proc = subprocess.Popen(
            [path, "--version"], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=creationflags, startupinfo=startupinfo)
        out, _ = proc.communicate(timeout=15)
        return _version_tuple(out.decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        # Without this the driver keeps running (and holding its pipes)
        # after the timeout is swallowed by the generic handler below.
        if proc is not None:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
        return None
    except Exception:
        return None


def _hidden_startupinfo():
    if os.name != "nt":
        return None
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        return si
    except Exception:
        return None


def _has_universal_header(text):
    return bool(re.search(
        r"^\s*#\s*include\s*[<\"](?:bits/)?stdc\+\+\.h[>\"]",
        text or "", re.MULTILINE))


def _load_library(path):
    if not path:
        raise SemanticError("libclang not found")
    loader = ctypes.WinDLL if os.name == "nt" else ctypes.CDLL
    try:
        return loader(path)
    except OSError as e:
        raise SemanticError("cannot load libclang at %s: %s" % (path, e))


def _version_of(lib):
    try:
        lib.clang_getClangVersion.restype = CXString
        lib.clang_getClangVersion.argtypes = []
        lib.clang_getCString.restype = ctypes.c_char_p
        lib.clang_getCString.argtypes = [CXString]
        lib.clang_disposeString.argtypes = [CXString]
        value = lib.clang_getClangVersion()
        try:
            raw = lib.clang_getCString(value)
            return raw.decode("utf-8", "replace") if raw else u""
        finally:
            # The CXString owns heap memory: dispose it even when the
            # conversion above raises.
            lib.clang_disposeString(value)
    except Exception:
        return u""


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class SemanticEngine(object):
    """A small, thread-safe wrapper around the libclang C API."""

    def __init__(self, libclang_path=None, cache_limit=4,
                 resource_dir=None, args=None, clang_path=None,
                 enable_pch=True, pch_dir=None):
        self.path = find_libclang(libclang_path)
        if not self.path:
            raise SemanticError("libclang not found")
        self.lib = _load_library(self.path)
        self._bind()
        self.resource_dir = (os.path.abspath(os.path.expanduser(resource_dir))
                             if resource_dir else
                             find_resource_dir(self.path))
        self.base_args = [str(a) for a in (args or [])]
        self.cache_limit = max(1, int(cache_limit))
        self._cache = {}
        self._order = []
        self._lock = threading.RLock()
        self._index = self.clang_createIndex(0, 0)
        if not self._index:
            raise SemanticError("clang_createIndex failed")
        self.version = _version_of(self.lib)
        self.clang_path = find_clangpp(clang_path, self.path)
        self.enable_pch = bool(enable_pch) and self.clang_path is not None
        self.pch_dir = pch_dir or os.path.join(
            tempfile.gettempdir(), "CppAssistant", "semantic_pch")
        self._pch_lock = threading.Lock()
        self._pch_building = set()
        self._pch_disabled = set()
        self._pch_errors = {}
        # 最近一次成功构建的 PCH sig：周期清扫以此为准保留在用目录。
        self._pch_active_sig = None
        # PCH 目录 mtime 刷新节流：sig -> 上次 touch 时刻。
        self._pch_touched = {}
        # PCH 构建失败的指数退避：sig -> 连败次数 / 下次允许尝试的时刻。
        self._pch_fail_streak = {}
        self._pch_retry_after = {}
        if self.enable_pch and not self._clangpp_matches():
            self.enable_pch = False
        # Initial PCH sweep to clean up old/failed builds
        if self.enable_pch:
            self._sweep_pch(None)
        self.stats = {
            "parses": 0,
            "reparses": 0,
            "completions": 0,
            "definitions": 0,
            "diagnostics": 0,
            "last_ms": 0.0,
            "pch_builds": 0,
            "pch_hits": 0,
            "pch_misses": 0,
        }

    def _clangpp_matches(self):
        """Only use a driver whose major.minor matches libclang."""
        ours = _version_tuple(self.version)
        theirs = _clangpp_version(self.clang_path) if self.clang_path else None
        if ours is None or theirs is None:
            # A driver whose version cannot be determined is not known to
            # match: enabling PCH would spawn failing builds forever.
            return False
        return ours[:2] == theirs[:2]

    # -- binding -----------------------------------------------------------

    def _bind(self):
        lib = self.lib

        def fn(name, restype, argtypes):
            try:
                func = getattr(lib, name)
            except AttributeError:
                raise SemanticError("libclang is missing %s" % name)
            func.restype = restype
            func.argtypes = argtypes
            return func

        P = ctypes.POINTER
        c = ctypes
        void_p = c.c_void_p
        char_p = c.c_char_p
        uint = c.c_uint
        int_ = c.c_int

        self.clang_createIndex = fn(
            "clang_createIndex", void_p, [int_, int_])
        self.clang_disposeIndex = fn(
            "clang_disposeIndex", None, [void_p])
        self.clang_parseTranslationUnit2 = fn(
            "clang_parseTranslationUnit2", int_,
            [void_p, char_p, P(char_p), int_, P(CXUnsavedFile), uint,
             uint, P(void_p)])
        self.clang_reparseTranslationUnit = fn(
            "clang_reparseTranslationUnit", int_,
            [void_p, uint, P(CXUnsavedFile), uint])
        self.clang_disposeTranslationUnit = fn(
            "clang_disposeTranslationUnit", None, [void_p])
        self.clang_getTranslationUnitCursor = fn(
            "clang_getTranslationUnitCursor", CXCursor, [void_p])

        self.clang_getNumDiagnostics = fn(
            "clang_getNumDiagnostics", uint, [void_p])
        self.clang_getDiagnostic = fn(
            "clang_getDiagnostic", void_p, [void_p, uint])
        self.clang_disposeDiagnostic = fn(
            "clang_disposeDiagnostic", None, [void_p])
        self.clang_getDiagnosticSeverity = fn(
            "clang_getDiagnosticSeverity", int_, [void_p])
        self.clang_getDiagnosticSpelling = fn(
            "clang_getDiagnosticSpelling", CXString, [void_p])
        self.clang_formatDiagnostic = fn(
            "clang_formatDiagnostic", CXString, [void_p, uint])
        self.clang_getDiagnosticLocation = fn(
            "clang_getDiagnosticLocation", CXSourceLocation, [void_p])

        self.clang_getExpansionLocation = fn(
            "clang_getExpansionLocation", None,
            [CXSourceLocation, P(void_p), P(uint), P(uint), P(uint)])
        self.clang_getSpellingLocation = fn(
            "clang_getSpellingLocation", None,
            [CXSourceLocation, P(void_p), P(uint), P(uint), P(uint)])
        self.clang_getFileLocation = fn(
            "clang_getFileLocation", None,
            [CXSourceLocation, P(void_p), P(uint), P(uint), P(uint)])
        self.clang_getFileName = fn(
            "clang_getFileName", CXString, [void_p])
        self.clang_Location_isFromMainFile = fn(
            "clang_Location_isFromMainFile", int_, [CXSourceLocation])
        self.clang_getFile = fn(
            "clang_getFile", void_p, [void_p, char_p])
        self.clang_getLocationForOffset = fn(
            "clang_getLocationForOffset", CXSourceLocation,
            [void_p, void_p, uint])
        self.clang_getCursor = fn(
            "clang_getCursor", CXCursor, [void_p, CXSourceLocation])

        self.clang_getCursorKind = fn(
            "clang_getCursorKind", int_, [CXCursor])
        self.clang_getCursorKindSpelling = fn(
            "clang_getCursorKindSpelling", CXString, [int_])
        self.clang_getCursorSpelling = fn(
            "clang_getCursorSpelling", CXString, [CXCursor])
        self.clang_getCursorDisplayName = fn(
            "clang_getCursorDisplayName", CXString, [CXCursor])
        self.clang_getCursorLocation = fn(
            "clang_getCursorLocation", CXSourceLocation, [CXCursor])
        self.clang_getCursorExtent = fn(
            "clang_getCursorExtent", CXSourceRange, [CXCursor])
        self.clang_getCursorType = fn(
            "clang_getCursorType", CXType, [CXCursor])
        self.clang_getTypeSpelling = fn(
            "clang_getTypeSpelling", CXString, [CXType])
        self.clang_getCursorReferenced = fn(
            "clang_getCursorReferenced", CXCursor, [CXCursor])
        self.clang_getCursorDefinition = fn(
            "clang_getCursorDefinition", CXCursor, [CXCursor])
        self.clang_isCursorDefinition = fn(
            "clang_isCursorDefinition", uint, [CXCursor])
        self.clang_isDeclaration = fn(
            "clang_isDeclaration", uint, [int_])
        self.clang_getCursorSemanticParent = fn(
            "clang_getCursorSemanticParent", CXCursor, [CXCursor])
        self.clang_getCursorUSR = fn(
            "clang_getCursorUSR", CXString, [CXCursor])
        self.clang_Cursor_isNull = fn(
            "clang_Cursor_isNull", int_, [CXCursor])
        self.clang_equalCursors = fn(
            "clang_equalCursors", uint, [CXCursor, CXCursor])

        self.clang_codeCompleteAt = fn(
            "clang_codeCompleteAt", P(CXCodeCompleteResults),
            [void_p, char_p, uint, uint, P(CXUnsavedFile), uint, uint])
        self.clang_disposeCodeCompleteResults = fn(
            "clang_disposeCodeCompleteResults", None,
            [P(CXCodeCompleteResults)])
        self.clang_codeCompleteGetNumDiagnostics = fn(
            "clang_codeCompleteGetNumDiagnostics", uint,
            [P(CXCodeCompleteResults)])
        self.clang_codeCompleteGetDiagnostic = fn(
            "clang_codeCompleteGetDiagnostic", void_p,
            [P(CXCodeCompleteResults), uint])
        self.clang_getNumCompletionChunks = fn(
            "clang_getNumCompletionChunks", uint, [void_p])
        self.clang_getCompletionChunkText = fn(
            "clang_getCompletionChunkText", CXString, [void_p, uint])
        self.clang_getCompletionChunkKind = fn(
            "clang_getCompletionChunkKind", int_, [void_p, uint])
        self.clang_getCompletionChunkCompletionString = fn(
            "clang_getCompletionChunkCompletionString", void_p,
            [void_p, uint])
        self.clang_getCompletionNumAnnotations = fn(
            "clang_getCompletionNumAnnotations", uint, [void_p])
        self.clang_getCompletionAnnotation = fn(
            "clang_getCompletionAnnotation", CXString, [void_p, uint])
        self.clang_getCompletionBriefComment = fn(
            "clang_getCompletionBriefComment", CXString, [void_p])
        self.clang_getCompletionPriority = fn(
            "clang_getCompletionPriority", uint, [void_p])
        self.clang_getCompletionAvailability = fn(
            "clang_getCompletionAvailability", int_, [void_p])
        self.clang_getCompletionParent = fn(
            "clang_getCompletionParent", CXString,
            [void_p, P(int_)])
        self.clang_getCString = fn(
            "clang_getCString", char_p, [CXString])
        self.clang_disposeString = fn(
            "clang_disposeString", None, [CXString])
        self.clang_getClangVersion = fn(
            "clang_getClangVersion", CXString, [])

    # -- helpers -----------------------------------------------------------

    def _cxstring(self, value):
        try:
            raw = self.lib.clang_getCString(value)
            if raw:
                return raw.decode("utf-8", "replace")
            return u""
        except Exception:
            return u""
        finally:
            try:
                self.lib.clang_disposeString(value)
            except Exception:
                pass

    def _location(self, location, spelling=False):
        file_ptr = ctypes.c_void_p()
        line = ctypes.c_uint()
        col = ctypes.c_uint()
        offset = ctypes.c_uint()
        func = (self.clang_getSpellingLocation if spelling
                else self.clang_getExpansionLocation)
        func(location, ctypes.byref(file_ptr), ctypes.byref(line),
             ctypes.byref(col), ctypes.byref(offset))
        fname = u""
        if file_ptr:
            fname = self._cxstring(self.clang_getFileName(file_ptr))
        return {
            "file": fname,
            "line": int(line.value),
            "col": int(col.value),
            "offset": int(offset.value),
        }

    def _line_col(self, text, offset):
        offset = max(0, min(offset, len(text)))
        line_start = text.rfind("\n", 0, offset) + 1
        line = text.count("\n", 0, offset) + 1
        # libclang expects a byte column for UTF-8 source.
        col = len(text[line_start:offset].encode("utf-8")) + 1
        return line, col

    def _filename(self, filename):
        if not filename:
            return os.path.join(tempfile.gettempdir(),
                                "cppassistant_unsaved.cpp")
        return os.path.abspath(filename)

    def _unsaved(self, filename, text):
        fname = filename.encode("utf-8")
        contents = text.encode("utf-8")
        value = CXUnsavedFile(fname, contents, len(contents))
        return fname, contents, value

    def _cache_key(self, filename, args, cache_key):
        return (cache_key, os.path.normcase(filename), tuple(args))

    def _normalize_args(self, args):
        """Merge engine defaults and inject the discovered resource dir."""
        merged = list(self.base_args)
        merged.extend(str(a) for a in (args or []))
        if self.resource_dir and not any(
                a.startswith("-resource-dir") or
                a.startswith("--resource-dir") for a in merged):
            merged.append("-resource-dir=" + self.resource_dir)
        return merged

    _C_LIKE_EXTS = (".h", ".c")

    def _language_args(self, filename, args):
        """Keep libclang in C++ mode for .h/.c files when -std=c++ is set.

        libclang picks the language from the extension: ``.h`` is a C header
        and ``.c`` is C, so combining them with a C++ ``-std=`` flag is a
        fatal driver error and every parse fails.  The plugin only ever
        hosts C/C++ buffers, so stay in C++ mode unless the user passed an
        explicit ``-x``.
        """
        if any(a == "-x" or a.startswith("-x") for a in args):
            return args
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in self._C_LIKE_EXTS:
            return args
        if not any(a.startswith("-std=") and "++" in a for a in args):
            return args
        return list(args) + ["-x", "c++"]

    # -- PCH acceleration --------------------------------------------------

    def _pch_signature(self, args):
        payload = "\0".join([
            os.path.normcase(self.path),
            self.version or "",
            os.path.normcase(self.clang_path or ""),
            self.resource_dir or "",
            "\0".join(args),
            "bits/stdc++.h",
        ])
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]

    def _pch_paths(self, sig):
        d = os.path.join(self.pch_dir, sig)
        return d, os.path.join(d, "ca_semantic_pch.h"), \
            os.path.join(d, "ca_semantic_pch.pch")

    def _pch_ready(self, sig):
        _, _, pch = self._pch_paths(sig)
        try:
            return os.path.isfile(pch) and os.path.getsize(pch) > 0
        except OSError:
            return False

    def _strip_pch(self, args):
        out = []
        i = 0
        while i < len(args):
            value = args[i]
            if value == "-include-pch":
                i += 2
                continue
            if value.startswith("-include-pch="):
                i += 1
                continue
            out.append(value)
            i += 1
        return out

    def _note_pch_failure(self, sig, message):
        """记录构建失败并按连败次数指数退避（30s 起步、封顶 600s）。

        没有退避时，0.1s 一次的补全 debounce 会在每次 miss 上反复
        spawn 必败的 clang++。
        """
        self._pch_errors[sig] = message
        streak = self._pch_fail_streak.get(sig, 0) + 1
        self._pch_fail_streak[sig] = streak
        self._pch_retry_after[sig] = time.time() + min(
            30 * (2 ** min(streak - 1, 5)), 600)

    def _build_pch(self, args, sig):
        d, hdr, pch = self._pch_paths(sig)
        tmp = pch + ".tmp"
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
            with open(hdr, "w", encoding="utf-8") as f:
                f.write(u"#include <bits/stdc++.h>\n")
            cmd = [self.clang_path]
            clean = self._strip_pch(args)
            i = 0
            while i < len(clean):
                value = clean[i]
                if value in ("-o", "-c", "-S", "-E", "-fsyntax-only",
                             "-x"):
                    if value in ("-o", "-x"):
                        i += 2
                    else:
                        i += 1
                    continue
                if value in ("-M", "-MM", "-MD", "-MMD", "-MP", "-MG"):
                    # Dependency-generation flags would make clang++ write
                    # .d files next to the PCH (or to the wrong place).
                    i += 1
                    continue
                if value in ("-MF", "-MT", "-MQ"):
                    i += 2
                    continue
                cmd.append(value)
                i += 1
            cmd += ["-x", "c++-header", hdr, "-o", tmp]
            creationflags = 0x08000000 if os.name == "nt" else 0
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, creationflags=creationflags,
                startupinfo=_hidden_startupinfo())
            try:
                _, err = proc.communicate(timeout=180)
            except subprocess.TimeoutExpired:
                # 超时不杀会留下孤儿 clang++，还可能与下一次构建并发
                # 写同一个 .tmp；杀掉并回收后再走失败记录。
                proc.kill()
                try:
                    proc.communicate(timeout=10)
                except Exception:
                    pass
                raise Exception("PCH build timed out after 180s")
            if proc.returncode == 0 and os.path.isfile(tmp):
                os.replace(tmp, pch)
                self.stats["pch_builds"] += 1
                self._pch_active_sig = sig
                self._pch_fail_streak.pop(sig, None)
                self._pch_retry_after.pop(sig, None)
                # A successful rebuild makes an earlier "incompatible PCH"
                # verdict obsolete.
                self._pch_disabled.discard(sig)
                self._pch_errors.pop(sig, None)
                self._sweep_pch(sig)
            else:
                self._note_pch_failure(
                    sig, (err or b"").decode("utf-8", "replace")[-400:])
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        except Exception as e:
            self._note_pch_failure(sig, str(e))
            try:
                os.remove(tmp)
            except OSError:
                pass
        finally:
            with self._pch_lock:
                self._pch_building.discard(sig)

    def _sweep_pch(self, keep_sig):
        """Delete only stale PCH directories.

        The directory is shared by every Sublime window (one process per
        window), so deleting everything except the current signature would
        destroy another instance's valid PCH.  Only incomplete builds (no
        ``.pch``) and directories untouched for ``_PCH_MAX_AGE`` are
        removed; recent use refreshes the mtime (see ``_touch_pch``).
        """
        try:
            # Snapshot under the lock: a sig added right after an unlocked
            # snapshot could have its directory deleted mid-build.
            with self._pch_lock:
                building = set(self._pch_building)
            now = time.time()
            for name in os.listdir(self.pch_dir):
                if name == keep_sig or name in building:
                    continue
                path = os.path.join(self.pch_dir, name)
                if not os.path.isdir(path):
                    continue
                pch = self._pch_paths(name)[2]
                has_pch = os.path.isfile(pch)
                try:
                    stamp = os.path.getmtime(pch if has_pch else path)
                except OSError:
                    continue
                if has_pch and now - stamp < _PCH_MAX_AGE:
                    continue
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    def _touch_pch(self, sig):
        """Refresh a PCH directory's mtime so other windows do not sweep it.

        Throttled: a completion-time syscall on every hit is not worth it.
        """
        now = time.time()
        if now - self._pch_touched.get(sig, 0.0) < 600.0:
            return
        self._pch_touched[sig] = now
        try:
            os.utime(self._pch_paths(sig)[2], None)
        except OSError:
            pass

    def _ensure_pch(self, args, sig):
        if not self.enable_pch or sig in self._pch_disabled:
            return
        if self._pch_ready(sig):
            return
        if time.time() < self._pch_retry_after.get(sig, 0):
            return      # 上次构建刚失败：退避窗口内不再 spawn clang++
        with self._pch_lock:
            if sig in self._pch_building:
                return
            self._pch_building.add(sig)
        th = threading.Thread(target=self._build_pch, args=(args, sig))
        th.daemon = True
        try:
            th.start()
        except Exception as e:
            # Thread creation failed: without the discard the signature
            # would stay "building" forever and PCH would never be retried.
            with self._pch_lock:
                self._pch_building.discard(sig)
            self._note_pch_failure(sig, str(e))

    def _effective_args(self, text, args):
        """Add the precompiled universal header when it is useful/ready."""
        merged = self._normalize_args(args)
        if not self.enable_pch or not _has_universal_header(text):
            return merged
        sig = self._pch_signature(merged)
        if sig in self._pch_disabled:
            if time.time() < self._pch_retry_after.get(sig, 0):
                return merged
            # Backoff expired: allow a rebuild attempt with the fresh PCH.
            self._pch_disabled.discard(sig)
        if self._pch_ready(sig):
            self.stats["pch_hits"] += 1
            self._touch_pch(sig)
            return merged + ["-include-pch", self._pch_paths(sig)[2]]
        self.stats["pch_misses"] += 1
        self._ensure_pch(merged, sig)
        return merged

    def pch_status(self):
        """Return a small dictionary for the host's engine-status panel."""
        with self._pch_lock:
            errors = list(self._pch_errors.values())
            building = len(self._pch_building)
        return {
            "enabled": bool(self.enable_pch),
            "clang": self.clang_path,
            "dir": self.pch_dir,
            "builds": self.stats.get("pch_builds", 0),
            "hits": self.stats.get("pch_hits", 0),
            "misses": self.stats.get("pch_misses", 0),
            "building": building,
            "error": errors[-1] if errors else u"",
        }

    def _store(self, key, entry):
        if key in self._cache:
            try:
                self._order.remove(key)
            except ValueError:
                pass
        previous = self._cache.get(key)
        if previous is not None and previous is not entry and \
                previous.get("tu") != entry.get("tu"):
            # Overwriting an entry (e.g. the retry without PCH storing under
            # the base key) must not leak the old translation unit: it is no
            # longer reachable from the cache.
            try:
                self.clang_disposeTranslationUnit(previous["tu"])
            except Exception:
                pass
        self._cache[key] = entry
        self._order.append(key)
        while len(self._order) > self.cache_limit:
            old = self._order.pop(0)
            evicted = self._cache.pop(old, None)
            if evicted is not None:
                try:
                    self.clang_disposeTranslationUnit(evicted["tu"])
                except Exception:
                    pass

    def clear(self):
        with self._lock:
            for entry in self._cache.values():
                try:
                    self.clang_disposeTranslationUnit(entry["tu"])
                except Exception:
                    pass
            self._cache = {}
            self._order = []

    def close(self):
        with self._lock:
            self.clear()
            if self._index:
                try:
                    self.clang_disposeIndex(self._index)
                except Exception:
                    pass
                self._index = None

    # -- parsing -----------------------------------------------------------

    def _create_tu(self, filename, args, unsaved, options):
        if not self._index:
            # close() 之后旧引用若继续 parse，会把 NULL CXIndex 传进
            # clang_parseTranslationUnit2，旧版 libclang 可能段错误。
            raise SemanticError("semantic engine is closed")
        fname = filename.encode("utf-8")
        arg_array = (ctypes.c_char_p * len(args))(
            *[a.encode("utf-8") for a in args]) if args else None
        tu = ctypes.c_void_p()
        err = self.clang_parseTranslationUnit2(
            self._index, fname, arg_array, len(args),
            ctypes.byref(unsaved), 1, options, ctypes.byref(tu))
        return tu, err

    def _parse(self, text, filename=None, args=None, cache_key=None,
               options=None, allow_parse=True):
        filename = self._filename(filename)
        effective = self._language_args(
            filename, self._effective_args(text, args))
        key = self._cache_key(filename, effective, cache_key)
        if options is None:
            # DetailedPreprocessingRecord(0x01) 让 libclang 生成宏 cursor，
            # 否则 F12 跳转拿不到 #define 目标；不动 PCH 逻辑（自研
            # -include-pch 已覆盖 PrecompiledPreamble 的用途）。
            options = (CXTranslationUnit_DetailedPreprocessingRecord |
                       CXTranslationUnit_KeepGoing |
                       CXTranslationUnit_CacheCompletionResults |
                       CXTranslationUnit_IncludeBriefCommentsInCodeCompletion |
                       CXTranslationUnit_CreatePreambleOnFirstParse)

        entry = self._cache.get(key)
        if entry is not None and entry["text"] == text:
            # LRU: a cache hit is the most recently used entry, so it must
            # not be evicted before colder ones.
            try:
                self._order.remove(key)
                self._order.append(key)
            except ValueError:
                pass
            return entry["tu"]
        if not allow_parse:
            return None
        fname, contents, unsaved = self._unsaved(filename, text)
        t0 = time.perf_counter()
        if entry is not None:
            # Incremental reparse: libclang keeps the preamble and only
            # reprocesses what changed.
            err = self.clang_reparseTranslationUnit(
                entry["tu"], 1, ctypes.byref(unsaved), options)
            if err == 0:
                entry["text"] = text
                self.stats["reparses"] += 1
                self.stats["last_ms"] = (time.perf_counter() - t0) * 1000.0
                return entry["tu"]
            # Reparse failed: fall through and rebuild from scratch.
            try:
                self.clang_disposeTranslationUnit(entry["tu"])
            except Exception:
                pass
            self._cache.pop(key, None)
            try:
                self._order.remove(key)
            except ValueError:
                pass
            entry = None

        parse_args = effective
        tu, err = self._create_tu(filename, parse_args, unsaved, options)
        if (err != 0 or not tu) and "-include-pch" in parse_args:
            # The cached PCH may be stale or built with incompatible
            # language options.  Retry without it now, and stop using it
            # for a while: drop the broken file so a rebuild can happen and
            # re-enable it after the backoff window (never forever).
            base = self._strip_pch(parse_args)
            sig = self._pch_signature(base)
            self._pch_disabled.add(sig)
            self._pch_retry_after.setdefault(sig, time.time() + 30)
            try:
                os.remove(self._pch_paths(sig)[2])
            except OSError:
                pass
            parse_args = base
            key = self._cache_key(filename, parse_args, cache_key)
            tu, err = self._create_tu(filename, parse_args, unsaved, options)
        if err != 0 or not tu:
            if tu:
                # libclang may return both an error code and a TU; it is
                # unreachable from the cache, so dispose it instead of
                # leaking the whole AST.
                try:
                    self.clang_disposeTranslationUnit(tu)
                except Exception:
                    pass
            raise SemanticError("libclang parse failed (error %d)" % err)
        entry = {"tu": tu, "text": text, "args": tuple(parse_args),
                 "filename": filename}
        self._store(key, entry)
        self.stats["parses"] += 1
        self.stats["last_ms"] = (time.perf_counter() - t0) * 1000.0
        return tu

    # -- diagnostics -------------------------------------------------------

    def diagnostics(self, text, filename=None, args=None, cache_key=None,
                    version=None, main_file_only=True):
        """Return diagnostics as dictionaries.

        ``line`` and ``col`` are 1-based (compiler-diagnostic convention),
        ``offset`` is 0-based.  Notes are attached to the preceding
        error/warning when possible.
        """
        with self._lock:
            tu = self._parse(text, filename, args, cache_key)
            self.stats["diagnostics"] += 1
            out = []
            count = self.clang_getNumDiagnostics(tu)
            for i in range(count):
                diag = self.clang_getDiagnostic(tu, i)
                if not diag:
                    continue
                try:
                    severity = self.clang_getDiagnosticSeverity(diag)
                    if severity == CXDiagnostic_Ignored:
                        continue
                    loc = self.clang_getDiagnosticLocation(diag)
                    if main_file_only and not \
                            self.clang_Location_isFromMainFile(loc):
                        continue
                    info = self._location(loc)
                    if info["col"] > 1:
                        info["col"] = _char_column(
                            text, info["line"], info["col"])
                    message = self._cxstring(
                        self.clang_getDiagnosticSpelling(diag))
                    if severity == CXDiagnostic_Note:
                        note = {
                            "line": info["line"] or 1,
                            "col": info["col"] or 1,
                            "msg": message,
                            "zh": message,
                        }
                        if out:
                            out[-1]["notes"].append(note)
                        continue
                    sev = ("error" if severity >= CXDiagnostic_Error
                           else "warning")
                    code_match = re.search(r"\[-W([\w-]+)\]", message)
                    code = code_match.group(1) if code_match else "libclang"
                    en, zh = _translate(message)
                    out.append({
                        "line": info["line"] or 1,
                        "col": info["col"] or 1,
                        "severity": sev,
                        "en": en,
                        "zh": zh,
                        "msg": en,
                        "code": code,
                        "offset": info["offset"],
                        "file": info["file"],
                        "notes": [],
                    })
                finally:
                    self.clang_disposeDiagnostic(diag)
            return out

    def compiler_diagnostics(self, text, filename=None, args=None,
                             cache_key=None, version=None):
        """Return diagnostics in the host plugin's compiler-diagnostic shape."""
        diags = self.diagnostics(text, filename, args, cache_key, version)
        out = []
        for d in diags:
            item = {
                "line": d["line"],
                "col": d["col"],
                "sev_en": d["severity"],
                "msg": d["en"],
                "zh": d["zh"],
                "ctx": "",
                "ctx_zh": "",
                "notes": d.get("notes") or [],
                "tier": "compiler",
                "code": d.get("code") or "",
            }
            out.append(item)
        return out

    # -- completion --------------------------------------------------------

    def is_cached(self, text, filename=None, args=None, cache_key=None):
        """Return True when a matching translation unit is already parsed."""
        with self._lock:
            filename = self._filename(filename)
            effective = self._effective_args(text, args)
            key = self._cache_key(filename, effective, cache_key)
            entry = self._cache.get(key)
            return entry is not None and entry["text"] == text

    def prewarm(self, text, filename=None, args=None, cache_key=None):
        """Parse in the caller's background thread (used for F12/completion)."""
        with self._lock:
            self._parse(text, filename, args, cache_key)

    def is_busy(self):
        """True while another thread is parsing/completing.

        The host uses this to keep libclang off the UI thread's critical
        path instead of blocking on the engine lock.
        """
        acquired = self._lock.acquire(False)
        if acquired:
            self._lock.release()
            return False
        return True

    def complete(self, text, offset, filename=None, args=None, cache_key=None,
                 version=None, prefix=None, limit=200, allow_parse=True):
        """Return plugin-shaped completion dictionaries, sorted by libclang."""
        # allow_parse=False 意味着调用方在 UI 线程上只读缓存：后台解析
        # 可能持锁数秒，is_busy 的检查与这里的加锁之间不是原子的，所以
        # 用 50ms 试锁兜底——拿不到锁立刻放弃，宿主用内置数据库兜底。
        # 手动 acquire 必须在 finally 里对称 release：RLock 可重入，
        # 下面的 with 只会抵消它自己那一次，漏掉这次锁计数净 +1，
        # UI 线程会把引擎锁永久占死。
        manual_acquire = False
        if not allow_parse:
            if not self._lock.acquire(True, 0.05):
                return []
            manual_acquire = True
        try:
            return self._complete_locked(text, offset, filename, args,
                                         cache_key, version, prefix, limit,
                                         allow_parse)
        finally:
            if manual_acquire:
                self._lock.release()

    def _complete_locked(self, text, offset, filename=None, args=None,
                         cache_key=None, version=None, prefix=None,
                         limit=200, allow_parse=True):
        with self._lock:
            filename = self._filename(filename)
            if not allow_parse and not self.is_cached(
                    text, filename, args, cache_key):
                return []
            tu = self._parse(text, filename, args, cache_key,
                             allow_parse=allow_parse)
            if tu is None:
                return []
            line, col = self._line_col(text, offset)
            fname, contents, unsaved = self._unsaved(filename, text)
            results = self.clang_codeCompleteAt(
                tu, fname, line, col, ctypes.byref(unsaved), 1,
                CXCodeComplete_IncludeMacros |
                CXCodeComplete_IncludeCodePatterns |
                CXCodeComplete_IncludeBriefComments)
            if not results:
                return []
            try:
                self.stats["completions"] += 1
                out = []
                count = results.contents.NumResults
                for i in range(count):
                    item = self._completion_item(results.contents.Results[i])
                    if item is not None:
                        out.append(item)
                out.sort(key=lambda d: (d.get("_score", 9999),
                                        len(d["trigger"]), d["trigger"]))
                for d in out:
                    d.pop("_score", None)
                return out[:limit]
            finally:
                self.clang_disposeCodeCompleteResults(results)

    def _completion_item(self, result):
        cs = result.CompletionString
        if not cs:
            return None
        try:
            availability = self.clang_getCompletionAvailability(cs)
            if availability in (CXAvailability_NotAvailable,
                                CXAvailability_NotAccessible):
                return None
        except Exception:
            pass
        kind = result.CursorKind
        chunks = []
        typed = []
        detail = u""
        param_index = 0
        try:
            count = self.clang_getNumCompletionChunks(cs)
        except Exception:
            count = 0
        for i in range(count):
            try:
                chunk_kind = self.clang_getCompletionChunkKind(cs, i)
                text = self._cxstring(
                    self.clang_getCompletionChunkText(cs, i))
            except Exception:
                continue
            if chunk_kind == CXCompletionChunk_TypedText:
                typed.append(text)
                chunks.append(text)
            elif chunk_kind in (CXCompletionChunk_Text,
                                CXCompletionChunk_Informative):
                chunks.append(text)
            elif chunk_kind == CXCompletionChunk_Placeholder:
                param_index += 1
                chunks.append("${%d:%s}" % (param_index, text))
            elif chunk_kind == CXCompletionChunk_ResultType:
                detail = text
            elif chunk_kind == CXCompletionChunk_CurrentParameter:
                continue
            elif chunk_kind == CXCompletionChunk_VerticalSpace:
                chunks.append(" ")
            elif chunk_kind == CXCompletionChunk_Optional:
                continue
            else:
                chunks.append(text)
        insert = u"".join(chunks).strip()
        trigger = u"".join(typed).strip()
        if not trigger:
            trigger = insert.split("(", 1)[0].strip()
        if not trigger:
            return None
        code, zh, en = _CURSOR_KIND_LABELS.get(
            kind, ("u", u"符号", "symbol"))
        if not detail:
            try:
                detail = self._cxstring(
                    self.clang_getCompletionBriefComment(cs))
            except Exception:
                detail = u""
        if not detail:
            try:
                detail = self._cxstring(
                    self.clang_getCursorKindSpelling(kind))
            except Exception:
                detail = en
        try:
            priority = int(self.clang_getCompletionPriority(cs))
        except Exception:
            priority = 9999
        return {
            "trigger": trigger,
            "insert": insert or trigger,
            "annotation": zh,
            "annotation_en": en,
            "kind": code,
            "detail": detail,
            "detail_en": detail,
            "_score": priority,
        }

    # -- definitions -------------------------------------------------------

    def _cursor_target_at(self, tu, file_ptr, text, char_offset):
        """Return (target cursor, score) at a character offset.

        Sublime's ``word_region.end()`` points just *after* the identifier,
        so the caller probes both the given offset and the preceding
        character.  Scores let a real reference beat the surrounding
        statement cursor.  Candidates whose spelling does not match the
        identifier at the probe are rejected: otherwise F12 inside a string
        literal jumps to the string itself and a keyword jumps to an
        unrelated adjacent declaration.
        """
        char_offset = max(0, min(char_offset, len(text)))
        start = char_offset
        while start > 0 and (text[start - 1].isalnum() or
                             text[start - 1] == "_"):
            start -= 1
        expected = text[start:char_offset]
        byte_offset = len(text[:char_offset].encode("utf-8"))
        loc = self.clang_getLocationForOffset(tu, file_ptr, byte_offset)
        cursor = self.clang_getCursor(tu, loc)
        if self.clang_Cursor_isNull(cursor):
            return None, 0
        kind = self.clang_getCursorKind(cursor)
        referenced = self.clang_getCursorReferenced(cursor)
        if not self.clang_Cursor_isNull(referenced):
            return referenced, 3
        spelling = self._cxstring(self.clang_getCursorSpelling(cursor))
        if expected and spelling and spelling != expected:
            return None, 0
        if self.clang_isDeclaration(kind):
            return cursor, 2
        if spelling:
            return cursor, 1
        return None, 0

    def find_definitions(self, text, offset=0, filename=None, args=None,
                         cache_key=None, version=None, allow_parse=True):
        """Return go-to-definition candidates for the symbol at ``offset``.

        ``col`` is 0-based and ``line`` is 1-based, matching the host
        plugin's F12 candidate format.  Cross-file locations include ``file``.
        """
        # F12 与 complete 一样跑在 UI 线程且 allow_parse=False：后台解析
        # 持锁时 50ms 试锁放弃，别把 UI 线程卡住。
        if not allow_parse and not self._lock.acquire(True, 0.05):
            return []
        manual_acquire = not allow_parse
        try:
            return self._find_definitions_locked(text, offset, filename, args,
                                                 cache_key, version,
                                                 allow_parse)
        finally:
            if manual_acquire:
                self._lock.release()

    def _find_definitions_locked(self, text, offset=0, filename=None,
                                 args=None, cache_key=None, version=None,
                                 allow_parse=True):
        with self._lock:
            filename = self._filename(filename)
            if offset > len(text):
                # The caller may have truncated the buffer (F12 caps at
                # 800 KB) while the offset still comes from the full view;
                # probing past the text would return a bogus symbol.
                return []
            if not allow_parse and not self.is_cached(
                    text, filename, args, cache_key):
                return []
            tu = self._parse(text, filename, args, cache_key,
                             allow_parse=allow_parse)
            if tu is None:
                return []
            fname = filename.encode("utf-8")
            file_ptr = self.clang_getFile(tu, fname)
            if not file_ptr:
                return []
            offset = max(0, min(offset, len(text)))
            target = None
            best_score = -1
            for pos in (offset, offset - 1):
                if pos < 0:
                    continue
                candidate, score = self._cursor_target_at(
                    tu, file_ptr, text, pos)
                if score > best_score:
                    target, best_score = candidate, score
                if best_score >= 3:
                    break
            if target is None:
                return []
            definition = self.clang_getCursorDefinition(target)
            if not self.clang_Cursor_isNull(definition):
                target = definition
            self.stats["definitions"] += 1
            info = self._cursor_info(target, text)
            if info is None:
                return []
            return [info]

    def _cursor_info(self, cursor, text=None):
        if self.clang_Cursor_isNull(cursor):
            return None
        kind = self.clang_getCursorKind(cursor)
        spelling = self._cxstring(self.clang_getCursorSpelling(cursor))
        type_text = self._cxstring(
            self.clang_getTypeSpelling(self.clang_getCursorType(cursor)))
        display = self._cxstring(
            self.clang_getCursorDisplayName(cursor)) or spelling
        loc = self._location(self.clang_getCursorLocation(cursor))
        col = loc["col"]
        if text and col > 1:
            col = _char_column(text, loc["line"], col)
        code, _zh, _en = _CURSOR_KIND_LABELS.get(
            kind, ("u", u"符号", "symbol"))
        display = display or spelling or type_text
        if code in ("f", "m"):
            label = display
            preview = (u"%s %s" % (type_text, display)).strip() \
                if type_text else label
        else:
            if type_text and display and type_text != display:
                label = u"%s %s" % (type_text, display)
            else:
                label = display or type_text
            preview = label
        return {
            "file": loc["file"],
            "line": loc["line"] or 1,
            "col": max(col - 1, 0),
            "offset": loc["offset"],
            "label": label,
            "preview": preview,
            "kind": _DEFINITION_KIND.get(code, "symbol"),
            "is_definition": bool(self.clang_isCursorDefinition(cursor)),
        }


# ---------------------------------------------------------------------------
# Translation helper
# ---------------------------------------------------------------------------

def _translate(message):
    """Best-effort compiler-style translation, without a hard dependency."""
    try:
        from . import ca_engine
        en, zh = ca_engine.translate_message(message)
        return en, zh
    except Exception:
        return message, message


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_ENGINE = None
_ENGINE_PATH = None
_ENGINE_SIG = None
_ENGINE_LOCK = threading.Lock()
_PCH_SWEEP_TIMER = None   # 当前自续清扫链的 Timer（重建引擎时取消）
_PCH_SWEEP_GEN = 0        # 清扫链世代号：旧链回调发现代号不符即停止续期


def _stop_pch_sweep():
    """Cancel the running sweep chain, if any.

    A callback that already fired can no longer be cancelled; the
    generation check makes it stop rescheduling instead.
    """
    global _PCH_SWEEP_TIMER, _PCH_SWEEP_GEN
    _PCH_SWEEP_GEN += 1
    t = _PCH_SWEEP_TIMER
    _PCH_SWEEP_TIMER = None
    if t is not None:
        t.cancel()


def _start_pch_sweep():
    """Start one self-rescheduling periodic PCH sweep chain (30 min)."""
    global _PCH_SWEEP_TIMER
    gen = _PCH_SWEEP_GEN

    def _periodic_pch_sweep():
        global _PCH_SWEEP_TIMER
        if gen != _PCH_SWEEP_GEN:
            return  # 引擎已重建，本链属于上一代，就此终止
        try:
            eng = _ENGINE
            if eng is not None:
                # 保留引擎最近成功构建的在用 PCH，而不是全删（F5）。
                eng._sweep_pch(eng._pch_active_sig)
        except Exception:
            pass
        # Reschedule
        t = threading.Timer(1800, _periodic_pch_sweep)
        t.daemon = True
        if gen != _PCH_SWEEP_GEN:
            # A newer chain started while this callback ran: do not
            # overwrite its timer handle.
            return
        _PCH_SWEEP_TIMER = t
        t.start()

    t = threading.Timer(1800, _periodic_pch_sweep)
    t.daemon = True
    _PCH_SWEEP_TIMER = t
    t.start()


def engine(path=None, clang_path=None, enable_pch=True, args=None,
           resource_dir=None):
    """Return the shared engine, creating it on first use.

    The singleton is recreated when the relevant configuration changes, so
    settings take effect without restarting Sublime Text.
    """
    global _ENGINE, _ENGINE_PATH, _ENGINE_SIG
    sig = (path or "", clang_path or "", bool(enable_pch),
           tuple(args or []), resource_dir or "")
    with _ENGINE_LOCK:
        # A closed engine (the host can close it when switching to pure
        # builtin mode) must not be handed out again: every parse on it
        # would raise "semantic engine is closed" forever.
        if _ENGINE is not None and sig == _ENGINE_SIG and _ENGINE._index:
            return _ENGINE
        if _ENGINE is not None:
            _stop_pch_sweep()  # 旧引擎的清扫链随之终止，不随重建累积
            try:
                _ENGINE.close()
            except Exception:
                pass
            _ENGINE = None
        _ENGINE = SemanticEngine(
            path, clang_path=clang_path, enable_pch=enable_pch,
            args=args, resource_dir=resource_dir)
        _ENGINE_PATH = path
        _ENGINE_SIG = sig
        # Start periodic PCH sweep (every 30 minutes)
        if _ENGINE.enable_pch:
            _start_pch_sweep()
        return _ENGINE


def release():
    """Close the shared engine and stop its background work.

    Unlike ``SemanticEngine.close`` this also clears the module singleton,
    so a later ``engine()`` call creates a fresh instance, and it stops the
    periodic PCH sweep chain.  Called by the host when the user switches to
    the pure builtin completion mode.
    """
    global _ENGINE, _ENGINE_PATH, _ENGINE_SIG
    with _ENGINE_LOCK:
        _stop_pch_sweep()
        eng = _ENGINE
        _ENGINE = None
        _ENGINE_PATH = None
        _ENGINE_SIG = None
    if eng is not None:
        eng.close()


def available(path=None):
    """Return True when libclang can be discovered and loaded."""
    try:
        engine(path)
        return True
    except Exception:
        return False


def version(path=None):
    try:
        return engine(path).version
    except Exception:
        return None
