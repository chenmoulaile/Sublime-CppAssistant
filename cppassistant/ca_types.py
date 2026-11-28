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
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*$")


class Macro(object):
    """Structured replacement text for one object-like or function-like macro."""

    __slots__ = ("name", "params", "body", "is_function", "offset", "line",
                 "col")

    def __init__(self, name, params, body, is_function, offset, line, col):
        self.name = name
        self.params = list(params or ())
        self.body = body
        self.is_function = bool(is_function)
        self.offset = offset
        self.line = line
        self.col = col

    def definition(self):
        if self.is_function:
            return "#define %s(%s) %s" % (
                self.name, ",".join(self.params), self.body)
        return "#define %s %s" % (self.name, self.body)


def parse_macros(text):
    """Return ``{name: Macro}`` without evaluating conditional directives.

    A function-like macro is recognised only when ``(`` immediately follows
    the macro name.  Whitespace before ``(`` therefore remains an object-like
    macro, matching the C/C++ preprocessor rule.
    """
    lines = text.splitlines(True)
    macros = {}
    index = 0
    offset = 0
    while index < len(lines):
        raw = lines[index].rstrip("\r\n")
        start = offset
        offset += len(lines[index])
        while raw.endswith("\\") and index + 1 < len(lines):
            raw = raw[:-1] + " " + lines[index + 1].rstrip("\r\n")
            index += 1
            offset += len(lines[index])
        line = text.count("\n", 0, start) + 1
        col = start - text.rfind("\n", 0, start)
        match = _MACRO_RE.match(raw)
        if match is None:
            index += 1
            continue
        name = match.group(1)
        rest = raw[match.end():]
        params = []
        is_function = bool(rest and rest[0] == "(")
        if is_function:
            close = rest.find(")")
            if close < 0:
                index += 1
                continue
            params_text = rest[1:close]
            params = [part.strip() for part in params_text.split(",")
                      if _IDENTIFIER_RE.match(part.strip())]
            body = rest[close + 1:].strip()
        else:
            body = rest.strip()
        macros[name] = Macro(name, params, body, is_function, start, line, col)
        index += 1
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
    result = body
    for name, value in mapping.items():
        result = re.sub(r"\b" + re.escape(name) + r"\b", value, result)
    return result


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


def is_type_like(type_text, aliases=None, macros=None, using_std=False,
                 known_types=None):
    """Conservatively accept only macro/alias expansions that name a type."""
    aliases = aliases or {}
    macros = macros or {}
    known = set(known_types or ()) | set(STD_TYPE_BASES)
    resolved = resolve_type(type_text, aliases, macros, using_std, known)
    return type_base_name(resolved) in known
