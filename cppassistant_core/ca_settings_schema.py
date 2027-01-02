# -*- coding: utf-8 -*-
"""设置项单一事实来源（schema）。

每个键登记：默认值、类型、校验区间 / 可选值、中英说明。三个消费者都从这里
取数，不再各自硬编码：

* ``CppAssistant.sublime-settings`` —— 声明的键与默认值必须与 SCHEMA 一致
  （``tests/test_config.py`` 的防漂移测试强制这一点）；
* ``cppassistant_core/ca_config.validate`` —— 遍历 SCHEMA 校验，不再维护
  CXX_STANDARDS / LINT_ENGINES / DISPLAY_LANGUAGES / MENU_LANGUAGES 重复表；
* ``CppAssistant._s(key)`` —— 未显式传 default 时用 ``default(key)``。

纯标准库实现，不依赖 sublime；语法保持 Python 3.3 兼容（禁 f-string、
变量注解、async/await、walrus、match）。

字段说明：

* ``default``  默认值（必须与设置文件里声明的值一致）
* ``type``     bool / int / number / str / list / str_or_dict
* ``min`` ``max``  数值区间（int / number 才有）
* ``choices``  允许的字符串取值（str 才有）
* ``legacy``   旧版兼容键：不写入设置文件、不参与校验与防漂移测试
* ``en`` ``zh``   键的中英说明
"""


def _entry(default, type_, en, zh, **extra):
    meta = {"default": default, "type": type_, "en": en, "zh": zh}
    meta.update(extra)
    return meta


# C++ 标准名（-std= 标志）。c++2a/2b/2c 是旧草案名，仍被编译器接受。
CXX_STANDARD_CHOICES = (
    "c++98", "c++03", "c++11", "c++14", "c++17", "c++20", "c++23",
    "c++2a", "c++2b", "c++2c",
    "gnu++98", "gnu++03", "gnu++11", "gnu++14", "gnu++17", "gnu++20",
    "gnu++23", "gnu++2a", "gnu++2b", "gnu++2c",
)

CLANG_FORMAT_STYLE_DEFAULT = (
    "{ BasedOnStyle: Google, IndentWidth: 4, ColumnLimit: 100, "
    "AccessModifierOffset: -4, DerivePointerAlignment: false, "
    "PointerAlignment: Left, AllowShortIfStatementsOnASingleLine: false, "
    "AllowShortLoopsOnASingleLine: false, "
    "AllowShortCaseLabelsOnASingleLine: false, "
    "AllowShortFunctionsOnASingleLine: Inline, SortIncludes: Never, "
    "FixNamespaceComments: false, AlignConsecutiveAssignments: false, "
    "AlignConsecutiveDeclarations: false, AlignTrailingComments: false, "
    "InsertBraces: false }"
)

SCHEMA = {
    # ---------------- Completion ----------------
    "enable_completions": _entry(
        True, "bool",
        u"Master switch for smart completions.",
        u"智能补全总开关。"),
    "prewarm_analysis": _entry(
        True, "bool",
        u"Pre-analyze the buffer in a background thread between keystrokes so completion hits cache instead of blocking on parsing.",
        u"按键间隙在后台预解析当前文件，让补全弹窗直接命中缓存、不卡在解析上。"),
    "completion_engine": _entry(
        "builtin", "str",
        u"Completion engine: builtin / auto / clangd.",
        u"补全引擎：builtin / auto / clangd。",
        choices=("builtin", "auto", "clangd")),
    "builtin_uses_libclang": _entry(
        False, "bool",
        u"Allow libclang in builtin mode.",
        u"builtin 模式下是否仍加载 libclang。"),
    "enable_fast_engine": _entry(
        True, "bool",
        u"Use FastEngine as the built-in fallback layer.",
        u"是否使用 FastEngine 作为内置回退层。"),
    "enable_libclang_engine": _entry(
        True, "bool",
        u"Auto-discover libclang; does nothing when absent.",
        u"是否自动发现 libclang（缺失时无操作）。"),
    "libclang_path": _entry(
        "", "str",
        u"Path to libclang shared library or its directory.",
        u"libclang 共享库路径或其所在目录。"),
    "libclang_args": _entry(
        [], "list",
        u"Extra arguments passed to libclang.",
        u"传给 libclang 的额外参数。"),
    "libclang_pch": _entry(
        True, "bool",
        u"Build and reuse a PCH for the universal header.",
        u"是否为万能头构建并复用 PCH。"),
    "libclang_completion": _entry(
        True, "bool",
        u"Use libclang for semantic completion when warm.",
        u"翻译单元预热时是否用 libclang 语义补全。"),
    "libclang_goto": _entry(
        True, "bool",
        u"Use libclang for cross-file go-to-definition when warm.",
        u"翻译单元预热时是否用 libclang 做跨文件 F12。"),
    "clangd_binary": _entry(
        "", "str",
        u"Path to the clangd executable; empty = look up on PATH.",
        u"clangd 可执行文件路径；空则在 PATH 查找。"),
    "clangd_args": _entry(
        [], "list",
        u"Extra command-line arguments passed to clangd.",
        u"传给 clangd 的额外参数。"),
    "clangd_completion_wait_ms": _entry(
        40, "int",
        u"Maximum time (ms) to wait synchronously for clangd completions.",
        u"同步等待 clangd 补全结果的最长时间（毫秒）。",
        min=0, max=2000),
    "clangd_extra_fallback_flags": _entry(
        [], "list",
        u"Extra clangd fallbackFlags when there is no compile database.",
        u"无 compile_commands.json 时的额外 clangd fallbackFlags。"),
    "clangd_working_dir": _entry(
        "", "str",
        u"clangd working directory (project root); empty = file directory.",
        u"clangd 工作目录（项目根）；空则用当前文件目录。"),
    "enable_clangd_style_completion": _entry(
        True, "bool",
        u"LSP-clangd style completion (fuzzy fallback allowed).",
        u"是否启用 LSP-clangd 风格补全（允许模糊兜底）。"),
    "auto_insert_includes": _entry(
        True, "bool",
        u"Insert the matching #include when a completion is accepted.",
        u"补全被接受时是否自动插入匹配的 #include。"),
    "cpp_auto_insert_pbds_includes": _entry(
        True, "bool",
        u"Insert PBDS headers automatically.",
        u"是否自动插入 PBDS 头文件。"),
    "fix_duplicate_parens": _entry(
        True, "bool",
        u"Repair duplicated parentheses after accepting a completion.",
        u"接受补全后是否修复重复括号。"),
    "show_status_hint": _entry(
        True, "bool",
        u"Show completion source and signature hints in the status bar.",
        u"是否在状态栏显示补全来源与签名提示。"),
    "enable_hover": _entry(
        True, "bool",
        u"Show clangd hover documentation popups.",
        u"是否显示 clangd 悬浮文档弹窗。"),
    "enable_signature_help": _entry(
        True, "bool",
        u"Show overload signatures inside a call parenthesis.",
        u"是否在函数调用括号内显示重载签名。"),
    "enable_clangd_engine": _entry(
        False, "bool",
        u"Legacy boolean switch honoured when completion_engine is absent.",
        u"旧版布尔开关（未写 completion_engine 时仍然生效）。",
        legacy=True),

    # ---------------- Linting ----------------
    "enable_linting": _entry(
        True, "bool",
        u"Master switch for live syntax checking.",
        u"实时语法检查总开关。"),
    "lint_engine": _entry(
        "compiler", "str",
        u"Diagnostic engine: compiler / clangd / libclang.",
        u"诊断引擎：compiler / clangd / libclang。",
        choices=("compiler", "clangd", "libclang")),
    "instant_basic_check": _entry(
        True, "bool",
        u"Instant pure-Python basic checks while typing.",
        u"边输入边跑的即时基础检查。"),
    "lint_debounce": _entry(
        0.5, "number",
        u"Seconds of idle typing before the full compiler check starts.",
        u"输入空闲多久后启动完整编译器检查（秒）。",
        min=0, max=5),
    "lint_timeout": _entry(
        12, "number",
        u"Timeout (seconds) for a single compiler check.",
        u"单次编译器检查超时（秒）。",
        min=0.5, max=120),
    "enable_pch": _entry(
        True, "bool",
        u"Precompiled-header speedup for bits/stdc++.h.",
        u"是否为 bits/stdc++.h 启用预编译头加速。"),
    "show_phantoms": _entry(
        False, "bool",
        u"Show inline error phantoms below the error line.",
        u"是否在报错行下方显示内联错误幽灵。"),
    "inline_diagnostics": _entry(
        "all", "str",
        u"End-of-line diagnostic message: all (errors + warnings) / "
        u"errors (errors only) / off.",
        u"行末诊断消息：all（错误+警告）/ errors（仅错误）/ off（关闭）。",
        choices=("all", "errors", "off")),
    "compiler_extra_args": _entry(
        [], "list",
        u"Extra arguments passed to the compiler.",
        u"传给编译器的额外参数。"),
    "include_paths": _entry(
        [], "list",
        u"Extra header search directories.",
        u"额外头文件搜索目录。"),

    # ---------------- Diagnostics Filtering ----------------
    "suppress_unused_warnings": _entry(
        True, "bool",
        u"Suppress unused variable warnings (CSP-S/NOIP style).",
        u"是否抑制未使用变量警告（CSP-S/NOIP 风格）。"),
    "diagnostic_filters": _entry(
        [], "list",
        u"Additional warning codes to suppress.",
        u"追加诊断过滤器：要抑制的警告代码。"),

    # ---------------- Display & Language ----------------
    "display_language": _entry(
        "en", "str",
        u"Diagnostic and completion detail language: en / zh / both.",
        u"诊断显示语言与补全详情语言：en / zh / both。",
        choices=("en", "zh", "both")),
    "menu_language": _entry(
        "en", "str",
        u"Menu language: en or zh.",
        u"菜单语言：en 或 zh。",
        choices=("en", "zh")),
    "cxx_standard": _entry(
        "c++14", "str",
        u"C++ standard used for -std= and clangd fallbackFlags.",
        u"C++ 标准（用于 -std= 标志与 clangd fallbackFlags）。",
        choices=CXX_STANDARD_CHOICES),
    "compiler_path": _entry(
        "", "str",
        u"Compiler executable path; empty = look up on PATH.",
        u"编译器可执行文件路径；空则在 PATH 查找。"),
    "diagnostics_gutter_marker": _entry(
        "auto", "str",
        u"Gutter icon for diagnostics: auto, a built-in icon name, "
        u"a PNG path, or an empty string to disable.",
        u"诊断行号栏图标：auto、内置图标名、PNG 路径；空串表示关闭。"),

    # ---------------- Formatting ----------------
    "indent_width": _entry(
        4, "number",
        u"Indent width used by the fallback formatter.",
        u"回退格式化器使用的缩进宽度。",
        min=1, max=16),
    "format_on_save": _entry(
        False, "bool",
        u"Format the whole document on save.",
        u"是否在保存时格式化整个文档。"),
    "clang_format_path": _entry(
        "", "str",
        u"clang-format path; empty = look up on PATH.",
        u"clang-format 路径；空则在 PATH 查找。"),
    "clang_format_style": _entry(
        CLANG_FORMAT_STYLE_DEFAULT, "str_or_dict",
        u"jiangly-style clang-format config (string or object).",
        u"jiangly 风格 clang-format 配置（字符串或对象）。"),
}


def default(key):
    """``key`` 的默认值；未知键返回 None。"""
    meta = SCHEMA.get(key)
    if meta is None:
        return None
    return meta["default"]


def choices(key):
    """``key`` 允许的字符串取值；没有约束时返回 None。"""
    meta = SCHEMA.get(key)
    if meta is None:
        return None
    return meta.get("choices")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _problem(key, value, en, zh):
    return {"key": key, "value": value, "en": en, "zh": zh}


def _check_type(out, key, value, type_):
    if type_ == "bool":
        if not isinstance(value, bool):
            out.append(_problem(
                key, value,
                u"%s must be true or false" % key,
                u"%s 必须是 true 或 false" % key))
            return False
    elif type_ == "int":
        if not _is_int(value):
            out.append(_problem(
                key, value,
                u"%s must be an integer" % key,
                u"%s 必须是整数" % key))
            return False
    elif type_ == "number":
        if not _is_number(value):
            out.append(_problem(
                key, value,
                u"%s must be a number" % key,
                u"%s 必须是数字" % key))
            return False
    elif type_ == "str":
        if not isinstance(value, str):
            out.append(_problem(
                key, value,
                u"%s must be a string" % key,
                u"%s 必须是字符串" % key))
            return False
    elif type_ == "list":
        if not isinstance(value, list) or \
                any(not isinstance(v, str) for v in value):
            out.append(_problem(
                key, value,
                u"%s must be a list of strings" % key,
                u"%s 必须是字符串列表" % key))
            return False
    elif type_ == "str_or_dict":
        if not isinstance(value, (str, dict)):
            out.append(_problem(
                key, value,
                u"%s must be a string or an object" % key,
                u"%s 必须是字符串或对象" % key))
            return False
    return True


def validate(data):
    """校验设置字典，返回问题列表 ``[{key, value, en, zh}]``。

    遍历 SCHEMA；缺失的键按 schema 默认值校验（默认值本身必须合法），
    legacy 键不参与校验。
    """
    out = []
    if not isinstance(data, dict):
        return [_problem(
            "(root)", data,
            u"settings root must be a JSON object",
            u"设置文件根节点必须是 JSON 对象")]

    for key, meta in SCHEMA.items():
        if meta.get("legacy"):
            continue
        value = data.get(key, meta["default"])
        type_ = meta["type"]
        if not _check_type(out, key, value, type_):
            continue
        allowed = meta.get("choices")
        if allowed is not None and value not in allowed:
            out.append(_problem(
                key, value,
                u"%s %r is unknown; use one of %s"
                % (key, value, u", ".join(allowed)),
                u"%s 的值 %r 无法识别，可用：%s"
                % (key, value, u"、".join(allowed))))
            continue
        if type_ in ("int", "number") and \
                ("min" in meta or "max" in meta):
            low = meta.get("min")
            high = meta.get("max")
            if (low is not None and value < low) or \
                    (high is not None and value > high):
                out.append(_problem(
                    key, value,
                    u"%s must be between %s and %s" % (key, low, high),
                    u"%s 必须在 %s~%s 之间" % (key, low, high)))
    return out
