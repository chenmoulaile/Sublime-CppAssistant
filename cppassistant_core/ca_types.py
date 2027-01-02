# -*- coding: utf-8 -*-
"""Small, dependency-free helpers for C++ macro and type-alias completion."""

import re


STD_TYPE_BASES = frozenset((
    "array", "atomic", "bitset", "deque", "exception", "forward_list",
    "ifstream", "istream", "istringstream", "list", "map", "multimap",
    "mutex", "optional", "ostream", "ofstream", "ostringstream", "pair",
    "priority_queue", "queue", "set", "shared_ptr", "span", "stack",
    "string", "string_view", "stringstream", "thread", "tuple",
    "unordered_map", "unordered_multimap", "unordered_multiset",
    "unordered_set", "unique_ptr", "variant", "vector", "weak_ptr",
    "wstring", "wstring_view", "tree", "gp_hash_table", "cc_hash_table",
))

_MACRO_RE = re.compile(
    r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)")
_UNDEF_RE = re.compile(
    r"^[ \t]*#[ \t]*undef[ \t]+([A-Za-z_]\w*)")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*$")


class Macro(object):
    """Structured replacement text for one object-like or function-like macro."""

    __slots__ = ("name", "params", "body", "is_function", "offset", "line",
                 "col", "undefined_at")

    def __init__(self, name, params, body, is_function, offset, line, col,
                 undefined_at=None):
        self.name = name
        self.params = list(params or ())
        self.body = body
        self.is_function = bool(is_function)
        self.offset = offset
        self.line = line
        self.col = col
        # Offset of the ``#undef`` that ended this definition (parser-side
        # bookkeeping); ``None`` while the definition is still live.
        self.undefined_at = undefined_at

    def definition(self):
        if self.is_function:
            return "#define %s(%s) %s" % (
                self.name, ",".join(self.params), self.body)
        return "#define %s %s" % (self.name, self.body)


def parse_macro_history(text):
    """Return ordered directives as ``("define", Macro, offset)`` /
    ``("undef", name, offset)`` without evaluating conditionals.

    Offsets are directive starts in file order (monotonically increasing).
    """
    lines = text.splitlines(True)
    events = []
    index = 0
    start = 0
    line = 1
    while index < len(lines):
        raw = lines[index].rstrip("\r\n")
        consumed = 1
        while raw.endswith("\\") and index + consumed < len(lines):
            raw = raw[:-1] + " " + lines[index + consumed].rstrip("\r\n")
            consumed += 1
        end = start + sum(len(lines[index + i]) for i in range(consumed))
        match = _MACRO_RE.match(raw)
        if match is None:
            match = _UNDEF_RE.match(raw)
            if match is not None:
                events.append(("undef", match.group(1), start))
            start = end
            line += consumed
            index += consumed
            continue
        name = match.group(1)
        rest = raw[match.end():]
        params = []
        is_function = bool(rest and rest[0] == "(")
        if is_function:
            close = rest.find(")")
            if close < 0:
                start = end
                line += consumed
                index += consumed
                continue
            params_text = rest[1:close]
            params = [part.strip() for part in params_text.split(",")
                      if _IDENTIFIER_RE.match(part.strip())]
            body = rest[close + 1:].strip()
        else:
            body = rest.strip()
        # ``start`` is always the first offset of the directive line, so the
        # column is 1 exactly like the previous per-line rfind produced.
        events.append(("define",
                       Macro(name, params, body, is_function, start, line, 1),
                       start))
        start = end
        line += consumed
        index += consumed
    return events


def pair_macro_events(history):
    """Fold directives into ``(name, macro, dead_offset|None)`` intervals.

    ``dead_offset`` is the offset of the ``#undef`` that ended the interval
    (``None`` while active at end of file).  A later define of the same name
    closes the previous interval and starts a new one; an ``#undef`` without
    a live define is ignored.
    """
    events = []
    open_index = {}
    for event in history:
        if event[0] == "define":
            macro = event[1]
            previous = open_index.get(macro.name)
            if previous is not None and events[previous][2] is None:
                ev_name, ev_macro, _dead = events[previous]
                events[previous] = (ev_name, ev_macro, macro.offset)
            events.append((macro.name, macro, None))
            open_index[macro.name] = len(events) - 1
        else:
            name, offset = event[1], event[2]
            idx = open_index.pop(name, None)
            if idx is not None:
                ev_name, ev_macro, _dead = events[idx]
                events[idx] = (ev_name, ev_macro, offset)
    return events


def parse_macros(text, limit=None):
    """Return ``{name: Macro}`` without evaluating conditional directives.

    ``#undef`` is honoured in line order, so ``define -> undef -> redefine``
    keeps the last body while ``undef`` at the end removes the macro.  With
    ``limit`` (a text offset) only directives that start before that offset
    are applied, which yields the exact preprocessor state at the cursor;
    directive starts are monotonically increasing, so scanning can stop at
    the first one past the limit.

    A function-like macro is recognised only when ``(`` immediately follows
    the macro name.  Whitespace before ``(`` therefore remains an object-like
    macro, matching the C/C++ preprocessor rule.

    Line/column are derived from a running counter instead of rescanning
    ``text`` per directive (``text.count`` per line was quadratic overall).
    """
    macros = {}
    for event in parse_macro_history(text):
        if limit is not None and event[2] >= limit:
            break
        if event[0] == "define":
            macros[event[1].name] = event[1]
        else:
            macros.pop(event[1], None)
    return macros


def normalize_type(type_text):
    """Collapse token-spacing while preserving nested template structure."""
    value = str(type_text or "").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*::\s*", "::", value)
    value = re.sub(r"\s*<\s*", "<", value)
    value = re.sub(r"\s*>\s*", ">", value)
    value = re.sub(r"\s*,\s*", ", ", value)
    value = re.sub(r"\s*&\s*", "&", value)
    value = re.sub(r"\s*\*\s*", "*", value)
    value = re.sub(
        r"^(?:(?:const|volatile|typename)\b\s*)+", "", value)
    # Member lookup cares about the pointee/referent type, not pointer shape.
    value = value.replace("*", "").replace("&", "").strip()
    return value


def split_type_args(text):
    """Split template arguments only at top-level commas."""
    parts = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "<":
            depth += 1
        elif char == ">":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def type_base_and_args(type_text):
    """Return ``(qualified_base, args, canonical_type)`` for an outer template."""
    value = normalize_type(type_text)
    if "<" not in value:
        return value, [], value
    depth = 0
    close = -1
    for index, char in enumerate(value):
        if char == "<":
            depth += 1
        elif char == ">":
            depth -= 1
            if depth == 0:
                close = index
                break
    if close != len(value) - 1:
        return value, [], value
    base = value[:value.index("<")].strip()
    args = split_type_args(value[value.index("<") + 1:close])
    return base, args, value


def type_base_name(type_text):
    base, _args, _canonical = type_base_and_args(type_text)
    return base.split("::")[-1].strip()


def container_type_args(type_text):
    """Return the unqualified container name and its outer template args."""
    base, args, _canonical = type_base_and_args(type_text)
    return base.split("::")[-1].strip(), args


def _substitute(body, mapping):
    """Replace every parameter occurrence in one scan of ``body``.

    C preprocessor semantics: each parameter is replaced by the argument
    text captured *before* substitution starts, and the inserted text is
    never rescanned by the other parameters' replacements.  The old
    per-parameter passes rewrote an argument that spelled another
    parameter's name (``#define Map(K,V) std::map<K,V>`` called as
    ``Map<V, int>`` collapsed to ``std::map<int, int>``).
    """
    if not mapping:
        return body
    pattern = re.compile(
        r"\b(?:" + "|".join(re.escape(name) for name in sorted(
            mapping, key=len, reverse=True)) + r")\b")
    return pattern.sub(lambda m: mapping[m.group(0)], body)


def _split_call_args(text):
    """Split macro-call arguments at top-level commas (parens and angles)."""
    parts = []
    paren = 0
    angle = 0
    start = 0
    for index, char in enumerate(text):
        if char == "(":
            paren += 1
        elif char == ")":
            paren -= 1
        elif char == "<":
            angle += 1
        elif char == ">":
            angle = max(0, angle - 1)
        elif char == "," and paren == 0 and angle == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def resolve_type(type_text, aliases=None, macros=None, using_std=False,
                 known_types=None, _seen=None):
    """Follow language aliases and instantiable type macros with cycle guards."""
    aliases = aliases or {}
    macros = macros or {}
    known = set(known_types or ()) | set(STD_TYPE_BASES)
    seen = set() if _seen is None else _seen
    value = normalize_type(type_text)
    if not value:
        return value
    base, args, canonical = type_base_and_args(value)
    short = base.split("::")[-1].strip()
    key = (base, tuple(args))
    if key in seen:
        return canonical
    seen.add(key)
    resolved_args = [resolve_type(arg, aliases, macros, using_std, known, seen)
                     for arg in args]

    if base in aliases:
        target = normalize_type(aliases[base])
        return resolve_type(target, aliases, macros, using_std, known, seen)
    # Function-like macro in true call form: ``VEC(int)`` (the ``Vec<int>``
    # angle form is handled by the ``args`` path below).  Only an exact
    # parameter-count match instantiates; anything else falls through so
    # decltype/function-pointer spellings stay untouched.
    if base.endswith(")") and "(" in base:
        open_idx = base.index("(")
        call_name = base[:open_idx].strip()
        call_args = _split_call_args(base[open_idx + 1:-1])
        call_macro = macros.get(call_name)
        if call_macro is not None and call_macro.is_function and \
                len(call_args) == len(call_macro.params):
            mapping = dict(zip(
                call_macro.params,
                [resolve_type(arg, aliases, macros, using_std, known, seen)
                 for arg in call_args]))
            replacement = _substitute(call_macro.body, mapping)
            return resolve_type(replacement, aliases, macros, using_std,
                                known, seen)
    macro = macros.get(base)
    if macro is not None:
        if macro.is_function:
            if len(args) != len(macro.params):
                return canonical
            mapping = dict(zip(macro.params, resolved_args))
            replacement = _substitute(macro.body, mapping)
        else:
            replacement = macro.body
        return resolve_type(replacement, aliases, macros, using_std, known, seen)

    # Qualify standard containers only when the source did (or with
    # ``using namespace std``).  Keeping unqualified spellings intact avoids
    # changing existing signature details while member lookup still works.
    if (using_std or base.startswith("std::")) and \
            "::" not in base and short in STD_TYPE_BASES:
        base = "std::" + short
    if resolved_args:
        return base + "<" + ", ".join(resolved_args) + ">"
    return base


# C++ fundamental types: a macro expanding to one of these types a
# declaration just as well as a container macro does (`#define ll long long`
# is the classic competitive-programming alias).  Without them,
# `ll x = 1;` typed nothing and #undef semantics were unobservable there.
FUNDAMENTAL_TYPES = frozenset((
    "bool", "char", "double", "float", "int", "long", "long double",
    "long long", "short", "signed", "unsigned", "unsigned int",
    "unsigned long", "unsigned long long", "void", "wchar_t",
    "__int128", "unsigned __int128",
))


def is_type_like(type_text, aliases=None, macros=None, using_std=False,
                 known_types=None):
    """Conservatively accept only macro/alias expansions that name a type."""
    aliases = aliases or {}
    macros = macros or {}
    known = set(known_types or ()) | set(STD_TYPE_BASES)
    resolved = resolve_type(type_text, aliases, macros, using_std, known)
    base = type_base_name(resolved)
    return base in known or base in FUNDAMENTAL_TYPES


class Diagnostic(object):
    """A single diagnostic, dict-compatible for legacy callers.

    ``__slots__`` mirrors the same-file ``Macro`` precedent; ``__getitem__``,
    ``get``, ``__contains__`` and ``items`` keep dictionary-style readers
    (``d["line"]``, ``d.get("sev_en")``) working without rewriting call sites.
    ``sev`` is the numeric LSP severity (1 = error, 2 = warning);
    ``sev_en`` is the rendered severity text.
    """

    __slots__ = ("file", "line", "col", "sev", "sev_en", "code", "msg", "zh",
                 "ctx", "ctx_zh", "notes", "tier")

    _FIELD_NAMES = ("file", "line", "col", "sev", "sev_en", "code", "msg",
                    "zh", "ctx", "ctx_zh", "notes", "tier")

    def __init__(self, file="", line=0, col=0, sev=0, sev_en="error",
                 code="", msg="", zh="", ctx="", ctx_zh="", notes=None,
                 tier="basic"):
        self.file = file
        self.line = line
        self.col = col
        self.sev = sev
        self.sev_en = sev_en
        self.code = code
        self.msg = msg
        self.zh = zh
        self.ctx = ctx
        self.ctx_zh = ctx_zh
        self.notes = list(notes) if notes else []
        self.tier = tier

    def __getitem__(self, key):
        if key in self._FIELD_NAMES:
            return getattr(self, key)
        raise KeyError(key)

    def __setitem__(self, key, value):
        if key in self._FIELD_NAMES:
            setattr(self, key, value)
            return
        raise KeyError(key)

    def __contains__(self, key):
        return key in self._FIELD_NAMES

    def get(self, key, default=None):
        if key in self._FIELD_NAMES:
            return getattr(self, key)
        return default

    def keys(self):
        return list(self._FIELD_NAMES)

    def items(self):
        return [(k, getattr(self, k)) for k in self._FIELD_NAMES]

    def to_dict(self):
        return dict((k, getattr(self, k)) for k in self._FIELD_NAMES)

    def __eq__(self, other):
        if isinstance(other, Diagnostic):
            return self.to_dict() == other.to_dict()
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __repr__(self):
        return "Diagnostic(line=%r, col=%r, sev_en=%r, code=%r, tier=%r)" % (
            self.line, self.col, self.sev_en, self.code, self.tier)

