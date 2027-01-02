# -*- coding: utf-8 -*-
"""FastEngine: a zero-dependency C++ analysis engine for CppAssistant.

The engine is the "phase one" base layer described in the project blueprint:
a pure-Python, incremental lexer plus a lightweight structural parser.  It
does not need tree-sitter, libclang, clangd, or a compiler, so it works on a
fresh Sublime Text install.

What it provides
----------------
* A tokenizer with content/line based caching and incremental re-lexing.
* Scope-aware symbols: namespaces, classes, functions, parameters, locals,
  types, aliases, enumerators and macros.
* Completion candidates for locals/parameters/members, merged with the
  existing STL/snippet database by the host plugin.
* Same-file go-to-definition with declaration/definition ranking.
* Millisecond syntax diagnostics: bracket balance, unterminated literals,
  comments and raw strings, full-width punctuation, malformed includes.

The parser is intentionally tolerant.  It is a structural indexer, not a
compiler: it aims to give useful answers for competitive-programming style
single-file code, never to reject valid C++.

The source keeps Python 3.3 compatible syntax because older Sublime Text 4
builds embed Python 3.3.
"""

import bisect
import collections
import re
import threading
import time

try:
    from . import ca_types
except ImportError:  # direct module import used by standalone tooling
    import ca_types  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Public data objects
# ---------------------------------------------------------------------------

# 光标所在的调用上下文；namedtuple 让 mypy 把字段当 Any，跨模块做
# 计数/下标运算时不会报 object 不可运算。
CallInfo = collections.namedtuple(
    "CallInfo", "name signature arg_index arg_count param")


class Token(object):
    """A lexical token.  ``line`` is 1-based, ``col`` is 0-based."""

    __slots__ = ("kind", "start", "end", "line", "col")

    def __init__(self, kind, start, end, line, col):
        self.kind = kind
        self.start = start
        self.end = end
        self.line = line
        self.col = col

    def __repr__(self):
        return "Token(%r, %d, %d, %d, %d)" % (
            self.kind, self.start, self.end, self.line, self.col)


class Diagnostic(object):
    """A syntax problem found by the fast lexer/parser."""

    __slots__ = ("offset", "line", "col", "severity", "en", "zh", "code")

    def __init__(self, offset, line, col, severity, en, zh, code):
        self.offset = offset
        self.line = line
        self.col = col
        self.severity = severity
        self.en = en
        self.zh = zh
        self.code = code

    def as_tuple(self):
        return (self.line, self.col, self.severity, self.en, self.zh)


class Scope(object):
    """A brace-delimited (or global) region and the symbols declared in it."""

    __slots__ = ("kind", "name", "start", "end", "parent", "children",
                 "symbols", "by_name", "open_index", "close_index",
                 "base_types")

    def __init__(self, kind, name, start, end, parent):
        self.kind = kind
        self.name = name
        self.start = start
        self.end = end
        self.parent = parent
        self.children = []
        self.symbols = []
        self.by_name = {}
        self.open_index = -1
        self.close_index = -1
        self.base_types = []

    def add(self, symbol):
        self.symbols.append(symbol)
        self.by_name.setdefault(symbol.name, []).append(symbol)

    def __repr__(self):
        return "Scope(%r, %r, %d..%d)" % (
            self.kind, self.name, self.start, self.end)


class Symbol(object):
    """A named declaration extracted from the token stream."""

    __slots__ = ("name", "kind", "type", "signature", "offset", "name_offset",
                 "line", "col", "scope", "is_definition", "params",
                 "target_scope", "end_offset", "array_size", "array_sizes")

    def __init__(self, name, kind, type_text, signature, offset, name_offset,
                 line, col, scope, is_definition=False, params=None,
                 target_scope=None, end_offset=None, array_size=None,
                 array_sizes=None):
        self.name = name
        self.kind = kind
        self.type = type_text
        self.signature = signature
        self.offset = offset
        self.name_offset = name_offset
        self.line = line
        self.col = col
        self.scope = scope
        self.is_definition = is_definition
        self.params = params or []
        self.target_scope = target_scope
        self.end_offset = end_offset
        self.array_size = array_size
        self.array_sizes = array_sizes

    def __repr__(self):
        return "Symbol(%r, %r, %r)" % (self.name, self.kind, self.type)


class Analysis(object):
    """Cached result of lexing + parsing one revision of a buffer."""

    __slots__ = (
        "text", "cache_key", "version", "tokens", "token_starts",
        "token_scope", "scopes", "global_scope", "symbols", "by_name",
        "type_scopes", "includes", "using_std", "diags", "lex_diags",
        "comment_ranges", "line_starts", "line_states", "lex_ms", "parse_ms",
        "total_ms", "completion_cache", "text_len", "incremental",
        "reused_tokens", "auto_types", "parser_checkpoint", "macros",
        "macro_events", "basic_problems", "array_bounds", "tok_text",
        "comment_starts", "bracket_state", "parser_checkpoints",
    )

    def __init__(self):
        self.text = ""
        self.cache_key = None
        self.version = None
        self.tokens = []
        self.token_starts = []
        self.token_scope = []
        self.scopes = []
        self.global_scope = None
        self.symbols = []
        self.by_name = {}
        self.type_scopes = {}
        self.includes = []
        self.using_std = False
        self.diags = []
        self.lex_diags = []
        self.comment_ranges = []
        self.line_starts = [0]
        self.line_states = []
        self.lex_ms = 0.0
        self.parse_ms = 0.0
        self.total_ms = 0.0
        self.completion_cache = {}
        self.text_len = 0
        self.incremental = False
        self.reused_tokens = 0
        self.auto_types = None
        # Memoised basic_checks output for this exact revision: the check
        # pipeline runs on every keystroke and must not re-derive it.
        self.basic_problems = None
        # Array-bounds diagnostics of this revision: an incremental edit
        # keeps the prefix entries instead of rechecking every subscript.
        self.array_bounds = []
        # Structured #define metadata used by type/member completion.
        self.macros = {}
        # Define/undef intervals (see _Parser.macro_events).
        self.macro_events = []
        # Prefix parser snapshot used to resume parsing after a small edit.
        self.parser_checkpoint = None
        # Token spellings in token order (same alignment as ``tokens``).
        # An incremental edit keeps the prefix, so the resumed parser can
        # slice this list instead of re-slicing every token from the text.
        self.tok_text = []
        # Cached sorted start offsets of ``comment_ranges`` (see in_comment).
        self.comment_starts = None
        # Resumable bracket-scan snapshot: (token_index, state dict).
        self.bracket_state = None
        # Parser snapshots at coarse token boundaries (see _build).
        self.parser_checkpoints = []

    def scope_at(self, offset):
        """Innermost scope containing ``offset`` (best effort)."""
        if not self.tokens:
            return self.global_scope
        idx = bisect.bisect_right(self.token_starts, offset) - 1
        if idx < 0:
            return self.global_scope
        if idx >= len(self.token_scope):
            idx = len(self.token_scope) - 1
        return self.token_scope[idx] or self.global_scope

    def symbols_named(self, name):
        return self.by_name.get(name, ())

    def token_at(self, offset):
        """Token containing ``offset`` or the nearest token before it."""
        if not self.tokens:
            return None
        idx = bisect.bisect_right(self.token_starts, offset) - 1
        if idx < 0:
            return None
        return self.tokens[idx]

    def in_comment(self, offset):
        """True when ``offset`` lies inside a comment range.

        Comment ranges are produced by a forward lexer, so they are sorted
        by start and never overlap: a bisect over the cached start offsets
        replaces the linear sweep that ran on every keystroke.
        """
        ranges = self.comment_ranges
        if not ranges:
            return False
        starts = self.comment_starts
        if starts is None or len(starts) != len(ranges):
            starts = [r[0] for r in ranges]
            self.comment_starts = starts
        i = bisect.bisect_right(starts, offset) - 1
        if i < 0:
            return False
        return offset < ranges[i][1]


# ---------------------------------------------------------------------------
# Language tables
# ---------------------------------------------------------------------------

KEYWORDS = frozenset("""
alignas alignof and and_eq asm auto bitand bitor bool break case catch char
char8_t char16_t char32_t class compl concept const consteval constexpr
constinit const_cast continue co_await co_return co_yield decltype default
delete do double dynamic_cast else enum explicit export extern false float
for friend goto if inline int long mutable namespace new noexcept not not_eq
nullptr operator or or_eq private protected public register reinterpret_cast
requires return short signed sizeof static static_assert static_cast struct
switch template this thread_local throw true try typedef typeid typename union
unsigned using virtual void volatile wchar_t while xor xor_eq
""".split())

# Tokens that may appear before a type name in a declaration.
DECL_SPECIFIERS = frozenset("""
const volatile static constexpr consteval constinit inline virtual explicit
friend extern mutable register thread_local typename struct class enum union
typedef
""".split())

TYPE_KEYWORDS = frozenset("""
auto bool char char8_t char16_t char32_t double float int long short signed
unsigned void wchar_t
""".split())

CONTROL_KEYWORDS = frozenset("""
if for while switch catch return sizeof decltype alignas alignof typeid
static_assert noexcept requires
""".split())

# Common standard types used to recognise a declaration without a symbol
# table entry.  The list is deliberately conservative: a false positive here
# only affects completion ranking, never diagnostics.
KNOWN_TYPES = frozenset("""
array atomic bitset byte complex deque exception forward_list function
ifstream istream istringstream iterator const_iterator list map multimap
multiset mutex optional ostream ofstream ostringstream pair priority_queue
queue set shared_ptr span stack string string_view stringstream thread tuple
unordered_map unordered_multimap unordered_multiset unordered_set unique_ptr
variant vector weak_ptr wstring wstring_view
size_t ssize_t ptrdiff_t int8_t int16_t int32_t int64_t uint8_t uint16_t
uint32_t uint64_t intmax_t uintmax_t FILE
__int128 __int128_t __uint128_t
tree gp_hash_table cc_hash_table
""".split())

_STRING_PREFIXES = (
    ("u8R", True), ("uR", True), ("UR", True), ("LR", True), ("R", True),
    ("u8", False), ("u", False), ("U", False), ("L", False),
)

_FULLWIDTH = u"，；：（）｛｝【】“”‘’！？"
_HALFWIDTH = {
    u"，": ",", u"；": ";", u"：": ":", u"（": "(", u"）": ")",
    u"｛": "{", u"｝": "}", u"【": "[", u"】": "]",
    u"“": '"', u"”": '"', u"‘": "'", u"’": "'",
    u"！": "!", u"？": "?",
}

_OPERATORS = (
    ">>=", "<<=", "<=>", "->*", "...", "::", "->", "++", "--", "<<", ">>",
    "<=", ">=", "==", "!=", "&&", "||", "+=", "-=", "*=", "/=", "%=", "&=",
    "|=", "^=", "##", ".*",
)
# 注：[[ 与 ]] 故意不在多字符表里——括号配对、下标链与 C++11 属性剥离
# 都按单字符 token 处理，合并成一个 token 会让 cnt[a[i]] 的 ] ] 配对失败。

# Group multi-character operators by their first character so the lexer does
# not try every operator for every punctuation token.  Longest first keeps
# greedy matching correct (e.g. <<= before << and <=).
_OP_BY_FIRST = {}
for _op in _OPERATORS:
    _OP_BY_FIRST.setdefault(_op[0], []).append(_op)
for _ops in _OP_BY_FIRST.values():
    _ops.sort(key=len, reverse=True)

_ID_START = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_ID_CONT = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789")
_STRING_PREFIX_START = frozenset("RuUL")

_NORMAL_STATE = (0, None, 0, 0)  # mode, raw terminator, start line, start col
_COMMENT_STATE = 1
_RAW_STATE = 2
_PP_STATE = 3   # a continuation line of a multi-line preprocessor directive
_QUOTED_STATE = 4  # a continuation line of a backslash-continued string/char

_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


def _line_starts(text):
    """Offsets of the beginning of every line (1-based line -> index-1)."""
    starts = [0]
    i = text.find("\n")
    while i != -1:
        starts.append(i + 1)
        i = text.find("\n", i + 1)
    return starts


def _is_id_start(ch):
    return ch in _ID_START


def _is_id_cont(ch):
    return ch in _ID_CONT


def _string_prefix(text, i):
    """Return (prefix_length, is_raw) when a string literal starts at i."""
    if text[i] not in _STRING_PREFIX_START:
        return 0, False
    for prefix, raw in _STRING_PREFIXES:
        j = i + len(prefix)
        if text.startswith(prefix, i) and j < len(text) and \
                text[j] == '"':
            if i > 0 and _is_id_cont(text[i - 1]):
                continue
            return len(prefix), raw
    return 0, False


def _count_newlines(s):
    return s.count("\n")


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------

def _diag(diags, offset, line, col, severity, en, zh, code):
    diags.append(Diagnostic(offset, line, col, severity, en, zh, code))


def _skip_quoted(text, quote_start, line, col, quote):
    """Scan a normal string/char literal.

    Returns ``(end, line, col, closed)``.  A newline before the closing quote
    ends the literal (the newline itself is not consumed).
    """
    n = len(text)
    i = quote_start + 1
    ln = line
    cl = col + 1
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                ln += 1
                cl = 0
                i += 2
                continue
            if i + 2 < n and text[i + 1] == "\r" and text[i + 2] == "\n":
                ln += 1
                cl = 0
                i += 3
                continue
            i += 2
            cl += 2
            continue
        if ch == quote:
            return i + 1, ln, cl + 1, True
        if ch == "\n":
            break
        i += 1
        cl += 1
    return i, ln, cl, False


def _scan_raw_string(text, start, prefix_len, line, col):
    """Scan a raw string.  Returns (end, line, col, terminator, closed)."""
    n = len(text)
    q = start + prefix_len  # points at '"'
    open_paren = text.find("(", q + 1)
    if open_paren == -1 or open_paren - q > 18:
        return n, line, col, None, False
    delim = text[q + 1:open_paren]
    if any(ch in ' ()\\\t\r\n' for ch in delim):
        return n, line, col, None, False
    terminator = ")" + delim + '"'
    close = text.find(terminator, open_paren + 1)
    if close == -1:
        return n, line, col, terminator, False
    end = close + len(terminator)
    segment = text[start:end]
    nl = segment.count("\n")
    if nl:
        line += nl
        col = len(segment) - segment.rfind("\n") - 1
    else:
        col += len(segment)
    return end, line, col, terminator, True


# Precompiled matchers for hot lexer loops (regex runs in C instead of a
# per-character Python while loop); trailing fallback loop preserves exact
# semantics for non-ASCII / exponent edge cases.
_IDENT_ASCII_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUM_ASCII_RE = re.compile(r"[0-9A-Za-z_'.]+")


def _lex(text, offset, line, col, state, states, comment_ranges=None):
    """Lex ``text`` from ``offset``.

    ``states`` is a list indexed by line number holding the lexer state at the
    beginning of that line.  The function fills it for every line it touches.
    ``state`` must be normal when called.
    """
    tokens = []
    diags = []
    if comment_ranges is None:
        comment_ranges = []
    n = len(text)
    i = offset
    ln = line
    cl = col
    at_line_start = (cl == 0)
    states[ln] = state
    pending_raw = None  # (start_offset, start_line, start_col, terminator)

    while i < n:
        ch = text[i]

        if ch == "\n":
            ln += 1
            cl = 0
            i += 1
            # Only reset to NORMAL_STATE if not already in a multi-line construct
            if states[ln][0] == 0:
                states[ln] = _NORMAL_STATE
            at_line_start = True
            continue

        if ch in " \t\r\f\v":
            # Consume the whole whitespace run: the old code re-entered the
            # main loop (with all its checks) once per character.
            j = i + 1
            while j < n and text[j] in " \t\r\f\v":
                j += 1
            cl += j - i
            i = j
            continue

        # Comments -----------------------------------------------------
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                # A trailing backslash splices the next line into this
                # comment (C++ translation phase 2), so scan to the first
                # newline that is not escaped.
                j = i
                while True:
                    nl = text.find("\n", j)
                    if nl < 0:
                        j = n
                        break
                    k = nl - 1
                    while k >= i and text[k] in " \t\r":
                        k -= 1
                    if k >= i and text[k] == "\\":
                        j = nl + 1
                        continue
                    j = nl
                    break
                if j == n:
                    comment_ranges.append((i, n + 1))
                else:
                    # Include the newline so a caret at the end of the
                    # comment still counts as being inside it.
                    comment_ranges.append((i, j + 1))
                # Keep line/column and per-line states correct when the
                # comment crossed lines: an incremental re-lex must rewind
                # to the comment start, exactly like block comments.
                crossed = text.count("\n", i, j)
                if crossed:
                    for k in range(1, crossed + 1):
                        states[ln + k] = (_COMMENT_STATE, None, ln, cl)
                    ln += crossed
                    cl = j - (text.rfind("\n", i, j) + 1)
                else:
                    cl += j - i
                i = j
                at_line_start = False
                continue
            if nxt == "*":
                start_line, start_col = ln, cl
                j = i + 2
                cl += 2
                closed = False
                while j < n:
                    cj = text[j]
                    if cj == "\n":
                        ln += 1
                        cl = 0
                        j += 1
                        states[ln] = (_COMMENT_STATE, None,
                                      start_line, start_col)
                        continue
                    if cj == "*" and j + 1 < n and text[j + 1] == "/":
                        j += 2
                        cl += 2
                        closed = True
                        break
                    j += 1
                    cl += 1
                comment_ranges.append((i, n + 1 if not closed else j))
                if not closed:
                    _diag(diags, i, start_line + 1, start_col, "warning",
                          u"Unterminated block comment: missing closing */",
                          u"块注释 /* 未闭合", "unterminated-comment")
                i = j
                at_line_start = False
                continue

        # Preprocessor directive ---------------------------------------
        if ch == "#" and at_line_start:
            start = i
            start_line, start_col = ln, cl
            j = i
            l2 = ln
            while j < n:
                nl = text.find("\n", j)
                if nl < 0:
                    j = n
                    break
                k = nl - 1
                while k >= start and text[k] in " \t\r":
                    k -= 1
                if k >= start and text[k] == "\\":
                    l2 += 1
                    # 续行属于多行指令：记成非 0 状态并带上指令首行，
                    # 增量重析才能像块注释一样回溯到 # 行整体重词法。
                    states[l2] = (_PP_STATE, None, start_line, start_col)
                    j = nl + 1
                    continue
                j = nl
                break
            segment = text[start:j]
            nl = segment.count("\n")
            if nl:
                ln += nl
                cl = len(segment) - segment.rfind("\n") - 1
            else:
                cl += len(segment)
            tokens.append(Token("pp", start, j, start_line + 1, start_col))
            i = j
            at_line_start = False
            continue

        # String / char literals ---------------------------------------
        if ch == '"' or ch == "'":
            quote = ch
            start_line, start_col = ln, cl
            end, ln2, cl2, closed = _skip_quoted(text, i, ln, cl, quote)
            if not closed:
                if quote == '"':
                    _diag(diags, i, start_line + 1, start_col, "warning",
                          u'Unterminated string: missing closing "',
                          u"字符串缺少结尾双引号", "unterminated-string")
                else:
                    _diag(diags, i, start_line + 1, start_col, "warning",
                          u"Unterminated character literal: missing closing '",
                          u"字符常量缺少结尾单引号", "unterminated-char")
            tokens.append(Token("str" if quote == '"' else "chr",
                                i, end, start_line + 1, start_col))
            if ln2 > start_line:
                # A backslash-continued literal spans lines: record the
                # lexer state for every continuation line so an incremental
                # re-lex rewinds to the literal start instead of resuming
                # inside it (which produced bogus tokens and diagnostics).
                for k in range(start_line + 1, ln2 + 1):
                    states[k] = (_QUOTED_STATE, None, start_line, start_col)
            ln, cl = ln2, cl2
            i = end
            at_line_start = False
            continue

        # Identifier (possibly a string prefix) ------------------------
        if _is_id_start(ch):
            prefix_len, is_raw = 0, False
            if ch in _STRING_PREFIX_START:
                prefix_len, is_raw = _string_prefix(text, i)
            if prefix_len:
                start_line, start_col = ln, cl
                if is_raw:
                    end, ln2, cl2, term, closed = _scan_raw_string(
                        text, i, prefix_len, ln, cl)
                    if not closed:
                        _diag(diags, i, start_line + 1, start_col, "warning",
                              u"Unterminated raw string literal",
                              u"原始字符串未闭合", "unterminated-raw")
                    # Record raw-string state for every line it covers.
                    if end > i and "\n" in text[i:end]:
                        nl = text.count("\n", i, end)
                        for k in range(1, nl + 1):
                            states[ln + k] = (_RAW_STATE, term,
                                              start_line, start_col)
                    tokens.append(Token("str", i, end, start_line + 1,
                                        start_col))
                    ln, cl = ln2, cl2
                    i = end
                else:
                    q = i + prefix_len
                    end, ln2, cl2, closed = _skip_quoted(text, q, ln, cl, '"')
                    if not closed:
                        _diag(diags, i, start_line + 1, start_col, "warning",
                              u'Unterminated string: missing closing "',
                              u"字符串缺少结尾双引号", "unterminated-string")
                    tokens.append(Token("str", i, end, start_line + 1,
                                        start_col))
                    if ln2 > start_line:
                        # Same continuation-line bookkeeping as the plain
                        # string branch above.
                        for k in range(start_line + 1, ln2 + 1):
                            states[k] = (_QUOTED_STATE, None, start_line,
                                         start_col)
                    ln, cl = ln2, cl2
                    i = end
                at_line_start = False
                continue

            m = _IDENT_ASCII_RE.match(text, i)
            j = m.end() if m is not None else i + 1
            while j < n and _is_id_cont(text[j]):
                j += 1
            word = text[i:j]
            tokens.append(Token(
                "kw" if word in KEYWORDS else "id",
                i, j, ln + 1, cl))
            cl += j - i
            i = j
            at_line_start = False
            continue

        # Numbers ------------------------------------------------------
        if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
            m = _NUM_ASCII_RE.match(text, i)
            j = m.end() if m is not None else i + 1
            while j < n:
                cj = text[j]
                if cj.isalnum() or cj in "_'.":
                    j += 1
                    continue
                if cj in "+-" and j > i and text[j - 1] in "eEpP":
                    j += 1
                    continue
                break
            tokens.append(Token("num", i, j, ln + 1, cl))
            cl += j - i
            i = j
            at_line_start = False
            continue

        # Full-width punctuation --------------------------------------
        if ch in _FULLWIDTH:
            _diag(diags, i, ln + 1, cl, "warning",
                  u"Full-width character '%s'; use the ASCII '%s'"
                  % (ch, _HALFWIDTH.get(ch, "?")),
                  u"疑似全角标点 '%s'，应改为半角" % ch, "fullwidth")
            tokens.append(Token("op", i, i + 1, ln + 1, cl))
            i += 1
            cl += 1
            at_line_start = False
            continue

        # Operators ----------------------------------------------------
        matched = None
        candidates = _OP_BY_FIRST.get(ch)
        if candidates is not None:
            for op in candidates:
                if text.startswith(op, i):
                    matched = op
                    break
        if matched is None:
            matched = ch
        tokens.append(Token("op", i, i + len(matched), ln + 1, cl))
        i += len(matched)
        cl += len(matched)
        at_line_start = False

    return tokens, diags, comment_ranges


# ---------------------------------------------------------------------------
# Bracket diagnostics (operates on the final token list)
# ---------------------------------------------------------------------------

_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{"}
_BRACKET_CLOSER_NAME = {")": "')'", "]": "']'", "}": "'}'"}
_BRACKET_OPENER_NAME = {"(": "')'", "[": "']'", "{": "'}'"}


def _new_bracket_state():
    return {"stack": [], "mstack": [], "match": {}, "diags": [],
            "recorded": None}


def _bracket_scan_loop(text, tokens, start, end, state, record_at=None):
    """Scan ``tokens[start:end]``, mutating ``state`` in place.

    ``record_at`` optionally snapshots the scan state just before token
    ``record_at`` is consumed, so a later revision of the same buffer can
    resume from there instead of re-scanning the kept prefix.
    """
    stack = state["stack"]
    mstack = state["mstack"]
    match = state["match"]
    diags = state["diags"]
    pairs = _BRACKET_PAIRS
    closer_name = _BRACKET_CLOSER_NAME
    opener_name = _BRACKET_OPENER_NAME
    recorded = None
    if record_at is not None and record_at <= start:
        recorded = {"index": start, "stack": list(stack),
                    "mstack": list(mstack), "match": dict(match),
                    "diags": list(diags)}
    for idx in range(start, end):
        if idx == record_at:
            recorded = {"index": idx, "stack": list(stack),
                        "mstack": list(mstack), "match": dict(match),
                        "diags": list(diags)}
        tok = tokens[idx]
        if tok.kind != "op":
            continue
        # Only the first character decides whether this is a bracket; most
        # operator tokens are single characters, so the slice is wasted.
        ch = text[tok.start]
        if ch == "(" or ch == "[" or ch == "{":
            stack.append((ch, tok))
            mstack.append((ch, idx))
        elif ch == ")" or ch == "]" or ch == "}":
            s = ch
            # Matched-pair map: only an exact top-of-stack match pairs, so
            # a mismatched closer cannot steal an opener from a later pair.
            if mstack and mstack[-1][0] == pairs[s]:
                _, j = mstack.pop()
                match[idx] = j
                match[j] = idx
            # Diagnostics: recover from mismatches like a compiler does.
            if stack and stack[-1][0] == pairs[s]:
                stack.pop()
                continue
            matched = False
            for k in range(len(stack) - 1, -1, -1):
                if stack[k][0] == pairs[s]:
                    matched = True
                    break
            if matched:
                while stack and stack[-1][0] != pairs[s]:
                    oc, ot = stack.pop()
                    _diag(diags, ot.start, ot.line, ot.col, "error",
                          u"Unclosed bracket: missing matching %s"
                          % opener_name[oc],
                          u"括号未闭合：缺少对应的 %s" % opener_name[oc],
                          "unclosed-bracket")
                stack.pop()
            else:
                _diag(diags, tok.start, tok.line, tok.col, "error",
                      u"Extra closing bracket %s: no matching opener"
                      % closer_name[s],
                      u"多余的右括号 %s（没有与之匹配的左括号）"
                      % closer_name[s], "extra-bracket")
    if record_at is not None and recorded is None:
        recorded = {"index": end, "stack": list(stack),
                    "mstack": list(mstack), "match": dict(match),
                    "diags": list(diags)}
    state["recorded"] = recorded


def _bracket_scan_tail(state):
    """Report every opener still on the stack (end of the token stream)."""
    opener_name = _BRACKET_OPENER_NAME
    diags = state["diags"]
    for oc, ot in state["stack"]:
        _diag(diags, ot.start, ot.line, ot.col, "error",
              u"Unclosed bracket: missing matching %s" % opener_name[oc],
              u"括号未闭合：缺少对应的 %s" % opener_name[oc],
              "unclosed-bracket")


def _bracket_scan(text, tokens):
    """One pass over the tokens: bracket diagnostics + matched-pair map.

    The parser needs ``match`` for subscripts/argument lists while the
    diagnostic tier needs the imbalance report; computing both in a single
    loop avoids a second full scan per keystroke.
    """
    state = _new_bracket_state()
    _bracket_scan_loop(text, tokens, 0, len(tokens), state)
    _bracket_scan_tail(state)
    return state["diags"], state["match"]


def _bracket_scan_state(text, tokens, index):
    """Replay the scan up to ``index`` and return a resumable state."""
    state = _new_bracket_state()
    _bracket_scan_loop(text, tokens, 0, index, state)
    return state


def _bracket_scan_resume(text, tokens, index, state):
    """Finish a scan that was interrupted at ``index`` with ``state``."""
    resumed = {"stack": list(state["stack"]), "mstack": list(state["mstack"]),
               "match": dict(state["match"]), "diags": list(state["diags"]),
               "recorded": None}
    _bracket_scan_loop(text, tokens, index, len(tokens), resumed)
    _bracket_scan_tail(resumed)
    return resumed["diags"], resumed["match"]


def _bracket_diags(text, tokens):
    return _bracket_scan(text, tokens)[0]


_ARRAY_INDEX_RE = re.compile(
    r"^[+-]?(?:0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+)(?:[uUlL]+)?$")


def _parse_int_literal(expr):
    """Parse a C++ integer literal (decimal/hex/binary/octal + suffix).

    ``int(text, 0)`` rejects C-style octal literals such as ``010``, which
    are valid C++ and commonly used in competitive programming.  Returns
    ``None`` for anything that is not a plain integer constant.
    """
    s = str(expr or "").strip()
    if not s:
        return None
    sign = 1
    if s[0] == "+":
        s = s[1:]
    elif s[0] == "-":
        sign = -1
        s = s[1:]
    s = s.rstrip(u"uUlL")
    if not s:
        return None
    try:
        low = s[:2].lower()
        if low == "0x":
            value = int(s[2:], 16)
        elif low == "0b":
            value = int(s[2:], 2)
        elif len(s) > 1 and s[0] == "0":
            value = int(s[1:], 8)
        else:
            value = int(s, 10)
    except ValueError:
        return None
    return sign * value


def _expand_int_macro(expr, macros, max_hops=16, active=None):
    """Follow object-like macro bodies from a bare identifier to a literal.

    ``#define N 10`` turns ``N`` into ``"10"``; chains (``#define M N``) and
    signed bodies resolve too, cycles and non-integer bodies give ``None``.
    Only whole-identifier expressions expand: ``N + 1`` stays unevaluated so
    the bounds checker never guesses at arithmetic.

    ``active`` optionally replaces the plain dict lookup with a liveness
    filter: it receives each identifier along the chain and returns the
    macro still in scope there, or ``None``.  A hop through a dead macro
    (``#define M N`` then ``#undef N``) stops the walk, matching how the
    preprocessor leaves ``N`` unexpanded after its ``#undef``.
    """
    s = str(expr or "").strip()
    seen = set()
    for _ in range(max_hops):
        if not s.isidentifier():
            break
        if s in seen:
            return None
        seen.add(s)
        if active is not None:
            macro = active(s)
        else:
            macro = macros.get(s) if macros else None
        if macro is None or macro.is_function:
            return None
        s = (macro.body or "").strip()
    return s if _ARRAY_INDEX_RE.match(s) else None



def _array_symbol_at(parser, token_idx, name, use_offset):
    """Resolve ``name`` to the nearest visible array declaration.

    Walks the lexical scope chain first so shadowed arrays use the right
    size.  A visible non-array declaration stops the search: an inner
    ``int *a`` must not be checked against an outer ``int a[10]``.
    """
    scope = None
    if token_idx < len(parser.token_scope):
        scope = parser.token_scope[token_idx]
    while scope is not None:
        visible = [sym for sym in scope.by_name.get(name, ())
                   if sym.name_offset < use_offset]
        if visible:
            latest = visible[-1]
            for sym in visible[1:]:
                if sym.name_offset > latest.name_offset:
                    latest = sym
            if latest.array_sizes or (
                    latest.array_size is not None and latest.array_size >= 0):
                return latest
            return None
        scope = scope.parent
    visible = []
    for sym in parser.by_name.get(name, ()):
        if sym.name_offset >= use_offset:
            continue
        sc = sym.scope
        if sc is None or sc.kind == "type":
            continue
        if not (sc.start <= use_offset <= sc.end):
            continue
        visible.append(sym)
    if not visible:
        return None
    latest = visible[-1]
    for sym in visible[1:]:
        if sym.name_offset > latest.name_offset:
            latest = sym
    if latest.array_sizes or (
            latest.array_size is not None and latest.array_size >= 0):
        return latest
    return None


_UNEVALUATED_KEYWORDS = frozenset(
    ("sizeof", "alignof", "decltype", "typeid", "noexcept"))


def _unevaluated_brackets(tokens, text):
    """Indices of ``[`` tokens inside an unevaluated operand.

    ``sizeof(a[10])`` never evaluates the subscript, so an out-of-bounds
    index there is legal C++ and must not be reported.  The flag is set by
    ``(`` directly after an unevaluated keyword and inherited by every
    bracket nested inside it.
    """
    # Most buffers contain none of these keywords at all: a C-level
    # substring scan then skips the whole per-token pass.
    if not any(kw in text for kw in _UNEVALUATED_KEYWORDS):
        return set()
    out = set()
    stack = []
    for idx, tok in enumerate(tokens):
        if tok.kind != "op":
            continue
        s = text[tok.start:tok.end]
        if s in "([{":
            uneval = bool(stack) and stack[-1]
            if idx > 0:
                prev = tokens[idx - 1]
                if prev.kind == "kw" and \
                        text[prev.start:prev.end] in _UNEVALUATED_KEYWORDS:
                    uneval = True
            stack.append(uneval)
        elif s in ")]}":
            if stack:
                stack.pop()
            continue
        if s == "[" and stack and stack[-1]:
            out.add(idx)
    return out


def _is_unary_amp(tokens, text, amp_idx):
    """Heuristic: is the ``&`` token at ``amp_idx`` a unary address-of?

    ``&a[10]`` (one-past-the-end address) is legal while ``x & a[10]``
    evaluates the subscript.  An identifier/number/keyword operand right
    before ``&`` means binary; anything else (or nothing) reads as unary.
    """
    if amp_idx <= 0:
        return True
    prev = tokens[amp_idx - 1]
    if prev.kind == "kw":
        return True
    if prev.kind != "op":
        return False
    return text[prev.start:prev.end] in (
        "=", "(", "[", "{", ",", ";", ":", "?", "!", "+", "-", "*", "/",
        "%", "^", "|", "~", "<", ">", "<<", ">>", "&&", "||", "==", "!=",
        "<=", ">=", "->", "::")


def _array_bounds_diags(text, tokens, parser, start_index=0):
    """Check for constant-index out-of-bounds array access.

    ``start_index`` lets an incremental re-analysis skip the unchanged
    prefix: diagnostics for earlier tokens cannot be affected by a later
    edit, so only the statement containing the edit onwards is rechecked.
    """
    diags = []
    decl_brackets = getattr(parser, "array_decl_brackets", None) or ()
    # Macro-as-size lookups honour ``#undef`` region liveness: the parser's
    # ``_active_macro`` only yields definitions written before the use
    # offset and not ended by an earlier ``#undef``.
    active_macro = getattr(parser, "_active_macro", None)
    match_dict = parser.match
    handled = set()
    uneval = _unevaluated_brackets(tokens, text)

    for idx in range(max(0, start_index), len(tokens)):
        tok = tokens[idx]
        if idx in handled or idx in decl_brackets:
            continue
        if tok.kind != "op":
            continue
        s = text[tok.start:tok.end]
        if s != "[":
            continue
        # Check if this is an array access: look back for the array name
        if idx == 0:
            continue
        prev_tok = tokens[idx - 1]
        if prev_tok.kind != "id":
            continue
        # ``obj.a[10]`` is a member access, not the standalone array ``a``.
        # Resolving it through the lexical scope can pick an unrelated
        # global array and produce a false positive, so leave member arrays
        # to the semantic engines.
        if idx >= 2:
            before = text[tokens[idx - 2].start:tokens[idx - 2].end]
            if before in (".", "->"):
                continue
            if before == "&" and _is_unary_amp(tokens, text, idx - 2):
                # ``&a[size]`` (address one past the end) is legal, but
                # ``&a[size + 1]`` is not; only exact one-past-end passes.
                address_of = True
            else:
                address_of = False
        else:
            address_of = False
        # ``sizeof a[10]`` without parentheses is unevaluated too.
        if idx in uneval or (idx >= 2 and tokens[idx - 2].kind == "kw" and
                             text[tokens[idx - 2].start:tokens[idx - 2].end]
                             in _UNEVALUATED_KEYWORDS):
            continue
        array_name = text[prev_tok.start:prev_tok.end]
        sym = _array_symbol_at(parser, idx, array_name, tok.start)
        if sym is None:
            continue
        sizes = getattr(sym, "array_sizes", None)
        if not sizes:
            if sym.array_size is None or sym.array_size < 0:
                continue
            sizes = [sym.array_size]

        # Walk the whole ``a[i][j]`` chain so every known dimension is
        # checked, not just the first bracket.
        open_idx = idx
        dim = 0
        while dim < len(sizes) and open_idx in match_dict:
            close_idx = match_dict[open_idx]
            if close_idx <= open_idx + 1:
                break
            handled.add(open_idx)
            bracket_tok = tokens[open_idx]
            size = sizes[dim]
            index_expr = "".join(
                text[tokens[k].start:tokens[k].end]
                for k in range(open_idx + 1, close_idx)).strip()
            # A bare macro identifier expands to its integer body so
            # ``a[N]`` is checked the same way as ``a[10]`` — but only
            # through a definition active at this subscript's offset.
            index_src = _expand_int_macro(
                index_expr, parser.macros,
                active=(lambda name: active_macro(name, bracket_tok.start))
                if active_macro is not None else None)
            if index_src is None:
                index_src = index_expr
            if size is not None and size >= 0 and \
                    _ARRAY_INDEX_RE.match(index_src):
                index_val = _parse_int_literal(index_src)
                if index_val is not None and \
                        (index_val < 0 or index_val >= size) and \
                        not (address_of and index_val == size):
                    _diag(
                        diags, bracket_tok.start, bracket_tok.line,
                        bracket_tok.col, "error",
                        u"Array subscript out of bounds: index %d exceeds "
                        u"size %d" % (index_val, size),
                        u"数组下标越界：索引 %d 超出大小 %d"
                        % (index_val, size),
                        "array-bounds")
            next_idx = close_idx + 1
            if next_idx < len(tokens) and \
                    text[tokens[next_idx].start:tokens[next_idx].end] == "[":
                open_idx = next_idx
                dim += 1
            else:
                break
    return diags


def _pp_diags(text, tokens):
    """Cheap preprocessor diagnostics for the instant-check path.

    The structural parser collects the same problems, but basic checks must
    stay fast on large files, so this scans only the ``pp`` tokens.
    """
    diags = []
    if_stack = []
    for tok in tokens:
        if tok.kind != "pp":
            continue
        raw = text[tok.start:tok.end]
        body = raw.lstrip()
        if body.startswith("#"):
            body = body[1:].lstrip()
        m = re.match(r"include\s*([<\"])([^>\"\r\n]*)([>\"]?)", body)
        if m:
            opener, closer = m.group(1), m.group(3)
            want = ">" if opener == "<" else '"'
            if closer != want:
                _diag(diags, tok.start, tok.line, tok.col, "error",
                      u"Malformed #include: missing closing '%s'" % want,
                      u"#include 缺少结尾的 '%s'" % want,
                      "malformed-include")
            continue
        m = re.match(r"(if|ifdef|ifndef)\b", body)
        if m:
            if_stack.append(tok.line)
            continue
        m = re.match(r"endif\b", body)
        if m:
            if if_stack:
                if_stack.pop()
            else:
                _diag(diags, tok.start, tok.line, tok.col, "warning",
                      u"#endif without a matching #if",
                      u"多余的 #endif（没有对应的 #if）", "extra-endif")
    for line in if_stack:
        _diag(diags, 0, line, 0, "warning",
              u"Unterminated #if block: missing #endif",
              u"#if 块未闭合：缺少 #endif", "unterminated-if")
    return diags


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def _clone_scope(scope, memo):
    """Copy a Scope using ``memo``; closed scopes are shared, not copied.

    A hand-written clone is dramatically cheaper than ``copy.deepcopy`` on
    the thousands of small ``__slots__`` objects in a parser snapshot, while
    the memo keeps shared references (global scope, symbol scopes, type
    scopes, token scopes) aliased exactly as in the original graph.

    A scope that has been popped from the parser stack (``close_index``
    set) is immutable: its end offset is final, its symbols' end offsets are
    finalized when it closes (see ``_build``), and new symbols/scopes are
    only ever added to scopes that are still open.  The snapshot can
    therefore share it instead of deep-copying the whole prefix graph --
    only the handful of open scopes on the stack need real copies.
    """
    key = id(scope)
    hit = memo.get(key)
    if hit is not None:
        return hit
    if scope.close_index >= 0:
        memo[key] = scope
        return scope
    new = Scope(scope.kind, scope.name, scope.start, scope.end, None)
    memo[key] = new
    new.parent = _clone_scope(scope.parent, memo) if \
        scope.parent is not None else None
    # Inline the shareability check: a closed child/symbol is returned
    # as-is by the recursive helpers, but the call overhead itself is the
    # dominant cost when thousands of them are already immutable.
    new.children = [c if c.close_index >= 0 else _clone_scope(c, memo)
                    for c in scope.children]
    new.symbols = [_maybe_clone_symbol(s, memo) for s in scope.symbols]
    by_name = {}
    for name, syms in scope.by_name.items():
        by_name[name] = [_maybe_clone_symbol(s, memo) for s in syms]
    new.by_name = by_name
    new.open_index = scope.open_index
    new.close_index = scope.close_index
    new.base_types = list(scope.base_types)
    return new


def _symbol_is_shared(sym):
    """True when a symbol can be shared by a snapshot (see _clone_symbol)."""
    return (sym.scope is not None and sym.scope.close_index >= 0 and
            (sym.target_scope is None or
             sym.target_scope.close_index >= 0))


def _maybe_clone_symbol(sym, memo):
    if _symbol_is_shared(sym):
        return sym
    return _clone_symbol(sym, memo)


def _clone_symbol(sym, memo):
    key = id(sym)
    hit = memo.get(key)
    if hit is not None:
        return hit
    if _symbol_is_shared(sym):
        # Same immutability argument as _clone_scope: a symbol living in a
        # closed scope cannot change any more.
        memo[key] = sym
        return sym
    new = Symbol(sym.name, sym.kind, sym.type, sym.signature, sym.offset,
                 sym.name_offset, sym.line, sym.col, None, sym.is_definition,
                 None, None, sym.end_offset, sym.array_size, sym.array_sizes)
    memo[key] = new
    new.scope = _clone_scope(sym.scope, memo) if \
        sym.scope is not None else None
    new.params = [_clone_symbol(p, memo) for p in sym.params]
    new.target_scope = (_clone_scope(sym.target_scope, memo)
                        if sym.target_scope is not None else None)
    return new


def _clone_macro(macro):
    """Independent copy of a ``Macro`` for checkpoint snapshots.

    The live parser mutates ``#undef`` bookkeeping in place
    (``undefined_at``), so a snapshot sharing the object would silently
    adopt the *continuing* parse's undef offsets -- a dead zone from the
    previous text revision resurrected into the resumed one.
    """
    return ca_types.Macro(macro.name, macro.params, macro.body,
                          macro.is_function, macro.offset, macro.line,
                          macro.col, macro.undefined_at)


class _Parser(object):
    """Tolerant structural parser over the FastEngine token stream."""

    def __init__(self, text, tokens, line_starts, match=None):
        self.text = text
        self.tokens = tokens
        self.n = len(tokens)
        self.line_starts = line_starts
        # Token spelling, sliced once: the parser asks for it hundreds of
        # thousands of times per full parse, and each slice allocates.
        self._tok_text = [text[t.start:t.end] for t in tokens]
        # Matched bracket pairs; the caller already has them from the lexer
        # tier's single _bracket_scan pass on the full path.
        self.match = match if match is not None else {}
        self.array_decl_brackets = set()
        self.token_scope = [None] * self.n
        self.scopes = []
        self.global_scope = Scope("global", "", 0, len(text), None)
        self.scopes.append(self.global_scope)
        self.symbols = []
        self.by_name = {}
        self.type_scopes = {}
        self.type_names = set(KNOWN_TYPES)
        # #define 出过的宏名：`#define ll long long` 后，ll 用作参数类型
        # 的原型不能因参数无类型词而被当成函数风格初始化。
        self.macro_names = set()
        self.macros = {}
        # Define/undef intervals in file order: (name, Macro, dead_offset).
        # Query-time views (completion, member lookup) filter these by
        # cursor offset so a define -> use -> #undef window stays live.
        self.macro_events = []
        # Memoised alias map (name -> alias type).  Only ``alias``-kind
        # symbols change its result, so it is invalidated there instead of
        # being rebuilt per declaration.
        self._alias_cache = None
        self.includes = []
        self.using_std = False
        self.diags = []
        self._pp_if_stack = []
        # A type definition can be followed by declarators in the same
        # statement (`struct P { ... } p;`): the stack remembers the open
        # type scope + its statement start, and `_pending_type` carries the
        # just-closed one to the terminating ';'.
        self._type_ctx_stack = []
        self._pending_type = None
        self.checkpoint = None
        self.checkpoints = []
        if match is None:
            self._compute_matches()

    # -- small helpers -----------------------------------------------------

    def _text(self, idx):
        return self._tok_text[idx]

    def _alias_map(self):
        if self._alias_cache is not None:
            return self._alias_cache
        out = self._build_alias_map()
        self._alias_cache = out
        return out

    def _build_alias_map(self):
        """One ``by_name`` pass collecting each name's latest alias type.

        Split from ``_alias_map`` so regression tests can count actual
        rebuilds deterministically instead of inferring them from timings.
        """
        out = {}
        for name, symbols in self.by_name.items():
            for sym in reversed(symbols):
                if sym.kind == "alias":
                    out[name] = sym.type
                    break
        return out

    def _tok(self, idx):
        return self.tokens[idx]

    def _active_scope(self, scope):
        while scope is not None and scope.kind == "initializer" and \
                scope.parent is not None:
            scope = scope.parent
        return scope or self.global_scope

    def _compute_matches(self):
        stack = []
        pairs = {")": "(", "]": "[", "}": "{"}
        for i, tok in enumerate(self.tokens):
            if tok.kind != "op":
                continue
            s = self.text[tok.start:tok.end]
            if s in "([{":
                stack.append((s, i))
            elif s in ")]}":
                if stack and stack[-1][0] == pairs[s]:
                    _, j = stack.pop()
                    self.match[i] = j
                    self.match[j] = i

    def _split_top_level(self, start, end, separators):
        """Split token range on separators at bracket/template depth zero."""
        parts = []
        part_start = start
        paren = bracket = brace = angle = 0
        for i in range(start, end):
            s = self._tok_text[i]
            if s == "(":
                paren += 1
            elif s == ")":
                paren = max(0, paren - 1)
            elif s == "[":
                bracket += 1
            elif s == "]":
                bracket = max(0, bracket - 1)
            elif s == "{":
                brace += 1
            elif s == "}":
                brace = max(0, brace - 1)
            elif s == "<":
                angle += 1
            elif s == ">":
                angle = max(0, angle - 1)
            elif s == ">>":
                angle = max(0, angle - 2)
            if paren == 0 and bracket == 0 and brace == 0 and angle == 0 and \
                    s in separators:
                parts.append((part_start, i))
                part_start = i + 1
        parts.append((part_start, end))
        return parts

    def _inside_brackets(self, k, lo, hi):
        """True when token ``k`` sits inside a matched bracket pair."""
        j = k - 1
        while j >= lo:
            if self._tok_text[j] in "([{":
                close = self.match.get(j)
                if close is not None and k < close < hi:
                    return True
            j -= 1
        return False

    def _find_angle_close(self, open_idx, end):
        depth = 0
        for i in range(open_idx, end):
            s = self._tok_text[i]
            if s == "<":
                depth += 1
            elif s == ">":
                depth -= 1
            elif s == ">>":
                depth -= 2
            if depth <= 0:
                return i
        return -1

    def _name_after_keyword(self, keyword_idx, end):
        i = keyword_idx + 1
        if self._tok_text[keyword_idx] == "enum" and i < end and \
                self._tok_text[i] == "class":
            i += 1
        while i < end:
            s = self._tok_text[i]
            tok = self.tokens[i]
            if tok.kind == "id" and s not in ("final", "class", "struct"):
                return i
            if s in ("{", ":", ";", "("):
                return -1
            i += 1
        return -1

    # -- symbol creation ---------------------------------------------------

    def _add_symbol(self, scope, name, kind, type_text, signature, offset,
                    name_offset, line, col, is_definition=False, params=None,
                    target_scope=None, end_offset=None, array_size=None,
                    array_sizes=None):
        if not name:
            return None
        sym = Symbol(name, kind, type_text, signature, offset, name_offset,
                     line, col, scope, is_definition, params, target_scope,
                     end_offset, array_size, array_sizes)
        scope.add(sym)
        self.symbols.append(sym)
        self.by_name.setdefault(name, []).append(sym)
        if kind == "alias":
            # A new alias can change what earlier macro-typed declarations
            # resolve to, so the memoised map must be rebuilt.
            self._alias_cache = None
        if kind in ("type", "enum") and target_scope is not None:
            self.type_scopes[name] = target_scope
        return sym

    def _active_macro(self, name, at):
        """The macro ``name`` whose definition interval covers ``at``.

        ``macro_events`` records every definition as a half-open interval
        ``[define_offset, closing_offset)``; the closing offset is the
        ``#undef`` or redefinition that ended it, ``None`` while still
        open.  ``self.macros`` only keeps the file's *last* definition, so
        a use inside an earlier window (``#define N 10`` / ``a[N]`` /
        ``#undef N`` / ``#define N 20`` / ``b[N]``) must resolve against
        the definition live at its own offset, not against the surviving
        dict entry.
        """
        for (ev_name, ev_macro, dead_off) in self.macro_events:
            if ev_name != name:
                continue
            if ev_macro.offset <= at and (dead_off is None or
                                          at < dead_off):
                return ev_macro
        return None

    # -- main build --------------------------------------------------------

    def build(self, capture_at=None, capture_every=0):
        """Parse the whole token stream.

        ``capture_at`` optionally records a *deep-copied* snapshot of the
        parser state just before token ``capture_at`` is consumed.  The
        snapshot lets a later, slightly edited buffer resume parsing from
        that token instead of rebuilding the entire symbol table.

        ``capture_every`` additionally records a snapshot at every N-th
        token, so an edit anywhere in the buffer has a snapshot at or
        before it to resume from (a single tail snapshot is useless once
        the edit shifts the offsets of every later token).
        """
        self.checkpoint = None
        self.checkpoints = []
        return self._build(0, [self.global_scope], 0, 0, capture_at,
                           capture_every)

    def build_from(self, start, stack, stmt_start, paren_depth,
                   capture_at=None, capture_every=0):
        """Continue parsing at ``start`` from a captured prefix state."""
        self.checkpoint = None
        self.checkpoints = []
        return self._build(start, list(stack), stmt_start, paren_depth,
                           capture_at, capture_every)

    def _capture(self, index, stack, stmt_start, paren_depth):
        """Snapshot the state after consuming tokens ``0 .. index - 1``.

        Only the parser's symbol/scope graph is copied.  ``text`` and
        ``tokens`` stay shared (the caller passes the new ones when the
        snapshot is resumed).  A memoised hand-written clone keeps aliasing
        between scopes, symbols and the lookup tables intact, so resuming
        can never mutate the analysis the snapshot came from -- without the
        huge cost of a generic ``copy.deepcopy``.
        """
        memo = {}
        global_scope = _clone_scope(self.global_scope, memo)
        new_stack = tuple(_clone_scope(s, memo) for s in stack)
        new_scopes = [s if s.close_index >= 0 else _clone_scope(s, memo)
                      for s in self.scopes]
        new_symbols = [_maybe_clone_symbol(s, memo) for s in self.symbols]
        new_by_name = {}
        for name, syms in self.by_name.items():
            new_by_name[name] = [_maybe_clone_symbol(s, memo) for s in syms]
        new_type_scopes = {}
        for name, sc in self.type_scopes.items():
            new_type_scopes[name] = (sc if sc.close_index >= 0
                                     else _clone_scope(sc, memo))
        # ``token_scope`` is a flat list of Scope references that ``_build``
        # only ever *replaces* by index (``self.token_scope[i] = ...``); no
        # entry is mutated in place.  ``from_checkpoint`` copies the list
        # before resuming, so the snapshot can share the slice verbatim
        # instead of re-resolving 12k entries through ``_clone_scope``
        # (6.5ms -> 0.07ms per keystroke).  Every Scope reachable from the
        # prefix is already cloned by the loops above, so aliasing stays
        # exactly as before.
        new_token_scope = self.token_scope[:index]
        # Macros are cloned too: the continuing parse mutates
        # ``undefined_at`` in place when it replays an ``#undef``, and a
        # shared object would smuggle that dead-zone offset into any later
        # resume of this snapshot.  Events must reference the same clones
        # so the interval history and the dict stay one consistent world.
        macro_clones = {}

        def _macro_clone(m):
            clone = macro_clones.get(id(m))
            if clone is None:
                clone = _clone_macro(m)
                macro_clones[id(m)] = clone
            return clone

        new_macros = dict((n, _macro_clone(m))
                          for n, m in self.macros.items())
        new_macro_events = [
            (ev_name, _macro_clone(ev_macro), dead_off)
            for (ev_name, ev_macro, dead_off) in self.macro_events]
        self.checkpoint = {
            "index": index,
            "stack": new_stack,
            "stmt_start": stmt_start,
            "paren_depth": paren_depth,
            "global_scope": global_scope,
            "scopes": new_scopes,
            "symbols": new_symbols,
            "by_name": new_by_name,
            "type_scopes": new_type_scopes,
            "type_names": set(self.type_names),
            "macro_names": set(self.macro_names),
            "macros": new_macros,
            "macro_events": new_macro_events,
            "includes": list(self.includes),
            "using_std": self.using_std,
            # Diagnostic objects are immutable once created; copying the
            # list is enough to keep later appends out of the snapshot.
            "diags": list(self.diags),
            "array_decl_brackets": set(self.array_decl_brackets),
            "token_scope": new_token_scope,
            "pp_if_stack": list(self._pp_if_stack),
            "type_ctx_stack": [(_clone_scope(sc, memo), hdr)
                               for (sc, hdr) in self._type_ctx_stack],
            "pending_type": ((_clone_scope(self._pending_type[0], memo),
                              self._pending_type[1])
                             if self._pending_type is not None else None),
        }
        self.checkpoints.append(self.checkpoint)

    @classmethod
    def from_checkpoint(cls, text, tokens, line_starts, cp, match=None,
                         tok_text=None):
        """Create a parser initialised from a captured prefix snapshot.

        ``tok_text`` optionally supplies the token spellings in ``tokens``
        order.  The caller reuses the previous revision's prefix spellings,
        which are byte-identical, instead of re-slicing every token.
        """
        p = cls.__new__(cls)
        p.text = text
        p.tokens = tokens
        p.n = len(tokens)
        p.line_starts = line_starts
        if tok_text is not None and len(tok_text) == len(tokens):
            p._tok_text = tok_text
        else:
            p._tok_text = [text[t.start:t.end] for t in tokens]
        p.match = match if match is not None else {}
        p.checkpoint = None
        p.checkpoints = []
        p.array_decl_brackets = cp["array_decl_brackets"]
        prefix_scope = cp["token_scope"]
        p.token_scope = list(prefix_scope) + [None] * (p.n - len(prefix_scope))
        p.scopes = cp["scopes"]
        p.global_scope = cp["global_scope"]
        # 克隆出的 global_scope.end 仍是旧文本长度；全量路径在 __init__ 里
        # 用 len(text) 构造 global scope，而 _build 收尾只更新 stack[1:]，
        # 所以这里必须显式按新文本刷新，否则全局符号 end_offset 陈旧，
        # _array_symbol_at 会因为 use_offset > scope.end 漏掉全局数组。
        p.global_scope.end = len(text)
        p.symbols = cp["symbols"]
        p.by_name = cp["by_name"]
        p.type_scopes = cp["type_scopes"]
        p.type_names = cp["type_names"]
        p.macro_names = cp["macro_names"]
        p.macros = cp["macros"]
        p.macro_events = cp["macro_events"]
        p._alias_cache = None
        p.includes = cp["includes"]
        p.using_std = cp["using_std"]
        p.diags = cp["diags"]
        p._pp_if_stack = cp["pp_if_stack"]
        p._type_ctx_stack = list(cp.get("type_ctx_stack") or [])
        p._pending_type = cp.get("pending_type") or None
        # Bracket pairs come from the caller's fresh full scan when given
        # (matches spanning the edit boundary may have changed).
        if match is None:
            p._compute_matches()
        return p, cp["stack"], cp["stmt_start"], cp["paren_depth"], cp["index"]

    def _build(self, i, stack, stmt_start, paren_depth, capture_at=None,
               capture_every=0):
        # Snapshot indices, in ascending order.  ``i`` only ever advances by
        # one, so an exact-index comparison keeps the old semantics.
        targets = []
        if capture_at is not None:
            targets.append(capture_at)
        if capture_every:
            k = ((i // capture_every) + 1) * capture_every
            while k < self.n:
                if k != capture_at:
                    targets.append(k)
                k += capture_every
        targets = sorted(set(t for t in targets if t >= i))
        ti = 0
        captured_target = False
        tokens = self.tokens
        tok_text = self._tok_text
        token_scope = self.token_scope
        n_tok = self.n
        _active_scope = self._active_scope
        while i < n_tok:
            if ti < len(targets) and i == targets[ti]:
                self._capture(i, stack, stmt_start, paren_depth)
                if capture_at is not None and i == capture_at:
                    captured_target = True
                ti += 1
            tok = tokens[i]
            s = tok_text[i]
            scope = stack[-1]
            active = (scope if scope.kind != "initializer"
                      else _active_scope(scope))

            if tok.kind == "pp":
                token_scope[i] = active
                self._parse_pp(tok, active)
                stmt_start = i + 1
                i += 1
                continue

            if s == "(":
                paren_depth += 1
            elif s == ")":
                paren_depth = max(0, paren_depth - 1)

            if s == "{":
                child = self._open_brace(i, stmt_start, scope)
                if child.kind in ("type", "enum"):
                    self._type_ctx_stack.append((child, stmt_start))
                elif child.kind != "initializer":
                    # A real block (function, control, namespace...) ends
                    # the "declarators after a type body" window.
                    self._pending_type = None
                if child.kind == "initializer":
                    token_scope[i] = active
                    stack.append(child)
                else:
                    token_scope[i] = child
                    stack.append(child)
                    stmt_start = i + 1
                i += 1
                continue

            if s == "}":
                if len(stack) > 1:
                    closed = stack.pop()
                    closed.end = tok.end
                    closed.close_index = i
                    # Finalize the end offset of every symbol in the closed
                    # scope now: checkpoints share closed scopes, so the
                    # end-of-build pass must never mutate them afterwards.
                    for sym in closed.symbols:
                        if sym.end_offset is None:
                            sym.end_offset = closed.end
                    if closed.kind == "initializer":
                        token_scope[i] = self._active_scope(stack[-1])
                    else:
                        token_scope[i] = stack[-1]
                        stmt_start = i + 1
                        if closed.kind in ("type", "enum") and \
                                self._type_ctx_stack and \
                                self._type_ctx_stack[-1][0] is closed:
                            header_start = self._type_ctx_stack.pop()[1]
                            self._pending_type = (closed, header_start)
                        else:
                            self._pending_type = None
                else:
                    token_scope[i] = self.global_scope
                i += 1
                continue

            if s == ":" and paren_depth == 0:
                # Access specifiers, case labels and goto labels are not
                # declarations; start a fresh statement after them.
                reset = False
                if i > 0 and tok_text[i - 1] in ("public", "private",
                                                    "protected"):
                    reset = True
                elif any(tok_text[k] in ("case", "default")
                         for k in range(stmt_start, i)):
                    reset = True
                elif i == stmt_start + 1 and \
                        self.tokens[stmt_start].kind == "id":
                    reset = True
                if reset:
                    stmt_start = i + 1
                token_scope[i] = active
                i += 1
                continue

            if s == ";" and paren_depth == 0:
                if i > stmt_start:
                    if self._pending_type is not None:
                        self._parse_after_type(stmt_start, i, active)
                    else:
                        self._parse_statement(stmt_start, i, active)
                self._pending_type = None
                stmt_start = i + 1
                token_scope[i] = active
                i += 1
                continue

            if s in ("for", "if", "while", "switch") and \
                    i + 1 < n_tok and tok_text[i + 1] == "(":
                self._parse_control(i, active)

            token_scope[i] = active
            i += 1

        for sc in stack[1:]:
            sc.end = len(self.text)
        for sym in self.symbols:
            if sym.end_offset is None:
                sym.end_offset = sym.scope.end if sym.scope else len(self.text)
        if self._pp_if_stack:
            line = self._pp_if_stack[-1]
            _diag(self.diags, 0, line, 0, "warning",
                  u"Unterminated #if block: missing #endif",
                  u"#if 块未闭合：缺少 #endif", "unterminated-if")
        if capture_at is not None and not captured_target:
            # ``capture_at`` was never reached (it lies before the resume
            # point or past the end of the stream): snapshot the state
            # after the whole stream was consumed.
            self._capture(self.n, stack, stmt_start, paren_depth)

    # -- braces and headers ------------------------------------------------

    def _open_brace(self, i, stmt_start, parent):
        parent = self._active_scope(parent)
        header_start = stmt_start
        # Skip a leading template<...> clause and make its parameters visible.
        if header_start + 1 < i and self._tok_text[header_start] == "template" and \
                self._tok_text[header_start + 1] == "<":
            gt = self._find_angle_close(header_start + 1, i)
            if gt > 0:
                self._parse_template_params(header_start + 2, gt, parent)
                header_start = gt + 1
        header = list(range(header_start, i))

        # namespace / extern "C" ---------------------------------------
        ns_idx = -1
        for j in header:
            if self._tok_text[j] == "namespace":
                ns_idx = j
        if ns_idx >= 0:
            name_idx = self._name_after_keyword(ns_idx, i)
            name = self._tok_text[name_idx] if name_idx >= 0 else ""
            scope = Scope("namespace", name, self.tokens[i].start,
                          self.tokens[i].end, parent)
            parent.children.append(scope)
            self.scopes.append(scope)
            if name:
                tok = self.tokens[name_idx]
                self._add_symbol(parent, name, "namespace", "namespace",
                                 "namespace " + name, tok.start, tok.start,
                                 tok.line, tok.col, True, target_scope=scope)
            return scope

        if header and self._tok_text[header[0]] == "extern" and \
                any(self.tokens[j].kind == "str" for j in header):
            scope = Scope("namespace", 'extern "C"',
                          self.tokens[i].start, self.tokens[i].end, parent)
            parent.children.append(scope)
            self.scopes.append(scope)
            return scope

        # class / struct / union / enum --------------------------------
        type_idx = -1
        type_kw = None
        for j in header:
            s = self._tok_text[j]
            if s == "enum":
                type_idx = j
                type_kw = s
                break
            if s in ("class", "struct", "union"):
                type_idx = j
                type_kw = s
        if type_idx >= 0:
            name_idx = self._name_after_keyword(type_idx, i)
            name = self._tok_text[name_idx] if name_idx >= 0 else ""
            # Reject "struct Foo f() {" (a return type, not a definition).
            if name_idx >= 0 and name_idx + 1 < i:
                after = self._tok_text[name_idx + 1]
                if after not in (":", "final", "{", ";"):
                    type_idx = -1
            if type_idx >= 0:
                kind = "enum" if type_kw == "enum" else "type"
                scope = Scope(kind, name, self.tokens[i].start,
                              self.tokens[i].end, parent)
                parent.children.append(scope)
                self.scopes.append(scope)
                if name:
                    self.type_names.add(name)
                    tok = self.tokens[name_idx]
                    self._add_symbol(
                        parent, name, kind, type_kw,
                        "%s %s" % (type_kw, name), tok.start, tok.start,
                        tok.line, tok.col, True, target_scope=scope)
                    # base classes
                    colon = -1
                    for j in range(name_idx + 1, i):
                        if self._tok_text[j] == ":":
                            colon = j
                            break
                    if colon >= 0:
                        for (a, b) in self._split_top_level(colon + 1, i, (",")):
                            ids = [self._tok_text[k] for k in range(a, b)
                                   if self.tokens[k].kind == "id"]
                            if ids:
                                scope.base_types.append(ids[-1])
                if kind == "enum":
                    self._parse_enum_body(i, scope)
                return scope

        # function / lambda --------------------------------------------
        info = self._find_function_header(header_start, i)
        if info is not None:
            name = info["name"]
            name_idx = info["name_idx"]
            is_ctor = info.get("is_ctor", False)
            ret = info.get("return_type", "")
            params = self._parse_params(info["open"], info["close"], None)
            param_text = ", ".join(p.signature for p in params)
            if is_ctor:
                sig = "%s(%s)" % (name, param_text)
                ret = name.lstrip("~")
            else:
                sig = ("%s %s(%s)" % (ret, name, param_text)).strip()
            tok = self.tokens[name_idx]
            kind = "method" if parent.kind == "type" else "function"
            scope = Scope("function", name, self.tokens[i].start,
                          self.tokens[i].end, parent)
            parent.children.append(scope)
            self.scopes.append(scope)
            if not name.startswith("<"):
                self._add_symbol(parent, name, kind, ret, sig, tok.start,
                                 tok.start, tok.line, tok.col, True,
                                 params=params, target_scope=scope)
            for p in params:
                p.scope = scope
                scope.add(p)
                self.symbols.append(p)
                self.by_name.setdefault(p.name, []).append(p)
            return scope

        # brace initialisation: keep the enclosing statement alive ------
        prev = self._tok_text[i - 1] if i > 0 else ""
        initializer = prev in ("=", ",", "(", "[", "return", ":")
        if not initializer and header:
            # "Foo x{1, 2}" and nested braced initialisers.
            if all(self._tok_text[j] not in (";", "}", ")") for j in header) \
                    and not any(self._tok_text[j] in
                                ("if", "for", "while", "switch", "else",
                                 "do", "try", "catch")
                                for j in header):
                if self._tok_text[header[-1]] not in ("do", "else", "try"):
                    initializer = True
        if initializer:
            scope = Scope("initializer", "", self.tokens[i].start,
                          self.tokens[i].end, parent)
            parent.children.append(scope)
            return scope

        scope = Scope("block", "", self.tokens[i].start,
                      self.tokens[i].end, parent)
        parent.children.append(scope)
        self.scopes.append(scope)
        return scope

    def _find_function_header(self, start, brace):
        # A constructor initializer list starts after a top-level ':'.  The
        # real parameter list is before it, so ignore later parentheses.
        # One incremental depth scan over the header: the old
        # _top_level_at(start, k) per ':' was O(header^2), which dominated
        # brace handling on long signatures.  '::' is scope, not a
        # constructor colon.
        limit = brace
        depth = 0
        for k in range(start, brace):
            s = self._tok_text[k]
            if s in ("(", "[", "{"):
                depth += 1
            elif s in (")", "]", "}"):
                depth = max(0, depth - 1)
            elif s == ":" and depth == 0 and \
                    (k == start or self._tok_text[k - 1] != ":") and \
                    (k + 1 >= brace or self._tok_text[k + 1] != ":"):
                limit = k
                break
        brace = limit
        if brace <= start:
            return None

        # lambda: [capture](params) { ... }
        if brace - 1 >= start and self._tok_text[brace - 1] == "]":
            for j in range(brace - 2, start - 1, -1):
                if self._tok_text[j] == ")" and j in self.match and \
                        self.match[j] >= start:
                    return {"name": "<lambda>", "name_idx": j,
                            "open": self.match[j], "close": j,
                            "return_type": "", "is_ctor": False}
            return {"name": "<lambda>", "name_idx": brace - 1,
                    "open": brace, "close": brace,
                    "return_type": "", "is_ctor": False}

        for j in range(brace - 1, start - 1, -1):
            if self._tok_text[j] != ")" or j not in self.match:
                continue
            open_idx = self.match[j]
            if open_idx < start:
                continue
            prev = open_idx - 1
            if prev < start:
                continue
            prev_s = self._tok_text[prev]
            if prev_s in CONTROL_KEYWORDS or prev_s in (
                    "if", "for", "while", "switch", "catch", "return"):
                continue
            # operator() / operator[] name: "operator ( ) (params)"
            name = None
            name_idx = -1
            if prev_s == ")" and prev - 2 >= start and \
                    self._tok_text[prev - 1] == "(" and \
                    self._tok_text[prev - 2] == "operator":
                name = "operator()"
                name_idx = prev - 2
            elif prev_s == "]" and prev - 2 >= start and \
                    self._tok_text[prev - 1] == "[" and \
                    self._tok_text[prev - 2] == "operator":
                name = "operator[]"
                name_idx = prev - 2
            elif prev_s == "operator":
                name = "operator"
                name_idx = prev
            elif self.tokens[prev].kind == "op" and prev_s in (
                    "+", "-", "*", "/", "%", "^", "&", "|", "~", "!", "=",
                    "<", ">", "+=", "-=", "*=", "/=", "%=", "^=", "&=",
                    "|=", "<<", ">>", "==", "!=", "<=", ">=", "&&", "||",
                    "++", "--", ",", "->*", "->"):
                # operator + ( ... )
                k = prev
                parts = []
                while k >= start and self.tokens[k].kind == "op" and \
                        self._tok_text[k] in (
                            "+", "-", "*", "/", "%", "^", "&", "|", "~",
                            "!", "=", "<", ">", "+=", "-=", "*=", "/=",
                            "%=", "^=", "&=", "|=", "<<", ">>", "==", "!=",
                            "<=", ">=", "&&", "||", "++", "--", ",", "->*",
                            "->"):
                    parts.append(self._tok_text[k])
                    k -= 1
                if k >= start and self._tok_text[k] == "operator":
                    name = "operator" + "".join(reversed(parts))
                    name_idx = k
            if name is None:
                if prev_s == ">":
                    depth = 0
                    k2 = prev
                    while k2 >= start:
                        s2 = self._tok_text[k2]
                        if s2 == ">":
                            depth += 1
                        elif s2 == ">>":
                            depth += 2
                        elif s2 == "<":
                            depth -= 1
                            if depth <= 0:
                                break
                        k2 -= 1
                    if k2 <= start:
                        continue
                    name_idx = k2 - 1
                    name = self._tok_text[name_idx]
                elif prev_s == "~" and prev - 1 >= start:
                    name_idx = prev - 1
                    name = "~" + self._tok_text[name_idx]
                elif self.tokens[prev].kind == "id":
                    name_idx = prev
                    name = prev_s
                    if prev - 1 >= start and \
                            self._tok_text[prev - 1] == "operator":
                        name = "operator " + name
                        name_idx = prev - 1
                else:
                    continue

            # A semicolon between ')' and '{' means this brace is not a body.
            bad = False
            for k in range(j + 1, brace):
                if self._tok_text[k] == ";":
                    bad = True
                    break
            if bad:
                continue

            # Return type: everything before the name, without specifiers.
            ret_parts = []
            for k in range(start, name_idx):
                s = self._tok_text[k]
                if s in ("template", "inline", "static", "constexpr",
                         "consteval", "constinit", "virtual", "explicit",
                         "friend", "extern"):
                    continue
                ret_parts.append(s)
            ret = " ".join(ret_parts).strip()
            is_ctor = False
            parent = self._active_scope(self._scope_of(start))
            if not ret and parent is not None and parent.kind == "type":
                is_ctor = True
            if name.startswith("~"):
                is_ctor = True
            return {"name": name, "name_idx": name_idx, "open": open_idx,
                    "close": j, "return_type": ret, "is_ctor": is_ctor}
        return None

    def _scope_of(self, token_idx):
        if token_idx <= 0:
            return self.global_scope
        return self.token_scope[token_idx - 1] or self.global_scope

    def _parse_params(self, open_idx, close_idx, func_scope):
        params = []
        if open_idx >= close_idx:
            return params
        for (a, b) in self._split_top_level(open_idx + 1, close_idx, (",")):
            sym = self._parse_param(a, b, func_scope)
            if sym is not None:
                params.append(sym)
        return params

    def _parse_param(self, start, end, scope):
        # Strip attributes and a default value.
        if start >= end:
            return None
        while start + 1 < end and self._tok_text[start] == "[" and \
                self._tok_text[start + 1] == "[":
            depth = 0
            k = start
            while k < end:
                if self._tok_text[k] == "[" and k + 1 < end and \
                        self._tok_text[k + 1] == "[":
                    depth += 1
                    k += 2
                    continue
                if self._tok_text[k] == "]" and k + 1 < end and \
                        self._tok_text[k + 1] == "]":
                    depth -= 1
                    k += 2
                    if depth == 0:
                        break
                    continue
                k += 1
            start = k
        original_end = end
        for (a, b) in self._split_top_level(start, end, ("=",)):
            if b < original_end:
                end = b
                break
        if start >= end:
            return None
        # Find the last identifier that is not a type name.
        name_idx = -1
        for k in range(end - 1, start - 1, -1):
            tok = self.tokens[k]
            if tok.kind != "id":
                continue
            word = self._tok_text[k]
            if word in self.type_names or word in KNOWN_TYPES:
                continue
            name_idx = k
            break
        if name_idx < 0:
            return None
        name = self._tok_text[name_idx]
        if name in KEYWORDS or name in self.type_names:
            return None
        type_parts = [self._tok_text[k] for k in range(start, name_idx)]
        type_text = " ".join(type_parts).strip()
        tok = self.tokens[name_idx]
        return Symbol(name, "parameter", type_text,
                      (type_text + " " + name).strip(), tok.start, tok.start,
                      tok.line, tok.col, scope, False)

    # -- statements --------------------------------------------------------

    def _parse_statement(self, start, end, scope):
        if start >= end:
            return
        scope = self._active_scope(scope)

        # Attributes: [[...]]
        while start + 1 < end and self._tok_text[start] == "[" and \
                self._tok_text[start + 1] == "[":
            k = start + 2
            depth = 1
            while k < end and depth > 0:
                if self._tok_text[k] == "[" and k + 1 < end and \
                        self._tok_text[k + 1] == "[":
                    depth += 1
                    k += 2
                elif self._tok_text[k] == "]" and k + 1 < end and \
                        self._tok_text[k + 1] == "]":
                    depth -= 1
                    k += 2
                else:
                    k += 1
            start = k
        if start >= end:
            return

        first = self._tok_text[start]

        # template <...> prefix
        if first == "template" and start + 1 < end and \
                self._tok_text[start + 1] == "<":
            gt = self._find_angle_close(start + 1, end)
            if gt > 0:
                self._parse_template_params(start + 2, gt, scope)
                start = gt + 1
                if start >= end:
                    return
                first = self._tok_text[start]

        if first in ("public", "private", "protected") and \
                (start + 1 >= end or self._tok_text[start + 1] == ":"):
            return
        if first in ("static_assert", "asm", "__attribute__", "friend"):
            if first == "friend":
                self._parse_statement(start + 1, end, scope)
            return
        if first == "using":
            self._parse_using(start, end, scope)
            return
        if first == "typedef":
            self._parse_typedef(start, end, scope)
            return
        if first == "namespace":
            self._parse_namespace_alias(start, end, scope)
            return
        if first in ("class", "struct", "union", "enum"):
            name_idx = self._name_after_keyword(start, end)
            if name_idx >= 0:
                name = self._tok_text[name_idx]
                tok = self.tokens[name_idx]
                self.type_names.add(name)
                self._add_symbol(scope, name, "type", first,
                                 "%s %s" % (first, name), tok.start, tok.start,
                                 tok.line, tok.col, False)
            return

        if self._parse_function_prototype(start, end, scope):
            return
        self._parse_variable(start, end, scope)

    def _parse_using(self, start, end, scope):
        texts = [self._tok_text[k] for k in range(start, end)]
        if len(texts) >= 3 and texts[1] == "namespace":
            if texts[2] == "std":
                self.using_std = True
            name = texts[2]
            self._add_symbol(scope, name, "namespace", "namespace",
                             "namespace " + name, self.tokens[start + 2].start,
                             self.tokens[start + 2].start,
                             self.tokens[start + 2].line,
                             self.tokens[start + 2].col, False)
            return
        if "=" in texts:
            eq = texts.index("=")
            if eq >= 2:
                name = texts[1]
                type_text = " ".join(texts[eq + 1:])
                tok = self.tokens[start + 1]
                self.type_names.add(name)
                self._add_symbol(scope, name, "alias", type_text,
                                 "using %s = %s" % (name, type_text),
                                 tok.start, tok.start, tok.line, tok.col,
                                 False)
            return
        # using std::vector; -> expose the final name
        if texts:
            name = texts[-1]
            tok = self.tokens[end - 1]
            self._add_symbol(scope, name, "type", "", "using " + name,
                             tok.start, tok.start, tok.line, tok.col, False)

    def _parse_typedef(self, start, end, scope):
        name_idx = -1
        for k in range(end - 1, start, -1):
            tok = self.tokens[k]
            if tok.kind == "id":
                name_idx = k
                break
        if name_idx < 0:
            return
        name = self._tok_text[name_idx]
        type_text = " ".join(self._tok_text[k] for k in range(start + 1, name_idx))
        tok = self.tokens[name_idx]
        self.type_names.add(name)
        self._add_symbol(scope, name, "alias", type_text,
                         "typedef %s %s" % (type_text, name), tok.start,
                         tok.start, tok.line, tok.col, False)

    def _parse_namespace_alias(self, start, end, scope):
        texts = [self._tok_text[k] for k in range(start, end)]
        if len(texts) >= 4 and texts[2] == "=":
            name = texts[1]
            type_text = " ".join(texts[3:])
            tok = self.tokens[start + 1]
            self._add_symbol(scope, name, "namespace", type_text,
                             "namespace %s = %s" % (name, type_text),
                             tok.start, tok.start, tok.line, tok.col, False)

    def _parse_function_prototype(self, start, end, scope):
        open_idx = -1
        for k in range(end - 1, start - 1, -1):
            if self._tok_text[k] == "(" and k in self.match and \
                    self.match[k] < end:
                open_idx = k
                break
        if open_idx < 0:
            return False
        close_idx = self.match[open_idx]
        prev = open_idx - 1
        if prev < start:
            return False
        prev_s = self._tok_text[prev]
        if prev_s in CONTROL_KEYWORDS or prev_s in (
                "if", "for", "while", "switch", "catch", "return", "new",
                "delete"):
            return False
        name_idx = prev
        name = prev_s
        if prev_s == ">":
            depth = 0
            k = prev
            while k >= start:
                s = self._tok_text[k]
                if s == ">":
                    depth += 1
                elif s == ">>":
                    depth += 2
                elif s == "<":
                    depth -= 1
                    if depth <= 0:
                        break
                k -= 1
            if k <= start:
                return False
            name_idx = k - 1
            name = self._tok_text[name_idx]
        if self.tokens[name_idx].kind not in ("id",):
            return False
        if name in KEYWORDS or name in CONTROL_KEYWORDS:
            return False
        ret_parts = []
        for k in range(start, name_idx):
            s = self._tok_text[k]
            if s in ("inline", "static", "constexpr", "consteval",
                     "constinit", "virtual", "explicit", "friend", "extern",
                     "template"):
                continue
            ret_parts.append(s)
        ret = " ".join(ret_parts).strip()
        is_ctor = (scope.kind == "type" and
                   (name == scope.name or name == "~" + scope.name))
        if not ret and not is_ctor:
            return False
        # Distinguish "vector<int> v(10);" from a real prototype.
        if not is_ctor and ret:
            args = [self._tok_text[k] for k in range(open_idx + 1, close_idx)]
            looks_like_params = bool(args) and any(
                a in TYPE_KEYWORDS or a in DECL_SPECIFIERS or
                a in self.type_names or a in self.macro_names
                for a in args)
            # 实参里没有任何类型词：是函数风格初始化（int x(5)、
            # vector<int> v(n)），不是原型——全局/类作用域同样成立
            # （XS4）；空参的 int f() 仍是原型。
            if args and not looks_like_params:
                return False
            if not args and ret in self.type_names and \
                    name[:1].islower():
                return False
        params = self._parse_params(open_idx, close_idx, None)
        param_text = ", ".join(p.signature for p in params)
        sig = ("%s %s(%s)" % (ret, name, param_text)).strip()
        if is_ctor:
            sig = "%s(%s)" % (name, param_text)
        tok = self.tokens[name_idx]
        self._add_symbol(scope, name,
                         "method" if scope.kind == "type" else "function",
                         ret or name, sig, tok.start, tok.start, tok.line,
                         tok.col, False, params=params)
        return True

    def _parse_variable(self, start, end, scope):
        if start >= end:
            return
        texts = [self._tok_text[k] for k in range(start, end)]
        # Strip leading declaration specifiers to find the base type.
        type_start = start
        while type_start < end and texts[type_start - start] in DECL_SPECIFIERS:
            type_start += 1
        if type_start >= end:
            return
        first = self._tok_text[type_start]
        first_tok = self.tokens[type_start]
        qualified = (type_start + 1 < end and
                     self._tok_text[type_start + 1] == "::")
        if first == "std" or qualified:
            pass
        elif first in TYPE_KEYWORDS or first in KNOWN_TYPES or \
                first in self.type_names or first in ("struct", "class",
                                                     "enum", "union"):
            pass
        elif self._active_macro(first, first_tok.start) is not None:
            # Macros are types only when their replacement expands to a
            # known/user type.  Function-like macros need the concrete
            # template arguments from this declaration before they can be
            # classified; numeric/statement macros must not create variables.
            macro = self._active_macro(first, first_tok.start)
            candidate_end = type_start + 1
            call_form = False
            if candidate_end < end and self._tok_text[candidate_end] == "<":
                close = self._find_angle_close(candidate_end, end)
                if close > 0:
                    candidate_end = close + 1
            elif candidate_end < end and macro.is_function and \
                    self._tok_text[candidate_end] == "(":
                # True call form: ``VEC(int) v;`` -- extend the candidate to
                # the balanced closing paren so resolve_type can instantiate.
                close = self.match.get(candidate_end)
                if close is not None and close < end:
                    candidate_end = close + 1
                    call_form = True
            candidate = " ".join(texts[type_start - start:candidate_end - start])
            if not ca_types.is_type_like(
                    candidate, self._alias_map(), self.macros, self.using_std,
                    self.type_names):
                return
            if call_form:
                # A bare call statement ``V(n);`` is an expression, not a
                # declaration: without a declarator after the parens no
                # variable may be created (the old pre-call-form behaviour).
                has_declarator = False
                for k in range(candidate_end, end):
                    if self.tokens[k].kind == "id" and \
                            self._tok_text[k] not in KEYWORDS:
                        has_declarator = True
                        break
                if not has_declarator:
                    return
        elif first_tok.kind == "id" and first[:1].isupper():
            pass
        else:
            return
        # Obvious expression statements are not declarations.
        if type_start + 1 < end:
            second = self._tok_text[type_start + 1]
            if first_tok.kind == "id" and second in ("=", "(", "[", ",", ";"):
                # A function-like macro's own argument list belongs to the
                # type: `VEC(int) v;` legitimately starts with '('.
                active = self._active_macro(first, first_tok.start)
                if not (second == "(" and active is not None and
                        active.is_function):
                    return

        base_type = None

        # Structured binding: auto [a, b] = ...
        if first == "auto":
            for k in range(type_start + 1, end):
                if self._tok_text[k] == "[" and k in self.match:
                    close = self.match[k]
                    for (a, b) in self._split_top_level(k + 1, close, (",")):
                        ids = [self._tok_text[j] for j in range(a, b)
                               if self.tokens[j].kind == "id"]
                        if ids:
                            name = ids[0]
                            tok = self.tokens[a]
                            self._add_symbol(
                                scope, name,
                                "member variable" if scope.kind == "type"
                                else "variable", "auto",
                                "auto " + name, tok.start, tok.start,
                                tok.line, tok.col, False)
                    return

        fn_macro = self._active_macro(first, first_tok.start)
        for (a, b) in self._split_top_level(type_start, end, (",",)):
            seg_start = a
            # Cut an initializer.
            cut = b
            for (x, y) in self._split_top_level(seg_start, b, ("=", "{")):
                if y < b:
                    cut = y
                    break
            if cut <= seg_start:
                continue
            # Function pointer: type (*name)(...)
            name_idx = -1
            for k in range(seg_start + 1, cut - 1):
                if k + 2 >= cut:
                    break
                if self._tok_text[k] == "(" and self._tok_text[k + 1] == "*" and \
                        self.tokens[k + 2].kind == "id":
                    name_idx = k + 2
                    break
            if name_idx < 0:
                # "vector<int> v(10);" -> the declarator ends at '('.
                for k in range(seg_start, cut):
                    if self._tok_text[k] == "(" and \
                            self._top_level_at(seg_start, k):
                        if k + 1 < cut and self._tok_text[k + 1] == "*":
                            continue
                        if k == type_start + 1 and fn_macro is not None and \
                                fn_macro.is_function:
                            # The type macro's own argument list.
                            continue
                        cut = k
                        break
                for k in range(cut - 1, seg_start - 1, -1):
                    tok = self.tokens[k]
                    if tok.kind != "id":
                        continue
                    word = self._tok_text[k]
                    if word in self.type_names or word in KNOWN_TYPES or \
                            word in KEYWORDS:
                        continue
                    if self._inside_brackets(k, seg_start, cut):
                        # Array dimension identifier: in `int a[N]` the name
                        # is `a`, not the size `N`.
                        continue
                    name_idx = k
                    break
            if name_idx < 0:
                continue
            name = self._tok_text[name_idx]
            if not name or name in KEYWORDS:
                continue
            type_parts = [self._tok_text[k] for k in range(seg_start, name_idx)]
            if a > type_start and base_type:
                type_parts.insert(0, base_type)
            type_text = " ".join(type_parts).strip()
            if base_type is None:
                # Full type of the first declarator (qualifiers and template
                # args included): later declarators reuse it verbatim.
                # `std::vector<int> a, b;` used to type b as just `std`.
                base_type = type_text
            tok = self.tokens[name_idx]

            # Detect array dimensions: check for [size] pairs after the name.
            array_size, array_sizes = self._decl_array_info(name_idx, cut)

            self._add_symbol(
                scope, name,
                "member variable" if scope.kind == "type" else "variable",
                type_text, (type_text + " " + name).strip(), tok.start,
                tok.start, tok.line, tok.col, False, array_size=array_size,
                array_sizes=array_sizes)

    def _decl_array_info(self, name_idx, cut):
        """Array dimensions declared after ``name_idx`` (up to ``cut``)."""
        array_size = None
        array_sizes = None
        if name_idx + 1 < cut and self._tok_text[name_idx + 1] == "[":
            sizes = []
            bracket_pos = name_idx + 1
            while bracket_pos < cut and self._tok_text[bracket_pos] == "[":
                close_bracket = self.match.get(bracket_pos)
                if close_bracket is None or close_bracket >= cut:
                    break
                size_expr = "".join(
                    self._tok_text[k]
                    for k in range(bracket_pos + 1, close_bracket)).strip()
                size_val = _parse_int_literal(size_expr)
                if size_val is None:
                    # A macro size counts only while its definition is
                    # still active at this bracket (``#undef`` ends it
                    # even though the dict keeps the entry).
                    size_at = self.tokens[bracket_pos].start
                    expanded = _expand_int_macro(
                        size_expr, self.macros,
                        active=lambda name, at=size_at:
                            self._active_macro(name, at))
                    if expanded is not None:
                        size_val = _parse_int_literal(expanded)
                if size_val is not None and size_val < 0:
                    size_val = None
                sizes.append(size_val)
                # Remember every declarator bracket so the bounds checker
                # does not treat ``a[10]`` in ``int a[10];`` as an access.
                self.array_decl_brackets.add(bracket_pos)
                bracket_pos = close_bracket + 1
            if sizes:
                array_sizes = sizes
                array_size = sizes[0]
        return array_size, array_sizes

    def _parse_after_type(self, start, end, scope):
        """Declarators that follow a just-closed type body.

        ``struct P { int x; } p;`` and ``struct Node { ... } tr[N];`` lose
        ``p``/``tr`` entirely when the ``}`` resets the statement: the
        declarator list is parsed on its own and has no type to start from.
        The closed type scope is remembered instead, so these names get the
        real type (member completion works) and a typedef gets an alias
        that still points at the anonymous type scope.
        """
        info = self._pending_type
        if info is None:
            return
        type_scope, header_start = info
        scope = self._active_scope(scope)
        if header_start < len(self.tokens) and \
                self._tok_text[header_start] == "typedef":
            # `typedef struct { ... } P;`: the trailing name becomes the
            # type name and resolves to the anonymous type scope.
            name_idx = -1
            for k in range(end - 1, start - 1, -1):
                if self.tokens[k].kind == "id" and \
                        self._tok_text[k] not in KEYWORDS:
                    name_idx = k
                    break
            if name_idx < 0:
                return
            name = self._tok_text[name_idx]
            tok = self.tokens[name_idx]
            self.type_names.add(name)
            self._add_symbol(scope, name, "type", "typedef",
                             "typedef %s %s" % (type_scope.name or "struct",
                                               name),
                             tok.start, tok.start, tok.line, tok.col,
                             False, target_scope=type_scope)
            return
        type_name = type_scope.name
        if not type_name:
            return
        for (a, b) in self._split_top_level(start, end, (",",)):
            cut = b
            for (_x, y) in self._split_top_level(a, b, ("=", "{")):
                if y < b:
                    cut = y
                    break
            if cut <= a:
                continue
            # Function declarators (`struct P make();`) are left to the
            # normal prototype path instead of being typed as variables.
            if any(self._tok_text[k] == "(" for k in range(a, cut)):
                continue
            name_idx = -1
            for k in range(cut - 1, a - 1, -1):
                tok = self.tokens[k]
                if tok.kind != "id":
                    continue
                word = self._tok_text[k]
                if word in self.type_names or word in KEYWORDS:
                    continue
                if self._inside_brackets(k, a, cut):
                    continue
                name_idx = k
                break
            if name_idx < 0:
                continue
            name = self._tok_text[name_idx]
            array_size, array_sizes = self._decl_array_info(name_idx, cut)
            tok = self.tokens[name_idx]
            self._add_symbol(
                scope, name,
                "member variable" if scope.kind == "type" else "variable",
                type_name, (type_name + " " + name).strip(), tok.start,
                tok.start, tok.line, tok.col, False,
                array_size=array_size, array_sizes=array_sizes)

    def _parse_control(self, i, scope):
        if i + 1 >= self.n or self._tok_text[i + 1] != "(":
            return
        open_idx = i + 1
        close_idx = self.match.get(open_idx, -1)
        if close_idx < 0:
            return
        kw = self._tok_text[i]
        if kw == "for":
            semis = [k for k in range(open_idx + 1, close_idx)
                     if self._tok_text[k] == ";" and
                     self._top_level_at(open_idx + 1, k)]
            if semis:
                self._parse_variable(open_idx + 1, semis[0], scope)
            else:
                colons = [k for k in range(open_idx + 1, close_idx)
                          if self._tok_text[k] == ":" and
                          self._top_level_at(open_idx + 1, k)]
                if colons:
                    self._parse_variable(open_idx + 1, colons[0], scope)
        elif kw in ("if", "while", "switch"):
            for k in range(open_idx + 1, close_idx):
                if self._tok_text[k] == ";" and self._top_level_at(open_idx + 1, k):
                    self._parse_variable(open_idx + 1, k, scope)
                    return

    def _top_level_at(self, start, target):
        # Angle brackets are intentionally ignored here: in a control header
        # "i < n" is a comparison, not a template argument list.
        paren = bracket = brace = 0
        for k in range(start, target):
            s = self._tok_text[k]
            if s == "(":
                paren += 1
            elif s == ")":
                paren = max(0, paren - 1)
            elif s == "[":
                bracket += 1
            elif s == "]":
                bracket = max(0, bracket - 1)
            elif s == "{":
                brace += 1
            elif s == "}":
                brace = max(0, brace - 1)
        return paren == 0 and bracket == 0 and brace == 0

    def _parse_template_params(self, start, end, scope):
        for (a, b) in self._split_top_level(start, end, (",")):
            ids = [(k, self._tok_text[k]) for k in range(a, b)
                   if self.tokens[k].kind == "id"]
            if not ids:
                continue
            is_type = any(self._tok_text[k] in ("typename", "class")
                          for k in range(a, b))
            name_idx, name = ids[-1]
            tok = self.tokens[name_idx]
            self._add_symbol(scope, name,
                             "template type" if is_type else "constant",
                             "template parameter",
                             "template parameter " + name, tok.start, tok.start,
                             tok.line, tok.col, False)
            if is_type:
                self.type_names.add(name)

    def _parse_enum_body(self, open_idx, scope):
        close_idx = self.match.get(open_idx, -1)
        if close_idx < 0:
            return
        for (a, b) in self._split_top_level(open_idx + 1, close_idx, (",")):
            if a >= b:
                continue
            tok = self.tokens[a]
            if tok.kind != "id":
                continue
            name = self._tok_text[a]
            self._add_symbol(scope, name, "enumerator", scope.name,
                             scope.name + "::" + name, tok.start, tok.start,
                             tok.line, tok.col, True)

    # -- preprocessor ------------------------------------------------------

    def _parse_pp(self, tok, scope):
        raw = self.text[tok.start:tok.end]
        body = raw.lstrip()
        if body.startswith("#"):
            body = body[1:].lstrip()
        m = re.match(r"include\s*([<\"])([^>\"\r\n]*)([>\"]?)", body)
        if m:
            opener, header, closer = m.group(1), m.group(2), m.group(3)
            want = ">" if opener == "<" else '"'
            if closer != want:
                _diag(self.diags, tok.start, tok.line, tok.col, "error",
                      u"Malformed #include: missing closing '%s'" % want,
                      u"#include 缺少结尾的 '%s'" % want, "malformed-include")
            elif header:
                self.includes.append(header)
            return
        m = re.match(r"define\s+([A-Za-z_]\w*)", body)
        if m:
            name = m.group(1)
            parsed = ca_types.parse_macros(raw)
            macro = parsed.get(name)
            if macro is None:
                value = body[m.end():].strip()
                macro = ca_types.Macro(name, [], value or "macro", False,
                                       tok.start, tok.line, tok.col)
            else:
                macro.offset = tok.start
                macro.line = tok.line
                macro.col = tok.col
            self.macro_names.add(name)
            self.macros[name] = macro
            # A redefinition closes the previous interval of the same name.
            for i in range(len(self.macro_events) - 1, -1, -1):
                ev = self.macro_events[i]
                if ev[0] == name and ev[2] is None:
                    self.macro_events[i] = (name, ev[1], tok.start)
                    break
            self.macro_events.append((name, macro, None))
            self._add_symbol(self.global_scope, name, "macro",
                             macro.body or "macro", macro.definition(),
                             tok.start, tok.start, tok.line, tok.col, True)
            return
        m = re.match(r"undef\s+([A-Za-z_]\w*)", body)
        if m:
            name = m.group(1)
            # Not a physical delete: #undef ends the active interval but
            # definitions and uses before it stay valid (C semantics), so
            # query-time views filter by cursor offset instead.
            macro = self.macros.get(name)
            if macro is not None and macro.undefined_at is None:
                macro.undefined_at = tok.start
            for i in range(len(self.macro_events) - 1, -1, -1):
                ev = self.macro_events[i]
                if ev[0] == name and ev[2] is None:
                    self.macro_events[i] = (name, ev[1], tok.start)
                    break
            self.macro_names.discard(name)
            return
        m = re.match(r"(if|ifdef|ifndef)\b", body)
        if m:
            self._pp_if_stack.append(tok.line)
            return
        m = re.match(r"endif\b", body)
        if m:
            if self._pp_if_stack:
                self._pp_if_stack.pop()
            else:
                _diag(self.diags, tok.start, tok.line, tok.col, "warning",
                      u"#endif without a matching #if",
                      u"多余的 #endif（没有对应的 #if）", "extra-endif")

    # -- public result -----------------------------------------------------

    def finish(self):
        return {
            "scopes": self.scopes,
            "global_scope": self.global_scope,
            "symbols": self.symbols,
            "by_name": self.by_name,
            "type_scopes": self.type_scopes,
            "includes": self.includes,
            "using_std": self.using_std,
            "diags": self.diags,
            "token_scope": self.token_scope,
        }


# ---------------------------------------------------------------------------
# FastEngine
# ---------------------------------------------------------------------------

def _legacy_engine():
    """Return the bundled STL/snippet database module, if importable."""
    try:
        from . import ca_engine
        return ca_engine
    except Exception:
        try:
            import ca_engine
            return ca_engine
        except Exception:
            return None


def _header_detail(header):
    """``#include`` 的说明文字；数据库模块不可用时退回裸头文件名。"""
    try:
        from .ca_stdlib_data import header_detail
        return header_detail(header)
    except Exception:
        try:
            from ca_stdlib_data import header_detail as fallback
            return fallback(header)
        except Exception:
            return "#include " + str(header)


def _score(name, prefix):
    if not prefix:
        return 0
    if name.startswith(prefix):
        return 0 if name == prefix else 1
    low, p = name.lower(), prefix.lower()
    if low.startswith(p):
        return 2
    if p in low:
        return 5
    it = iter(low)
    if all(ch in it for ch in p):
        return 8
    return 999


def _line_text(text, starts, idx):
    if idx < 0 or idx >= len(starts):
        return ""
    a = starts[idx]
    b = starts[idx + 1] if idx + 1 < len(starts) else len(text)
    return text[a:b]


def _common_prefix_len(a, b):
    """Length of the common prefix of two strings using C-level slices.

    A character loop over a 400 KB buffer costs tens of milliseconds; slice
    equality is a memcmp in C, so exponential search + binary search finds
    the length in O(log n) comparisons (O(n) bytes compared in total for the
    doubling part).
    """
    hi = min(len(a), len(b))
    lo = 0
    step = 1
    while step <= hi and a[:step] == b[:step]:
        lo = step
        step *= 2
    hi = min(step, hi)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _statement_start_index(tokens, text, index):
    """First token index of the statement containing ``index``."""
    j = max(0, min(index, len(tokens)))
    while j > 0:
        prev = tokens[j - 1]
        if prev.kind == "op" and text[prev.start:prev.end] in (";", "{", "}"):
            break
        j -= 1
    return j


def _strip_type(type_text):
    s = type_text or ""
    s = re.sub(r"<[^<>]*>", "", s)
    s = re.sub(r"<[^<>]*>", "", s)
    for word in ("const", "volatile", "static", "mutable", "typename",
                 "struct", "class", "enum", "register", "extern"):
        s = re.sub(r"\b" + word + r"\b", " ", s)
    s = s.replace("*", " ").replace("&", " ")
    s = s.replace("std::", "")
    s = s.strip()
    if "::" in s:
        s = s.split("::")[-1].strip()
    return s


def _extract_template_args(type_text):
    """Extract template arguments from a type string.
    
    e.g., "vector<int>" -> {"T": "int"}
          "map<string, int>" -> {"Key": "string", "T": "int"}
    Returns a dict mapping common template parameter names to their arguments.
    """
    s = type_text or ""
    # Find the first <...> at the top level
    depth = 0
    start = -1
    for i, ch in enumerate(s):
        if ch == "<":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ">":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    args_str = s[start + 1:i]
                    # Parse arguments
                    args = []
                    arg_start = 0
                    arg_depth = 0
                    for j, ch2 in enumerate(args_str):
                        if ch2 == "<":
                            arg_depth += 1
                        elif ch2 == ">":
                            arg_depth = max(0, arg_depth - 1)
                        elif ch2 == "," and arg_depth == 0:
                            args.append(args_str[arg_start:j].strip())
                            arg_start = j + 1
                    if arg_start < len(args_str):
                        args.append(args_str[arg_start:].strip())
                    # Map to common template parameter names
                    # Standard container patterns
                    template_map = {}
                    if len(args) == 1:
                        template_map["T"] = args[0]
                        template_map["value_type"] = args[0]
                    elif len(args) == 2:
                        template_map["Key"] = args[0]
                        template_map["T"] = args[1]
                        template_map["value_type"] = args[1]
                    elif len(args) == 3:
                        template_map["Key"] = args[0]
                        template_map["T"] = args[1]
                        template_map["Alloc"] = args[2]
                        template_map["value_type"] = args[1]
                    return template_map
    return {}


# ---------------------------------------------------------------------------
# auto 类型推断 / 调用上下文
# ---------------------------------------------------------------------------

# `auto it = v.find(x)`：只处理"接收者.成员(…)"这一种最常见形式。
_AUTO_CALL_RE = re.compile(
    r"\bauto\s*&{0,2}\s*([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*"
    r"(?:\.|->)\s*([A-Za-z_]\w*)\s*\(")

_CONTAINER_ITER_METHODS = frozenset((
    "begin", "end", "rbegin", "rend", "cbegin", "cend", "find",
    "lower_bound", "upper_bound", "equal_range", "insert", "emplace",
    "erase",
))
_CONTAINER_VALUE_METHODS = frozenset(("at", "front", "back", "top"))
_CONTAINER_SIZE_METHODS = frozenset(("size", "length", "count"))
_MAP_TYPE_NAMES = frozenset((
    "map", "multimap", "unordered_map", "unordered_multimap",
))
_SET_TYPE_NAMES = frozenset((
    "set", "multiset", "unordered_set", "unordered_multiset",
))


def _split_type_args(text):
    """按顶层逗号切分模板实参。"""
    parts = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _container_type_args(type_text):
    """``map<string, int>`` -> ``("map", ["string", "int"])``。"""
    return ca_types.container_type_args(type_text)


_STD_MEMBER_DB = None


def _std_member_db():
    global _STD_MEMBER_DB
    if _STD_MEMBER_DB is None:
        try:
            from . import ca_stdlib_data as data
            _STD_MEMBER_DB = data.MEMBERS_DB_FAST
        except Exception:
            _STD_MEMBER_DB = {}
    return _STD_MEMBER_DB


def _std_member_items(base, args, prefix):
    """STL 容器成员（含 typedef 别名指向的容器），来自内置数据表。"""
    members = _std_member_db().get(base)
    if not members:
        return []
    low = (prefix or "").lower()
    out = []
    for entry in members:
        trig = entry.get("trigger") or ""
        if low and not trig.lower().startswith(low):
            continue
        item = dict(entry)
        insert = item.get("insert") or trig
        if args:
            insert = re.sub(r"\bT\b", args[0], insert)
        item["insert"] = insert
        item.setdefault("detail", item.get("annotation") or "")
        item.setdefault("detail_en", item.get("annotation_en") or "")
        out.append(item)
    return out


def _method_result_type(receiver_type, method):
    """推断 ``receiver.method(...)`` 的返回类型；不确定时返回 ``""``。"""
    base, args = _container_type_args(receiver_type)
    if not base or not args:
        return ""
    full = "%s<%s>" % (base, ", ".join(args))
    if method in _CONTAINER_ITER_METHODS:
        return full + "::iterator"
    if method in _CONTAINER_SIZE_METHODS:
        return "size_type"
    if base in _MAP_TYPE_NAMES and len(args) >= 2:
        if method in ("at", "operator[]"):
            return args[1]
        return "pair<const %s, %s>" % (args[0], args[1])
    if base in _SET_TYPE_NAMES:
        return args[0]
    if method in _CONTAINER_VALUE_METHODS:
        return args[0]
    return ""


def _signature_params(signature):
    """把 ``void solve(int n, vector<int>& a)`` 拆成参数列表。"""
    s = str(signature or "")
    open_idx = s.find("(")
    if open_idx < 0:
        return []
    depth = 0
    close_idx = -1
    for i in range(open_idx, len(s)):
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
            if depth == 0:
                close_idx = i
                break
    if close_idx < 0:
        return []
    return _split_type_args(_tidy_signature(s[open_idx + 1:close_idx]))


def _tidy_signature(sig):
    """规范化 token 拼接出的签名：``vector < int > & a`` -> ``vector<int>& a``。"""
    s = str(sig or "")
    if not s:
        return s
    s = re.sub(r"\s*<\s*", "<", s)
    s = re.sub(r"\s*>\s*", ">", s)
    s = re.sub(r"\s*,\s*", ", ", s)
    s = re.sub(r"\s*&\s*", "& ", s)
    s = re.sub(r"\s*\*\s*", "* ", s)
    s = re.sub(r"\s+", " ", s)
    s = s.replace("&  ", "& ").replace("&,", "&,")
    return s.strip()


_DECL_PATTERN_CACHE = {}


def _decl_pattern(name):
    """匹配 ``vector<int> name`` 之类的声明，取回带模板实参的原始类型。"""
    pattern = _DECL_PATTERN_CACHE.get(name)
    if pattern is None:
        pattern = re.compile(
            r"\b([A-Za-z_]\w*)\s*(<[^;{}()\n]*?>)?\s*[&*]?\s*"
            + re.escape(name) + r"\s*(?=[;=,)\[{])")
        _DECL_PATTERN_CACHE[name] = pattern
    return pattern


# The same-text fast path needs at most the current and the previous
# revision; one full Analysis per keystroke revision was ~8.4MB @100KB.
_TEXT_CACHE_LIMIT = 2
# Legacy-fallback re-scan reuse window (ms).  Within the window a repeated
# same-word query returns the previous pool instead of re-scanning the
# whole buffer on the UI thread.
_LEGACY_FALLBACK_THROTTLE_MS = 400.0
# Coarse parser-snapshot interval (in tokens).  A snapshot costs ~0.6ms on a
# 50KB buffer, so a handful of them is cheaper than re-parsing the tail that
# an edit invalidated.  Every edit inside the buffer shifts the offsets of
# all later tokens, which makes a single tail snapshot unusable; a snapshot
# at or before the edit boundary is what a resume needs.
_CHECKPOINT_EVERY = 4096

# Snapshot claiming must be atomic across threads: UI engine and background
# prewarm engine may share an Analysis published through the text cache.
_CP_CLAIM_LOCK = threading.Lock()


def _macro_interval_active(events, name, offset):
    """True when some define interval of ``name`` covers ``offset``.

    ``events`` are ``(name, Macro, dead_offset|None)`` intervals in file
    order; later intervals win, mirroring C preprocessor state.
    """
    for (ev_name, ev_macro, dead_off) in events:
        if ev_name != name:
            continue
        if ev_macro.offset < offset and (dead_off is None or
                                         offset < dead_off):
            return True
    return False


class FastEngine(object):
    """Incremental, zero-dependency C++ indexer."""

    def __init__(self, cache_limit=16):
        self.cache_limit = cache_limit
        self._lock = threading.RLock()
        self._cache = {}
        self._order = []
        # Secondary cache keyed by (length, hash) of the text.  Completion
        # and diagnostics pass different cache_key/version semantics even
        # though they analyse the very same buffer; this cache lets them
        # share one analysis.  Entries are verified by full text equality,
        # so a changed buffer can never reuse a stale result.
        self._text_cache = {}
        self._text_order = []
        self._check_cache = {}
        self._check_order = []
        # Content-keyed instant-check results: same text under a new
        # version/cache_key must not re-lex (every keystroke bumps version).
        self._check_text_cache = {}
        # Legacy-fallback result reuse: ca_engine.analyze re-scans the whole
        # buffer (O(N) regex sweeps) on every keystroke it runs.  While the
        # user keeps typing inside one word the result pool barely changes,
        # so recent results are reused (re-filtered by the new prefix in
        # _finish_items) instead of re-scanning.
        self._legacy_fallback = {
            "key": None, "prefix": None, "at": 0.0, "items": [],
        }
        self.stats = {
            "analyses": 0,
            "incremental": 0,
            "completions": 0,
            "definitions": 0,
            "checks": 0,
            "last_ms": 0.0,
            "last_check_ms": 0.0,
            "reused_tokens": 0,
        }

    # -- cache -------------------------------------------------------------

    def clear(self):
        self._cache.clear()
        self._order = []
        self._text_cache.clear()
        self._text_order = []
        self._check_cache.clear()
        self._check_order = []
        self._check_text_cache.clear()
        self._legacy_fallback = {
            "key": None, "prefix": None, "at": 0.0, "items": [],
        }

    def cache_size(self):
        """Number of cached buffer revisions (for status output/tests)."""
        return len(self._cache)

    def _store(self, key, analysis):
        with self._lock:
            self._store_locked(key, analysis)

    def _store_locked(self, key, analysis):
        if key in self._cache:
            try:
                self._order.remove(key)
            except ValueError:
                pass
        self._cache[key] = analysis
        self._order.append(key)
        while len(self._order) > self.cache_limit:
            old = self._order.pop(0)
            self._cache.pop(old, None)

    def _store_text(self, sig, analysis):
        if sig in self._text_cache:
            try:
                self._text_order.remove(sig)
            except ValueError:
                pass
        self._text_cache[sig] = analysis
        self._text_order.append(sig)
        # The text cache only serves the "same buffer, other entry point"
        # fast path; keeping one full Analysis per keystroke revision made
        # memory grow linearly with typing (8.44MB per 100KB analysis).
        while len(self._text_order) > _TEXT_CACHE_LIMIT:
            old = self._text_order.pop(0)
            self._text_cache.pop(old, None)

    # -- analysis ----------------------------------------------------------

    def _text_sig(self, text):
        return (len(text), hash(text))

    def analyze(self, text, cache_key=None, version=None):
        with self._lock:
            return self._analyze_locked(text, cache_key, version)

    def _analyze_locked(self, text, cache_key=None, version=None):
        # Text-content cache first: completion and diagnostics analyse the
        # same buffer with unrelated cache_key/version values.  Reuse the
        # latest analysis whenever the text is byte-for-byte identical.
        sig = self._text_sig(text)
        cached = self._text_cache.get(sig)
        if cached is not None and \
                (cached.text is text or cached.text == text):
            cached.version = version
            if cache_key is not None and self._cache.get(cache_key) is not cached:
                self._store(cache_key, cached)
            return cached

        if cache_key is None:
            return self._full(text, None, version)
        old = self._cache.get(cache_key)
        if old is not None:
            if old.text is text or old.text == text:
                old.version = version
                return old
            # ``version`` is supplied by callers and may be a weak checksum.
            # Only full text equality can prove that an Analysis is reusable.
            analysis = self._incremental(old, text, cache_key, version)
        else:
            analysis = self._full(text, cache_key, version)
        self._store(cache_key, analysis)
        self._store_text(sig, analysis)
        return analysis

    def _full(self, text, key, version, capture_at=None, capture_every=_CHECKPOINT_EVERY):
        t0 = time.perf_counter()
        starts = _line_starts(text)
        states = [_NORMAL_STATE] * (len(starts) + 1)
        comments = []
        tokens, lex_diags, comments = _lex(
            text, 0, 0, 0, _NORMAL_STATE, states, comments)
        t1 = time.perf_counter()
        scan_state = _new_bracket_state()
        _bracket_scan_loop(text, tokens, 0, len(tokens), scan_state,
                           record_at=len(tokens))
        _bracket_scan_tail(scan_state)
        bracket = scan_state["diags"]
        bracket_match = scan_state["match"]
        parser = _Parser(text, tokens, starts, match=bracket_match)
        # Capture a snapshot at the end of the stream: the next keystroke
        # can then resume from the tail instead of re-parsing the buffer
        # (verified against the new token stream before it is trusted).
        parser.build(capture_at=len(tokens), capture_every=capture_every)
        t2 = time.perf_counter()
        a = Analysis()
        a.text = text
        a.cache_key = key
        a.version = version
        a.text_len = len(text)
        a.tokens = tokens
        a.token_starts = [t.start for t in tokens]
        a.line_starts = starts
        a.line_states = states
        a.comment_ranges = comments
        a.lex_diags = lex_diags
        # Array bounds checking
        array_bounds = _array_bounds_diags(text, tokens, parser)
        a.array_bounds = array_bounds
        a.diags = sorted(lex_diags + bracket + parser.diags + array_bounds,
                         key=lambda d: (d.offset, d.line, d.col))
        a.scopes = parser.scopes
        a.global_scope = parser.global_scope
        a.symbols = parser.symbols
        a.by_name = parser.by_name
        a.type_scopes = parser.type_scopes
        a.includes = parser.includes
        a.using_std = parser.using_std
        a.macros = parser.macros
        a.macro_events = parser.macro_events
        a.token_scope = parser.token_scope
        a.parser_checkpoint = parser.checkpoint
        a.parser_checkpoints = parser.checkpoints
        a.tok_text = parser._tok_text
        a.bracket_state = (len(tokens), scan_state["recorded"])
        a.lex_ms = (t1 - t0) * 1000.0
        a.parse_ms = (t2 - t1) * 1000.0
        a.total_ms = (t2 - t0) * 1000.0
        self.stats["analyses"] += 1
        self.stats["last_ms"] = a.total_ms
        return a

    def _incremental(self, old, text, key, version):
        t0 = time.perf_counter()
        old_line_starts = old.line_starts

        # Fast first-difference line search: a character-level common
        # prefix (C-level slice comparisons) bounds the line index, then the
        # exact line comparison runs at most a couple of times.  The old
        # line-by-line loop cost ~40ms on a 400KB buffer.
        common = _common_prefix_len(old.text, text)
        # Line starts of every line that lies entirely inside the unchanged
        # prefix are byte-identical, so they are sliced from the previous
        # revision instead of re-scanning the whole buffer for newlines.
        keep_lines = bisect.bisect_right(old_line_starts, common) - 1
        if keep_lines < 0:
            keep_lines = 0
        if keep_lines + 1 <= len(old_line_starts):
            new_starts = old_line_starts[:keep_lines + 1]
        else:
            new_starts = [0]
        i = text.find("\n", new_starts[-1])
        while i != -1:
            new_starts.append(i + 1)
            i = text.find("\n", i + 1)
        old_starts = old_line_starts
        old_lines = len(old_starts)
        new_lines = len(new_starts)
        first = bisect.bisect_right(old_starts, common) - 1
        if first < 0:
            first = 0
        if first > new_lines:
            first = new_lines
        while first < old_lines and first < new_lines:
            if _line_text(old.text, old_starts, first) != \
                    _line_text(text, new_starts, first):
                break
            first += 1

        rewind = first
        while rewind < len(old.line_states) and \
                old.line_states[rewind][0] != 0:
            start_line = old.line_states[rewind][2]
            if start_line < rewind:
                rewind = start_line
            else:
                break
        # If we rewound to a construct start line, also check if that line
        # itself is inside another construct (nested constructs).
        while rewind < len(old.line_states) and \
                old.line_states[rewind][0] != 0:
            start_line = old.line_states[rewind][2]
            if start_line < rewind:
                rewind = start_line
            else:
                break
        if rewind < 0:
            rewind = 0
        if rewind >= len(new_starts):
            rewind_offset = len(text)
        else:
            rewind_offset = new_starts[rewind]
        state = old.line_states[rewind] if \
            rewind < len(old.line_states) else _NORMAL_STATE
        if state[0] != 0:
            # Defensive fallback: a multi-line construct could not be rewound.
            return self._full(text, key, version)

        # Tokens entirely before the boundary are kept verbatim.  Their
        # starts are sorted, so the boundary index comes from a bisect
        # plus a trim of the (at most one) token straddling it, instead
        # of a Python-level filter over every token of the buffer.
        kept_count = bisect.bisect_left(old.token_starts, rewind_offset)
        while kept_count > 0 and \
                old.tokens[kept_count - 1].end > rewind_offset:
            kept_count -= 1
        kept_tokens = old.tokens[:kept_count]
        kept_lex = [d for d in old.lex_diags if d.offset < rewind_offset]
        kept_comments = [r for r in old.comment_ranges
                         if r[1] <= rewind_offset]
        states = [_NORMAL_STATE] * (len(new_starts) + 1)
        _lim = min(rewind, len(old.line_states))
        states[:_lim] = old.line_states[:_lim]

        new_comments = []
        new_tokens, new_diags, new_comments = _lex(
            text, rewind_offset, rewind, 0, state, states, new_comments)
        tokens = kept_tokens + new_tokens
        lex_diags = kept_lex + new_diags
        comments = kept_comments + new_comments
        # Token spellings: the prefix spellings of the previous revision
        # are byte-identical, so only the newly lexed tail is sliced.
        old_tok_text = getattr(old, "tok_text", None)
        if old_tok_text is not None and len(old_tok_text) >= kept_count:
            tok_text = old_tok_text[:kept_count] + \
                [text[t.start:t.end] for t in new_tokens]
        else:
            tok_text = [text[t.start:t.end] for t in tokens]
        # Token start offsets, sliced from the previous revision for the
        # kept prefix (same reason as the spellings above).
        old_token_starts = old.token_starts
        if len(old_token_starts) >= kept_count:
            token_starts = old_token_starts[:kept_count] + \
                [t.start for t in new_tokens]
        else:
            token_starts = [t.start for t in tokens]

        # Bracket scan: resume from the previous revision's snapshot when it
        # lies at or before the edit boundary, and record a fresh snapshot
        # at the boundary so the next keystroke can resume again.
        saved = getattr(old, "bracket_state", None)
        scan_state = None
        scan_from = 0
        if saved is not None and saved[0] <= kept_count:
            prev = saved[1]
            scan_state = {"stack": list(prev["stack"]),
                          "mstack": list(prev["mstack"]),
                          "match": dict(prev["match"]),
                          "diags": list(prev["diags"]),
                          "recorded": None}
            scan_from = saved[0]
        else:
            scan_state = _new_bracket_state()
        _bracket_scan_loop(text, tokens, scan_from, len(tokens), scan_state,
                           record_at=kept_count)
        _bracket_scan_tail(scan_state)
        bracket = scan_state["diags"]
        bracket_match = scan_state["match"]
        new_bracket_state = (kept_count, scan_state["recorded"])

        # Resume the parser from the best previous snapshot.  A snapshot is
        # only valid for tokens it already consumed, so it is accepted when
        # it lies at or before the edit boundary (every later token may have
        # shifted), or -- for a tail snapshot -- when the new token stream is
        # byte-identical up to the snapshot index (the "typing at the end of
        # the buffer" case, verified with two C-level list comparisons).
        candidates = list(getattr(old, "parser_checkpoints", None) or ())
        single = getattr(old, "parser_checkpoint", None)
        if single is not None and single not in candidates:
            candidates.append(single)
        resume_cp = None
        best = -1
        with _CP_CLAIM_LOCK:
            for cp in candidates:
                if cp is None or cp.get("used"):
                    continue
                idx = cp["index"]
                if idx <= kept_count:
                    if idx > best:
                        best = idx
                        resume_cp = cp
                elif idx <= len(tokens) and \
                        old_token_starts[:idx] == token_starts[:idx] and \
                        getattr(old, "tok_text", None) is not None and \
                        old.tok_text[:idx] == tok_text[:idx]:
                    if idx > best:
                        best = idx
                        resume_cp = cp
            if resume_cp is not None:
                resume_cp["used"] = True
        if resume_cp is not None:
            parser, stack, stmt_start, paren_depth, resume_at = \
                _Parser.from_checkpoint(text, tokens, new_starts, resume_cp,
                                        match=bracket_match,
                                        tok_text=tok_text)
            parser.build_from(resume_at, stack, stmt_start, paren_depth,
                              capture_at=kept_count)
        else:
            parser = _Parser(text, tokens, new_starts, match=bracket_match)
            parser.build(capture_at=kept_count,
                         capture_every=_CHECKPOINT_EVERY)
        t1 = time.perf_counter()

        a = Analysis()
        a.text = text
        a.cache_key = key
        a.version = version
        a.text_len = len(text)
        a.tokens = tokens
        a.token_starts = token_starts
        a.line_starts = new_starts
        a.line_states = states
        a.comment_ranges = comments
        a.lex_diags = lex_diags
        a.bracket_state = new_bracket_state
        # Snapshots strictly before the resume point are still valid for
        # this revision (their tokens are unchanged) and are carried
        # forward, so a later edit further up the buffer can resume from
        # them without a full parse.
        carried = [cp for cp in candidates
                   if cp is not None and not cp.get("used")
                   and cp["index"] < (resume_at if resume_cp is not None
                                      else kept_count)]
        a.parser_checkpoints = carried + list(parser.checkpoints)
        a.parser_checkpoint = parser.checkpoint
        # Array bounds checking: recheck only the statement containing the
        # edit onwards; earlier subscripts cannot be affected by later text.
        base_index = _statement_start_index(tokens, text, kept_count)
        base_offset = (tokens[base_index].start
                       if base_index < len(tokens) else len(text))
        kept_bounds = [d for d in old.array_bounds if d.offset < base_offset]
        array_bounds = kept_bounds + _array_bounds_diags(
            text, tokens, parser, start_index=base_index)
        a.array_bounds = array_bounds
        a.diags = sorted(lex_diags + bracket + parser.diags + array_bounds,
                         key=lambda d: (d.offset, d.line, d.col))
        a.scopes = parser.scopes
        a.global_scope = parser.global_scope
        a.symbols = parser.symbols
        a.by_name = parser.by_name
        a.type_scopes = parser.type_scopes
        a.includes = parser.includes
        a.using_std = parser.using_std
        a.macros = parser.macros
        a.macro_events = parser.macro_events
        a.token_scope = parser.token_scope
        a.parser_checkpoint = parser.checkpoint
        a.tok_text = parser._tok_text
        a.incremental = True
        a.reused_tokens = len(kept_tokens)
        a.lex_ms = (t1 - t0) * 1000.0
        a.parse_ms = 0.0
        a.total_ms = (t1 - t0) * 1000.0
        self.stats["analyses"] += 1
        self.stats["incremental"] += 1
        self.stats["last_ms"] = a.total_ms
        self.stats["reused_tokens"] = len(kept_tokens)
        return a

    # -- completion --------------------------------------------------------

    def complete(self, text, offset, prefix=None, cache_key=None,
                 version=None, clangd_style=True):
        a = self.analyze(text, cache_key, version)
        offset = max(0, min(offset, len(text)))
        if a.in_comment(offset):
            return []
        tok = a.token_at(offset)
        if tok is not None and tok.kind in ("str", "chr"):
            if tok.start < offset < tok.end:
                return []
        if tok is not None and tok.kind == "pp":
            if tok.start <= offset <= tok.end:
                return self._include_complete(text, offset, prefix)

        prefix_start = offset
        while prefix_start > 0 and _is_id_cont(text[prefix_start - 1]):
            prefix_start -= 1
        computed = text[prefix_start:offset]
        if prefix is None or computed != prefix:
            prefix = computed

        accessor, receiver = self._accessor(text, prefix_start)
        if not prefix and accessor not in ("dot", "arrow", "scope"):
            # 空前缀不是用户在建词：`int n = ` 之后自动弹出的两百条
            # 全量 STL 列表纯属噪音。只保留同文件可见符号（局部变量、
            # 参数、本文件的函数/类型），这些在表达式里真的能用。
            return self._finish_items(
                self._visible_items(a, offset, prefix, clangd_style),
                prefix, clangd_style, strict_prefix=True)
        cache_key_c = (a.version, a.text_len, offset, prefix, accessor,
                       receiver, bool(clangd_style))
        cached = a.completion_cache.get(cache_key_c)
        if cached is not None:
            return cached

        if accessor:
            items = self._member_items(a, receiver, accessor, offset,
                                       prefix, clangd_style)
            if not items:
                items = self._legacy_complete(text, offset, prefix,
                                              cache_key, version,
                                              clangd_style)
        else:
            items = self._visible_items(a, offset, prefix, clangd_style)
            # The legacy fallback re-scans the whole buffer (env rebuild +
            # O(N) scans) on every keystroke.  When the fast engine already
            # produced a strict prefix hit, its result is authoritative and
            # the fallback is skipped; keywords and the static STL table are
            # supplemented locally so the candidate surface stays intact.
            strict_hit = any(
                _score(d.get("trigger") or "", prefix) <= 2
                for d in items)
            if not strict_hit:
                legacy = self._legacy_complete(text, offset, prefix,
                                               cache_key, version,
                                               clangd_style)
                seen = set(d.get("trigger") for d in items)
                for d in legacy:
                    if d.get("trigger") not in seen:
                        items.append(d)
                        seen.add(d.get("trigger"))
            else:
                self._static_supplement(a, items, prefix)

        items = self._apply_auto_types(a, items)
        items = self._finish_items(items, prefix, clangd_style,
                                   strict_prefix=not accessor)
        a.completion_cache[cache_key_c] = items
        if len(a.completion_cache) > 64:
            for k in list(a.completion_cache.keys())[:16]:
                a.completion_cache.pop(k, None)
        self.stats["completions"] += 1
        return items

    def _static_supplement(self, a, items, prefix):
        """Keywords + STL candidates without the legacy full re-scan.

        When the strict-hit gate skips ``ca_engine.analyze``, its cheap
        layers (keyword table, static STL/constant table) would vanish from
        the popup; both are pure lookups, so they are added here directly.
        The tables are module-level data in the pure-data module
        ``ca_stdlib_data`` (``ca_engine`` only re-exports them), so they are
        read from there -- never through ``_legacy_engine()``, which the
        strict-hit path must not touch at all.  User symbols are already
        covered by ``_visible_items``.
        """
        try:
            from . import ca_stdlib_data as data
        except Exception:
            try:
                import ca_stdlib_data as data
            except Exception:
                return
        seen = set(d.get("trigger") for d in items)
        for kw in data.KEYWORDS:
            if kw in seen or _score(kw, prefix) > 2:
                continue
            seen.add(kw)
            items.append({
                "trigger": kw, "insert": kw,
                "annotation": u"关键字", "annotation_en": "keyword",
                "kind": "k", "detail": kw, "detail_en": kw,
            })
        using_std = a.using_std
        en_detail = data.en_detail
        for it in data.STD_ITEMS_ALL:
            trigger = it["trigger"]
            if trigger in seen or _score(trigger, prefix) > 2:
                continue
            insert = it["insert"]
            detail_en = trigger
            if it.get("want_std") and not using_std:
                insert = "std::" + insert
                detail_en = "std::" + trigger
            seen.add(trigger)
            items.append({
                "trigger": trigger, "insert": insert,
                "annotation": it["annotation"],
                "annotation_en": (en_detail(it["insert"]) or "")
                if en_detail else "",
                "kind": it["kind"], "detail": trigger,
                "detail_en": detail_en,
            })

    def _legacy_complete(self, text, offset, prefix, cache_key, version,
                         clangd_style):
        legacy = _legacy_engine()
        if legacy is None:
            return []
        # The fallback re-scans the whole buffer (env rebuild + O(N) regex
        # sweeps, ~1ms per 500B).  While the user keeps typing inside one
        # word the user-symbol pool cannot change, so a recent result is
        # reused: _finish_items re-filters it against the new prefix.
        # A longer prefix never needs a fresh scan (candidates only shrink;
        # prefix matching in the legacy engine is monotone the same way).
        st = self._legacy_fallback
        now = time.perf_counter() * 1000.0
        text_len = len(text)
        # The cached pool may only be reused for the *same revision*: a
        # keystroke that changed the buffer (new version / new length)
        # can add or remove declarations, and serving the previous pool
        # would return candidates that no longer exist.  The throttle
        # window alone is not a validity condition.
        if cache_key is not None and st.get("key") == cache_key and \
                st.get("version") == version and \
                st.get("text_len") == text_len:
            last_prefix = st.get("prefix") or ""
            if (prefix == last_prefix or
                    (prefix and prefix.startswith(last_prefix))) and \
                    now - st.get("at", 0.0) < _LEGACY_FALLBACK_THROTTLE_MS:
                return list(st.get("items") or [])
        try:
            items = legacy.analyze(text, offset, cache_key=cache_key,
                                   cache_version=version,
                                   clangd_style=clangd_style)
        except Exception:
            return []
        if cache_key is not None:
            st["key"] = cache_key
            st["prefix"] = prefix
            st["at"] = now
            st["version"] = version
            st["text_len"] = len(text)
            st["items"] = items
        return items

    def _include_complete(self, text, offset, prefix):
        line_start = text.rfind("\n", 0, offset) + 1
        line = text[line_start:offset]
        m = re.search(r"#\s*include\s*[<\"]([^>\"\r\n]*)$", line)
        if not m:
            return []
        want = m.group(1)
        legacy = _legacy_engine()
        headers = getattr(legacy, "HEADERS", []) if legacy else []
        if not headers:
            headers = [
                "algorithm", "array", "bitset", "cassert", "cctype",
                "cfloat", "climits", "cmath", "cstdio", "cstdlib",
                "cstring", "deque", "functional", "iomanip", "iostream",
                "iterator", "limits", "list", "map", "numeric", "queue",
                "set", "sstream", "stack", "string", "tuple", "utility",
                "vector",
            ]
        out = []
        for h in headers:
            sc = _score(h, want)
            if sc >= 999:
                continue
            out.append({
                "trigger": h, "insert": h, "annotation": u"头文件",
                "annotation_en": "header", "kind": "t",
                "detail": _header_detail(h),
                "detail_en": _header_detail(h),
                "_score": sc,
            })
        out.sort(key=lambda d: (d["_score"], len(d["trigger"])))
        for d in out:
            d.pop("_score", None)
        return out[:60]

    def _accessor(self, text, prefix_start):
        j = prefix_start - 1
        while j >= 0 and text[j] in " \t":
            j -= 1
        if j < 0:
            return None, None
        if text[j] == ".":
            return "dot", self._receiver_before(text, j - 1)
        if text[j] == ":" and j - 1 >= 0 and text[j - 1] == ":":
            return "scope", self._receiver_before(text, j - 2)
        if text[j] == ">" and j - 1 >= 0 and text[j - 1] == "-":
            return "arrow", self._receiver_before(text, j - 2)
        return None, None

    def _receiver_before(self, text, end):
        """Root name of the expression ending at ``end``.

        Handles subscript chains (``arr[0][1]``) and call trailers
        (``make()``, ``v.back()``): for a call the callee name is returned,
        so a function with a known return type can resolve its members.
        """
        j = end
        while j >= 0 and text[j] in " \t":
            j -= 1
        while j >= 0:
            if text[j] == "]":
                depth = 1
                k = j - 1
                while k >= 0 and depth > 0:
                    if text[k] == "]":
                        depth += 1
                    elif text[k] == "[":
                        depth -= 1
                    k -= 1
                j = k
            elif text[j] == ")":
                depth = 1
                k = j - 1
                while k >= 0 and depth > 0:
                    if text[k] == ")":
                        depth += 1
                    elif text[k] == "(":
                        depth -= 1
                    k -= 1
                j = k
            else:
                break
            while j >= 0 and text[j] in " \t":
                j -= 1
        stop = j + 1
        while j >= 0 and (text[j].isalnum() or text[j] in "_:"):
            j -= 1
        return text[j + 1:stop]

    def _visible_items(self, a, offset, prefix, clangd_style):
        scope = a.scope_at(offset)
        seen = set()
        items = []
        while scope is not None:
            # Newest declaration first: a name redeclared in the same scope
            # (legal shadowing in nested blocks, or a later declaration)
            # must win over the earlier one instead of being deduped away.
            for sym in reversed(scope.symbols):
                if sym.name in seen or not sym.name:
                    continue
                # 前向声明：光标之后才出现的名字此时还不可用。
                if sym.name_offset >= offset:
                    continue
                if sym.kind == "macro" and not _macro_interval_active(
                        a.macro_events, sym.name, offset):
                    # #undef 已在该光标前终止定义：宏名不再可见，而
                    # define -> use -> #undef 窗口内的光标仍然可见。
                    continue
                seen.add(sym.name)
                items.append(self._candidate(sym, offset))
            scope = scope.parent
        return items

    def _member_items(self, a, receiver, accessor, offset, prefix,
                      clangd_style):
        if not receiver:
            return []
        target = None
        type_name = ""
        template_args = {}
        resolved = ""
        if receiver == "this":
            scope = a.scope_at(offset)
            while scope is not None and scope.kind != "type":
                scope = scope.parent
            target = scope
        else:
            sym = self._lookup(a, receiver, offset)
            if sym is not None and sym.target_scope is not None and \
                    sym.kind in ("namespace", "type", "enum"):
                target = sym.target_scope
            if sym is not None and target is None:
                resolved, type_name, template_args = \
                    self._resolve_member_type(a, sym, offset)
                if type_name == "auto":
                    # `for (auto& e : v) { e. }`: the parser types e as
                    # `auto`, losing the element type of the range.
                    elem = self._range_for_element_type(a, receiver, offset)
                    if elem:
                        resolved = elem
                        type_name = ca_types.type_base_name(resolved)
                        template_args = _extract_template_args(resolved)
            elif sym is None:
                type_name = ca_types.type_base_name(receiver)
                resolved = receiver
            if target is None and type_name:
                target = a.type_scopes.get(type_name)
        if target is None:
            # 标准容器（以及指向它的 typedef/using）走内置成员表。
            base, args = _container_type_args(resolved or type_name)
            if base and _std_member_db().get(base):
                return _std_member_items(base, args, prefix)
            return []
        seen = set()
        items = []
        self._collect_members(a, target, seen, items, offset, template_args)
        if not items:
            return []
        return items

    def _resolve_member_type(self, a, sym, offset):
        """Resolve a symbol's declared type through aliases and macros."""
        raw_type = sym.type or ""
        aliases = {}
        macros = {}
        known_types = set(a.type_scopes)
        for candidate in a.symbols:
            if candidate.name_offset >= offset:
                continue
            if candidate.kind == "alias":
                aliases[candidate.name] = candidate.type
            elif candidate.kind in ("type", "template type"):
                known_types.add(candidate.name)
        for (ev_name, ev_macro, dead_off) in a.macro_events:
            # Interval view: the define must precede the cursor and not
            # have been #undef'd before it.
            if ev_macro.offset >= offset:
                continue
            if dead_off is not None and offset >= dead_off:
                continue
            macros[ev_name] = ev_macro
        # One resolver handles language aliases, object-like macros,
        # function-like macro instantiation and nested alias chains.
        resolved = ca_types.resolve_type(
            raw_type, aliases, macros, a.using_std, known_types)
        return (resolved, ca_types.type_base_name(resolved),
                _extract_template_args(resolved))

    def _range_for_element_type(self, a, name, offset):
        """Element type of a ``for (auto& name : container)`` binding."""
        pattern = re.compile(
            r"\bfor\s*\(\s*(?:const\s+)?auto\s*(?:&&?)?\s*"
            + re.escape(name) + r"\s*:\s*([A-Za-z_]\w*)")
        for m in pattern.finditer(a.text):
            if m.start() > offset:
                break
            cont = self._lookup(a, m.group(1), m.start())
            if cont is None:
                continue
            resolved, _type_name, _targs = \
                self._resolve_member_type(a, cont, m.start())
            base, args = _container_type_args(resolved)
            if base in _MAP_TYPE_NAMES and len(args) >= 2:
                return "pair<%s, %s>" % (args[0], args[1])
            if args:
                return args[0]
        return ""

    def _collect_members(self, a, scope, seen, items, offset, template_args=None, depth=0):
        if scope is None or depth > 6:
            return
        for sym in scope.symbols:
            if sym.name in seen or not sym.name:
                continue
            if sym.kind in ("type", "enum") and sym.name == scope.name:
                continue
            seen.add(sym.name)
            items.append(self._candidate(sym, offset, template_args))
        for base in scope.base_types:
            self._collect_members(a, a.type_scopes.get(base), seen, items,
                                  offset, template_args, depth + 1)

    def _lookup(self, a, name, offset):
        scope = a.scope_at(offset)
        while scope is not None:
            hits = scope.by_name.get(name)
            if hits:
                visible = [s for s in hits if s.name_offset < offset]
                for sym in visible:
                    if sym.kind in ("variable", "parameter",
                                    "member variable"):
                        return sym
                if visible:
                    return visible[0]
            scope = scope.parent
        hits = a.by_name.get(name)
        if hits:
            visible = [s for s in hits if s.name_offset < offset]
            return visible[0] if visible else None
        return None

    def _candidate(self, sym, offset, template_args=None):
        name = sym.name
        kind = sym.kind
        detail = ""
        if kind in ("function", "method"):
            code = "m" if kind == "method" else "f"
            ann, ann_en = u"函数", "function"
            detail = sym.signature or sym.type
            # Substitute template parameters in signature
            if template_args and detail:
                detail = self._substitute_template(detail, template_args)
        elif kind in ("variable", "member variable", "parameter"):
            code = "v"
            ann = u"参数" if kind == "parameter" else u"变量"
            ann_en = "parameter" if kind == "parameter" else "variable"
            detail = _tidy_signature(sym.type or kind)
        elif kind in ("type", "alias", "template type"):
            code = "t"
            ann, ann_en = u"类型", "type"
            detail = sym.type or kind
        elif kind == "enum":
            code = "t"
            ann, ann_en = u"枚举", "enum"
            detail = sym.signature or sym.type
        elif kind == "enumerator":
            code = "c"
            ann, ann_en = u"枚举值", "enumerator"
            detail = sym.type or "enumerator"
        elif kind == "macro":
            code = "d"
            ann, ann_en = u"宏", "macro"
            detail = sym.signature or "macro"
        elif kind == "namespace":
            code = "u"
            ann, ann_en = u"命名空间", "namespace"
            detail = sym.type or "namespace"
        else:
            code = "u"
            ann, ann_en = u"符号", "symbol"
            detail = sym.type or kind
        return {
            "trigger": name,
            "insert": name,
            "annotation": ann,
            "annotation_en": ann_en,
            "kind": code,
            "detail": detail,
            "detail_en": detail,
        }

    def _substitute_template(self, text, template_args):
        """Substitute template parameter names with their actual types."""
        if not template_args:
            return text
        result = text
        for param, arg in template_args.items():
            # Replace template parameter names (whole word)
            import re
            result = re.sub(r'\b' + re.escape(param) + r'\b', arg, result)
        return result

    def _auto_types(self, a):
        """``auto`` 变量的推断类型：``auto it = v.find(x)`` 等。"""
        if a.auto_types is not None:
            return a.auto_types
        out = {}
        for m in _AUTO_CALL_RE.finditer(a.text):
            name, receiver, method = m.group(1), m.group(2), m.group(3)
            sym = self._lookup(a, receiver, m.end())
            recv_type = getattr(sym, "type", "") if sym is not None else ""
            if "<" not in recv_type:
                # 结构化解析会把模板实参抹掉（vector<int> -> vector），
                # 退回源码里的原始声明文本再取一次。
                found = _decl_pattern(receiver).search(a.text)
                if found:
                    recv_type = (found.group(1) + (found.group(2) or ""))
            if not recv_type:
                continue
            inferred = _method_result_type(recv_type, method)
            if inferred:
                out[name] = inferred
        a.auto_types = out
        return out

    def _apply_auto_types(self, a, items):
        """把变量补全里的 ``auto`` 详情换成推断出的真实类型。"""
        mapping = self._auto_types(a)
        if not mapping:
            return items
        for d in items:
            detail = d.get("detail")
            if not detail or not str(detail).startswith("auto"):
                continue
            inferred = mapping.get(d.get("trigger"))
            if inferred:
                d["detail"] = inferred
                d["detail_en"] = inferred
        return items

    # -- call context ------------------------------------------------------

    def call_info(self, text, offset, cache_key=None, version=None):
        """光标所在的函数调用上下文。

        返回 ``{name, signature, arg_index, arg_count, param}`` 或 ``None``：
          - ``name``      被调用函数名（``solve``、``v.push_back`` 取末段）
          - ``signature`` 同文件里找到的完整签名
          - ``arg_index`` 当前是第几个实参（0 起）
          - ``param``     该实参对应的形参声明
        状态栏用它显示 "当前调用签名 + 第几个参数"，比 hover 轻量。
        """
        a = self.analyze(text, cache_key, version)
        offset = max(0, min(offset, len(text)))
        if not a.tokens or a.in_comment(offset):
            return None
        open_index = self._enclosing_call(a, text, offset)
        if open_index < 0:
            return None
        name = self._callee_name(a, text, open_index)
        if not name:
            return None
        arg_index, arg_count = self._arg_position(a, text, open_index, offset)
        sym = self._lookup(a, name, offset)
        signature = ""
        if sym is not None and sym.kind in ("function", "method"):
            signature = _tidy_signature(sym.signature or "")
        params = _signature_params(signature)
        param = params[arg_index] if 0 <= arg_index < len(params) else ""
        return CallInfo(name, signature, arg_index,
                        max(arg_count, len(params)), param)

    def _enclosing_call(self, a, text, offset):
        """token 下标：光标所在的未闭合 ``(``；不在调用里返回 -1。"""
        depth = 0
        idx = bisect.bisect_left(a.token_starts, offset) - 1
        for i in range(idx, -1, -1):
            tok = a.tokens[i]
            if tok.kind != "op":
                continue
            s = text[tok.start:tok.end]
            if s in (")", "]", "}"):
                depth += 1
                continue
            if s not in ("(", "[", "{"):
                continue
            if depth:
                depth -= 1
                continue
            return i if s == "(" else -1
        return -1

    def _callee_name(self, a, text, open_index):
        j = open_index - 1
        if j < 0:
            return ""
        tok = a.tokens[j]
        if tok.kind == "id":
            return text[tok.start:tok.end]
        if text[tok.start:tok.end] == ">":
            # f<int>(...) / v.emplace_back<...>(...)：跳过模板实参
            depth = 1
            j -= 1
            while j >= 0 and depth > 0:
                prev = a.tokens[j]
                s = text[prev.start:prev.end]
                if s == ">":
                    depth += 1
                elif s == "<":
                    depth -= 1
                j -= 1
            if j >= 0 and a.tokens[j].kind == "id":
                return text[a.tokens[j].start:a.tokens[j].end]
        return ""

    def _arg_position(self, a, text, open_index, offset):
        """返回 (第几个实参, 已出现的实参总数)。"""
        depth = 0
        angle = 0
        index = 0
        count = 1
        toks = a.tokens
        for i in range(open_index + 1, len(toks)):
            tok = toks[i]
            if tok.start >= offset:
                break
            if tok.kind != "op":
                continue
            s = text[tok.start:tok.end]
            if s in ("(", "[", "{"):
                depth += 1
            elif s in (")", "]", "}"):
                depth -= 1
            elif s == "<":
                # 只把紧跟标识符、且能找到真正配对 '>' 的 '<' 当作模板
                # 参数列表起点；`x < y, z > w` 这类比较运算不能吞逗号
                # （XC-new-5）。
                if (i > 0 and toks[i - 1].kind == "id"
                        and self._template_close_index(toks, i + 1,
                                                       offset, text) >= 0):
                    angle += 1
            elif s == ">":
                if angle > 0:
                    angle -= 1
            elif s == ">>":
                # 嵌套模板末尾的 >> 视为两个右尖括号；纯移位不处理。
                if angle >= 2:
                    angle -= 2
                elif angle == 1:
                    angle -= 1
            elif s == "," and depth == 0 and angle == 0:
                index += 1
                count += 1
        return index, count

    def _template_close_index(self, toks, start, offset, text):
        """返回与 '<' 真正配对的右尖括号 token 下标，找不到返回 -1。

        用显式深度匹配 `<`/`>`（嵌套模板末尾的 `>>` 算两个）。配对的 '>'
        后面若还能起始一个表达式（标识符/数字/字符串，或 `- + ! ~ * & ( [`
        等一元运算符），说明它其实是比较运算的右操作数，不算模板闭合；
        只有后跟终止/分隔 token（`, ) } > ; {` 等）才是模板实参列表收尾
        （XC-new-5 / XC-new-8）。
        """
        depth = 1
        paren = 0
        for j in range(start, len(toks)):
            tok = toks[j]
            if tok.start >= offset:
                return -1
            if tok.kind != "op":
                continue
            s = text[tok.start:tok.end]
            if s in ("(", "[", "{"):
                paren += 1
            elif s in (")", "]", "}"):
                if paren == 0:
                    return -1  # 已越过当前调用的右括号
                paren -= 1
            elif s == "<":
                depth += 1
            elif s in (">", ">>"):
                depth -= 1 if s == ">" else 2
                if depth <= 0:
                    nxt = toks[j + 1] if j + 1 < len(toks) else None
                    if nxt is not None and nxt.start < offset:
                        if nxt.kind in ("id", "num", "str", "chr", "kw"):
                            return -1
                        if nxt.kind == "op" and text[nxt.start:nxt.end] in (
                                "(", "-", "+", "!", "~", "*", "&", "[",
                                "++", "--"):
                            # '>' 后紧跟 '(' 有两种可能：
                            #   a) 显式模板实参 + 调用：foo<T,U>(...)
                            #   b) 比较运算右操作数是括号表达式：x < y, z > (w)
                            # 用 '<' 后第一个 token 是否像模板实参来区分：
                            # 类型关键字 / 已知类型 / 大写开头的模板参数名
                            # （A、T、Key…）/ 含 :: 的限定名都判为模板（a）。
                            # 否则（小写普通标识符如 y）判为比较（b，XC-new-10）。
                            if text[nxt.start:nxt.end] == "(" and \
                                    self._arg_looks_like_template(toks, start,
                                                                  text):
                                return j
                            return -1
                    return j
        return -1

    def _arg_looks_like_template(self, toks, start, text):
        """`start` 是 '<' 之后第一个 token 的下标；判断它是否像模板实参。

        用于区分 `foo<T,U>(...)`（模板调用）与 `x < y, z > (w)`（比较）。
        模板实参通常是类型：基本类型关键字、已知类型名、大写开头的模板
        参数名（A/T/Key…）或 `std::`-风格的限定名。普通小写变量名则是
        比较运算的右操作数（XC-new-10）。
        """
        if start >= len(toks):
            return False
        tok = toks[start]
        word = text[tok.start:tok.end]
        if not word:
            return False
        if word in TYPE_KEYWORDS or word in KNOWN_TYPES:
            return True
        # 限定名 std::string / ns::T 等
        if "::" in text[tok.start:min(tok.end + 4, len(text))]:
            return True
        # 大写开头的标识符：模板参数名或用户类型的惯例写法
        if tok.kind == "id" and (word[0].isupper() or word[0] == "_"):
            return True
        return False

    def _finish_items(self, items, prefix, clangd_style, strict_prefix=False):
        max_score = 999 if clangd_style else 5
        seen = set()
        out = []
        for d in items:
            trig = d.get("trigger")
            if not trig or trig in seen:
                continue
            sc = _score(trig, prefix)
            if sc >= max_score:
                continue
            seen.add(trig)
            d = dict(d)
            d["_score"] = sc
            out.append(d)
        out.sort(key=lambda d: (d["_score"], len(d["trigger"]),
                                d["trigger"]))
        if prefix and any(d["_score"] <= 2 for d in out):
            if strict_prefix:
                # 全局补全：已经有真正的前缀命中（ve → vector）时，
                # 只保留前缀命中，move/reverse 这类子串结果不要。
                out = [d for d in out if d["_score"] <= 2]
            else:
                # 成员访问：保留子串匹配（back → push_back），但去掉
                # 纯子序列噪音。
                out = [d for d in out if d["_score"] <= 5]
        if len(out) > 200:
            out = out[:200]
        for d in out:
            d.pop("_score", None)
        return out

    # -- definitions -------------------------------------------------------

    def find_definitions(self, text, symbol, offset=0, cache_key=None,
                         version=None):
        a = self.analyze(text, cache_key, version)
        hits = a.by_name.get(symbol, ())
        out = []
        for sym in hits:
            score = 0
            if not self._visible(a, sym, offset):
                score += 5
            if sym.offset > offset:
                score += 2
            if sym.kind in ("function", "method") and sym.is_definition:
                score -= 1
            if sym.kind in ("type", "enum"):
                score -= 1
            if sym.kind in ("variable", "parameter", "member variable"):
                score -= 1
            label = sym.signature or (sym.type + " " + sym.name).strip()
            out.append({
                "line": sym.line,
                "col": sym.col,
                "offset": sym.name_offset,
                "label": label,
                "preview": label,
                "kind": sym.kind,
                "score": score,
                "is_definition": sym.is_definition,
            })
        out.sort(key=lambda d: (d["score"], abs(d["offset"] - offset),
                                d["line"]))
        dedup = set()
        uniq = []
        for d in out:
            key = (d["line"], d["col"])
            if key in dedup:
                continue
            dedup.add(key)
            uniq.append(d)
        self.stats["definitions"] += 1
        return uniq

    def _visible(self, a, sym, offset):
        scope = a.scope_at(offset)
        while scope is not None:
            if scope is sym.scope:
                return True
            scope = scope.parent
        return sym.scope is a.global_scope

    # -- diagnostics -------------------------------------------------------

    def diagnostics(self, text, cache_key=None, version=None):
        a = self.analyze(text, cache_key, version)
        return self._diag_dicts(a)

    @staticmethod
    def _diag_dicts(a):
        return [{
            "line": d.line,
            "col": d.col,
            "severity": d.severity,
            "en": d.en,
            "zh": d.zh,
            "code": d.code,
            "offset": d.offset,
        } for d in a.diags]

    @staticmethod
    def _basic_from_analysis(a):
        """Lexer-tier problems derived from an existing Analysis.

        Memoised on the Analysis so the check path and any later caller
        share one derivation instead of re-running the bracket and
        preprocessor sweeps over the same token stream.
        """
        problems = a.basic_problems
        if problems is None:
            diags = a.lex_diags + _bracket_diags(a.text, a.tokens) + \
                _pp_diags(a.text, a.tokens)
            diags.sort(key=lambda d: (d.offset, d.line, d.col))
            problems = [d.as_tuple() for d in diags]
            a.basic_problems = problems
        return problems

    def basic_checks_from_analysis(self, a):
        """``basic_checks`` for a caller that already holds an Analysis.

        Lets the instant-check path lex and parse once and take both the
        lexer tier and the structural diagnostics from that single run.
        """
        return self._basic_from_analysis(a)

    def diagnostics_from_analysis(self, a):
        """``diagnostics`` for a caller that already holds an Analysis."""
        return self._diag_dicts(a)

    def basic_checks(self, text, cache_key=None, version=None):
        """Lexer-only instant checks (no structural parse).

        Runs in a background thread on every edit, so it deliberately skips
        the parser and reports only problems the token stream can prove:
        brackets, literals/comments, full-width punctuation, and malformed
        preprocessor directives.
        """
        # Content key first: callers pass versions that change on every
        # edit, but re-checking a byte-identical buffer must not re-lex it.
        sig = self._text_sig(text)
        hit = self._check_text_cache.get(sig)
        if hit is not None and (hit[0] is text or hit[0] == text):
            return hit[1]
        if cache_key is not None:
            hit = self._check_cache.get(cache_key)
            if hit is not None and hit[0] == version and \
                    hit[1] == len(text) and \
                    (hit[2] is text or hit[2] == text):
                return hit[3]
        # Share the incremental analysis: while typing, the completion path
        # has almost always just analysed this exact text (the check cache
        # never hits because text and version change together).  Deriving
        # the basic diags from the shared token stream avoids a second
        # full lex per keystroke; the result is memoised on the Analysis.
        #
        # Only an *already cached* analysis is reused.  Forcing one here
        # was measured and rejected: the incremental analysis costs as much
        # as the standalone lex it would replace (41-49ms vs 34-40ms on a
        # 31KB buffer), so the check gets no faster, and it would also run
        # the structural parser on a path that is documented as lexer-only.
        shared = None
        cand = self._text_cache.get(sig)
        if cand is not None and (cand.text is text or cand.text == text):
            shared = cand
        if shared is None and cache_key is not None:
            cand = self._cache.get(cache_key)
            if cand is not None and (cand.text is text or cand.text == text):
                shared = cand
        if shared is not None:
            problems = self._basic_from_analysis(shared)
            if cache_key is not None:
                if cache_key in self._check_cache:
                    try:
                        self._check_order.remove(cache_key)
                    except ValueError:
                        pass
                self._check_cache[cache_key] = (
                    version, len(text), text, problems)
                self._check_order.append(cache_key)
                while len(self._check_order) > 8:
                    old = self._check_order.pop(0)
                    self._check_cache.pop(old, None)
            self._check_text_cache[sig] = (text, problems)
            while len(self._check_text_cache) > 4:
                self._check_text_cache.pop(next(iter(self._check_text_cache)))
            return problems
        t0 = time.perf_counter()
        starts = _line_starts(text)
        states = [_NORMAL_STATE] * (len(starts) + 1)
        tokens, lex_diags, _comments = _lex(
            text, 0, 0, 0, _NORMAL_STATE, states, [])
        diags = lex_diags + _bracket_diags(text, tokens) + \
            _pp_diags(text, tokens)
        diags.sort(key=lambda d: (d.offset, d.line, d.col))
        problems = [d.as_tuple() for d in diags]
        if cache_key is not None:
            if cache_key in self._check_cache:
                try:
                    self._check_order.remove(cache_key)
                except ValueError:
                    pass
            self._check_cache[cache_key] = (
                version, len(text), text, problems)
            self._check_order.append(cache_key)
            while len(self._check_order) > 8:
                old = self._check_order.pop(0)
                self._check_cache.pop(old, None)
        self.stats["checks"] += 1
        self.stats["last_check_ms"] = (time.perf_counter() - t0) * 1000.0
        self._check_text_cache[sig] = (text, problems)
        while len(self._check_text_cache) > 4:
            self._check_text_cache.pop(next(iter(self._check_text_cache)))
        return problems


_ENGINE = FastEngine()


def engine():
    return _ENGINE


def is_warm(text):
    """True if ``text`` (exact content) already has an Analysis in cache.

    A hit means the next ``complete()`` for identical text avoids parsing.
    """
    with _ENGINE._lock:
        cached = _ENGINE._text_cache.get(_ENGINE._text_sig(text))
        return cached is not None and (cached.text is text or cached.text == text)


_PRE_ENGINE = FastEngine()


def prewarm(text):
    """Analyse ``text`` incrementally on a worker-owned engine in the caller's
    (background) thread and publish the result into the shared text cache.

    The worker keeps its own incremental chain for subsequent prewarms; parser
    snapshots are one-shot and claimed under ``_CP_CLAIM_LOCK``, so sharing an
    ``Analysis`` between the two chains cannot corrupt a snapshot.
    """
    a = _PRE_ENGINE.analyze(text, cache_key=("prewarm",), version=None)
    with _ENGINE._lock:
        _ENGINE._store_text(_ENGINE._text_sig(text), a)
    return True


def analyze(text, cache_key=None, version=None):
    return _ENGINE.analyze(text, cache_key, version)


def complete(text, offset, prefix=None, cache_key=None, version=None,
             clangd_style=True):
    return _ENGINE.complete(text, offset, prefix, cache_key, version,
                            clangd_style)


def find_definitions(text, symbol, offset=0, cache_key=None, version=None):
    return _ENGINE.find_definitions(text, symbol, offset, cache_key, version)


def call_info(text, offset, cache_key=None, version=None):
    return _ENGINE.call_info(text, offset, cache_key, version)


def diagnostics(text, cache_key=None, version=None):
    return _ENGINE.diagnostics(text, cache_key, version)


def basic_checks(text, cache_key=None, version=None):
    return _ENGINE.basic_checks(text, cache_key, version)


def basic_checks_from_analysis(a):
    return _ENGINE.basic_checks_from_analysis(a)


def diagnostics_from_analysis(a):
    return _ENGINE.diagnostics_from_analysis(a)
