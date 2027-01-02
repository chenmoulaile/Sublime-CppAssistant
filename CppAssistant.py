# -*- coding: utf-8 -*-
"""CppAssistant —— Sublime Text 4 C++ 辅助插件（内嵌真实 clangd 引擎 + 汉化版）

补全引擎（v1.4.0 起移植 LSP-clangd，直接驱动真实 clangd 语言服务器）：
  - 内嵌最小 LSP 客户端（cppassistant_core/ca_clangd.py）：stdio JSON-RPC 与
    clangd 通信，补全结果为编译器级语义准确度（签名、重载、成员、局部变量）
  - 用户代码片段（User 包里的 .sublime-snippet）+ 内置片段排最前面
  - 内置兜底由 FastEngine（cppassistant_core/ca_fast.py，零依赖增量结构引擎）
    提供同文件局部符号，再合并内置 STL 数据库
  - 无 clangd 时自动回退，零配置可用

其他功能（沿用 LSP-clangd 架构设计）：
  - 实时语法检查：即时基础检查（毫秒级）+ 编译器完整检查（PCH + 结果缓存）
  - F12 跳转定义：当前文件 → 已打开文件 → 本地头文件递归搜索
  - jiangly 码风格式化：优先 clang-format，无则内置兜底

保持与旧版 ST4 插件宿主（Python 3.3）兼容的语法；当前 ST4 版本使用
更新的 Python（4215 为 3.14），本插件在两者上都能加载。
"""
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zlib
import hashlib
import json
import xml.etree.ElementTree as ET

import sublime
import sublime_plugin

# 子包导入：Sublime 始终以 "<包名>.模块" 的形式加载根级插件，相对导入
# 一定可用。这里不再修改模块搜索路径 —— 那会影响其它包（Package Control
# 审查意见），也没有必要。
from .cppassistant_core import ca_clangd  # noqa: E402
from .cppassistant_core import ca_config  # noqa: E402
from .cppassistant_core import ca_doctor  # noqa: E402
from .cppassistant_core import ca_engine  # noqa: E402
from .cppassistant_core import ca_filters  # noqa: E402
from .cppassistant_core import ca_fast  # noqa: E402
from .cppassistant_core import ca_fixes  # noqa: E402
from .cppassistant_core import ca_menu_language  # noqa: E402
from .cppassistant_core import ca_semantic  # noqa: E402
from .cppassistant_core import ca_settings_schema  # noqa: E402
from .cppassistant_core import ca_state  # noqa: E402
from .cppassistant_core import ca_template_packs  # noqa: E402
from .cppassistant_core import ca_types  # noqa: E402
from .cppassistant_core import ca_ui  # noqa: E402
from .cppassistant_core import ca_user_snippets  # noqa: E402
from .cppassistant_core.ca_stdlib_data import (  # noqa: E402
    SNIPPETS, en_detail, PBDS_HEADERS)

# 插件版本（单一事实来源）。doctor 用它报告"当前实际加载的代码版本"，
# 与 messages.json 的最高版本键、CHANGELOG 保持一致；发版时同步 bump。
PLUGIN_VERSION = "2.7.0"


def _hidden_window_startupinfo():
    if os.name == "nt":
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            return si
        except Exception as e:
            _log_error('_hidden_window_startupinfo', e)
    return None

_SETTINGS = "CppAssistant.sublime-settings"
_settings_obj = None
# WP5: 所有模块级可变容器收敛到 cppassistant_core.ca_state.STATE，这里保留同名
# 别名指向 STATE 的字段（同一对象），既有引用与测试无需改写。
_compiler_cache = ca_state.STATE.compiler_cache
_semantic_state = ca_state.STATE.semantic_state
_libclang_completion_cache = ca_state.STATE.libclang_completion_cache
_libclang_completion_inflight = set()
_libclang_completion_lock = threading.Lock()

CPP_SCOPE = "source.c++, source.c"

# WP5：插件卸载标志。所有 set_timeout 回调入口先检查它，卸载后不再触碰
# Sublime API（否则会在已卸载模块上抛异常）。plugin_loaded 重新加载时重置。
_unloading = threading.Event()

# clangd 需要完整文档才能保证 LSP 位置正确。超过这个大小就退回内置
# 数据库，避免每次按键把几 MB 文本全量同步给 clangd。
_CLANGD_MAX_CHARS = 1000000

# 视图相关运行时状态（WP5：指向 ca_state.STATE） ---------------------------
_lint_timers = ca_state.STATE.lint_timers
_basic_timers = ca_state.STATE.basic_timers
_clangd_sync_timers = ca_state.STATE.clangd_sync_timers
_phantom_sets = ca_state.STATE.phantom_sets
_diag_store = ca_state.STATE.diag_store
_diag_items = ca_state.STATE.diag_items
_lint_gen = ca_state.STATE.lint_gen
_basic_gen = ca_state.STATE.basic_gen
_lint_procs = ca_state.STATE.lint_procs
_lint_state = ca_state.STATE.lint_state
_LINT_CACHE = ca_state.STATE.LINT_CACHE

# WP4：clangd 诊断推送时间 / 渲染去抖 / region 指纹
# view_id -> time.time()，clangd 最近一次 publishDiagnostics 到达的时刻
_CLANGD_PUSH_AT = ca_state.STATE.CLANGD_PUSH_AT
# uri -> threading.Timer（40ms 合并窗口）
_CLANGD_DIAG_TIMERS = {}
# view_id -> 最近一次成功应用到的 clangd 诊断版本（版本号去重）
_CLANGD_DIAG_SEEN = {}
# view_id -> {region_key: (scope, icon, flags, tuple(regions))}，跳过未变化 add_regions
_RENDER_FP = ca_state.STATE.RENDER_FP
# clangd 推送超过该秒数即视为 stale
_CLANGD_STALE_AFTER = 30.0

# 状态栏：视图 -> 最近一次补全来源（clangd / builtin / libclang），
# 以及调用签名提示的防抖定时器。
_last_completion_source = ca_state.STATE.last_completion_source
_status_timers = ca_state.STATE.status_timers


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

def _settings():
    """设置对象（Sublime 内部缓存同一个对象，可随手读，无需自备监听）。"""
    global _settings_obj
    if _settings_obj is None:
        _settings_obj = sublime.load_settings(_SETTINGS)
    return _settings_obj


def _set_setting(key, value):
    """写一项设置并落盘。

    走 API 只写用户覆盖项；自己 decode/encode 整个 User 文件会把用户
    写在里面的注释和键序一起丢掉。
    """
    settings = _settings()
    if settings.get(key) == value:
        return False
    settings.set(key, value)
    sublime.save_settings(_SETTINGS)
    return True


def _sync_menu_language(lang=None):
    """Write the generated menu overlay for ``zh`` or ``en``.

    Sublime has no menu translation API; the overlay package only carries
    ids and translated captions, which Sublime merges into the real menu.
    """
    if lang is None:
        lang = _s("menu_language", "en")
    lang = "zh" if lang == "zh" else "en"
    try:
        ok, err = ca_menu_language.apply_menu_language(lang)
    except Exception as e:
        ok, err = False, str(e)
    if not ok:
        _log_error("menu language", Exception(err))
    return ok


def _refresh_cpp_views(rerun_lint=False):
    """设置变更后刷新已打开的 C++ 视图（无设置监听，由命令显式触发）。"""
    for w in sublime.windows():
        for v in w.views():
            try:
                if not _is_cpp(v):
                    continue
                if rerun_lint:
                    run_lint(v)
                else:
                    render_diagnostics(v.id())
            except Exception as e:
                _log_error("view refresh", e)


def plugin_unloaded():
    """插件卸载：置标志 → 取消全部 timer → 杀全部进程 → 停 clangd → 清状态。"""
    _unloading.set()
    # 取消全部防抖 / TTL 定时器（含 clangd 诊断去抖与状态栏中间态定时器）
    for timers in (_lint_timers, _basic_timers, _sig_timers, _status_timers,
                   _clangd_sync_timers, _CLANGD_DIAG_TIMERS, _prewarm_timers):
        for t in list(timers.values()):
            try:
                t.cancel()
            except Exception as e:
                _log_error("unload timer cancel", e)
        timers.clear()
    # 杀掉全部运行中的编译器进程
    for _vid, proc in list(_lint_procs.items()):
        try:
            proc.kill()
        except Exception as e:
            _log_error("unload kill proc", e)
    # 关闭 clangd 语言服务器
    _stop_clangd_client()
    # 移除菜单翻译覆盖包，避免禁用插件后菜单仍是中文
    try:
        ca_menu_language.remove_overlay()
    except Exception as e:
        _log_error("menu overlay cleanup", e)
    # 清空 ca_state.STATE 里的全部容器（别名指向同一对象，引用仍有效）
    ca_state.STATE.clear()


def _s(key, default=None):
    """读取设置项。

    未显式传入 ``default`` 时用 ``ca_settings_schema.default(key)``，
    让默认值只有一个事实来源；显式传入的调用行为保持不变。
    """
    if default is None:
        default = ca_settings_schema.default(key)
    return _settings().get(key, default)


# 控制台日志限频：同一位置最多打印 3 次，避免每敲一键刷屏
_log_counts = ca_state.STATE.log_counts


def _log_error(where, exc):
    """把被兜底捕获的异常打到 Sublime 控制台（View → Show Console），
    避免插件出错时完全黑箱。同一位置最多记录 3 次。"""
    n = _log_counts.get(where, 0)
    if n < 3:
        _log_counts[where] = n + 1
        import traceback
        print("[CppAssistant] error in %s%s: %r" % (
            where, (" (further errors from here are suppressed)"
                    if n == 2 else ""), exc))
        traceback.print_exc()


def _is_cpp(view):
    return view.score_selector(0, CPP_SCOPE) > 0


_STATUS_KEY = ca_ui.STATUS_KEY

# 历史状态栏 key（ca_diag / ca_fmt / ca_goto / ca_action / ca_rename /
# ca_refs / ca_calls / ca_types）全部收敛到 ca_ui.STATUS_KEY；旧 key 只作为
# 来源标签保留在调用点，不再参与写入，也不再写任何镜像 key。
_STATUS_TRANSIENT = ca_state.STATE.STATUS_TRANSIENT


def _set_status(view, key, text=None):
    """统一状态栏写入：一律写 ca_ui.STATUS_KEY。

    ``key`` 是历史来源标签（ca_fmt / ca_goto / ...），保留只为让调用点
    可读；真正写入的 key 永远是 ca_ui.STATUS_KEY。
    """
    if text is None:
        text = key
    try:
        view.set_status(ca_ui.STATUS_KEY, text)
    except Exception as e:
        _log_error("status write", e)


def _erase_status(view):
    """统一状态栏擦除。"""
    try:
        view.erase_status(ca_ui.STATUS_KEY)
    except Exception as e:
        _log_error("status erase", e)


def _status_transient(view, text):
    """中间态（formatting... / renaming... 等）：写状态栏并在 TTL 后自动擦除。

    用 per-view 代数防止后到的中间态被先到定时器误擦。
    """
    _set_status(view, text)
    try:
        vid = view.id()
    except Exception:
        return
    gen = _STATUS_TRANSIENT.get(vid, 0) + 1
    _STATUS_TRANSIENT[vid] = gen

    def _expire():
        try:
            if _STATUS_TRANSIENT.get(vid) != gen:
                return
            _STATUS_TRANSIENT.pop(vid, None)
            if view.is_valid():
                _erase_status(view)
        except Exception as e:
            _log_error("status ttl", e)

    try:
        sublime.set_timeout(_expire, ca_ui.STATUS_TTL_MS)
    except Exception as e:
        _log_error("status ttl schedule", e)


def _if_valid(view, fn):
    """统一包装：view 仍有效且插件未卸载时才调用 fn()。

    可读 ``view.is_valid()`` 的假对象（测试）若没有该方法按有效处理。
    """
    if _unloading.is_set():
        return None
    try:
        if view is None or not view.is_valid():
            return None
    except Exception:
        return None
    return fn()


def _post(fn, delay_ms=0):
    """set_timeout 的统一入口：插件卸载后直接丢弃回调。"""
    if _unloading.is_set():
        return None
    def guarded():
        if _unloading.is_set():
            return None
        return fn()
    return sublime.set_timeout(guarded, delay_ms)


def _notify(text):
    """统一 sublime.status_message：固定 [CppAssistant] 前缀。"""
    if text is None:
        text = u""
    if not isinstance(text, type(u"")):
        text = u"%s" % (text,)
    if text.startswith(u"[CppAssistant] "):
        sublime.status_message(text)
        return
    sublime.status_message(u"[CppAssistant] " + text)


def _update_status_hint(view):
    """状态栏提示：补全来源 + 当前调用签名 + 第几个参数。

    Sublime 没有 CodeLens，状态栏是唯一"随时可见又不挡代码"的位置。
    开销控制：只在文件 < 400KB 时分析，且复用 FastEngine 的增量缓存
    （与补全共用同一份 Analysis）。
    """
    try:
        if not view.is_valid():
            return
        if not _s("show_status_hint", True) or not _is_cpp(view):
            _erase_status(view)
            return
        parts = []
        source = _last_completion_source.get(view.buffer_id())
        if source:
            parts.append(u"[%s]" % source)
        info = None
        size = view.size()
        # 只在缓冲区 ≤ 200KB 时分析（与按键补全窗口一致）。call_info 的
        # 签名要靠全文件符号表解析（_lookup），截成"光标前 200 行"会让
        # 窗口外声明的函数拿不到签名，因此这里不做局部窗口截断，只把
        # 全文读取窗口从 400KB 收敛到 200KB，并与补全共用同一份 Analysis。
        if size <= 200000:
            sel = view.sel()
            if sel:
                text = view.substr(sublime.Region(0, size))
                info = ca_fast.call_info(
                    text, sel[0].begin(),
                    cache_key=view.buffer_id(),
                    version=view.change_count())
        if info:
            signature = info.signature or u"%s(...)" % info.name
            if len(signature) > 90:
                signature = signature[:87] + u"..."
            parts.append(signature)
            if info.param:
                parts.append(_msgf(u"arg %d/%d: %s",
                                   u"参数 %d/%d：%s",
                                   info.arg_index + 1, info.arg_count,
                                   info.param))
        dmsg = _caret_line_diag_text(view)
        if dmsg:
            parts.append(dmsg)
        text = u" · ".join([p for p in parts if p])
        if text:
            _set_status(view, _STATUS_KEY, text)
        else:
            _erase_status(view)
    except Exception as e:
        _log_error("status hint", e)


# ---- 后台预热分析（让补全在按键间隙预先把解析做好，弹窗直接命中缓存） ----
_prewarm_timers = {}
_prewarm_lock = threading.Lock()
_prewarm_state = {"busy": False, "pending": None}


def _start_prewarm(text):
    """单飞后台预热：同一时刻最多一个预热任务，避免和打字抢 CPU。"""
    with _prewarm_lock:
        if _prewarm_state["busy"]:
            _prewarm_state["pending"] = text
            return
        _prewarm_state["busy"] = True

    def work():
        try:
            ca_fast.prewarm(text)
        except Exception as e:
            _log_error("prewarm worker", e)
        finally:
            with _prewarm_lock:
                _prewarm_state["busy"] = False
                nxt = _prewarm_state["pending"]
                _prewarm_state["pending"] = None
            if nxt is not None and not _unloading.is_set():
                _start_prewarm(nxt)

    t = threading.Thread(target=work)
    t.daemon = True
    t.start()


def _prewarm_read(view, bid):
    """主线程读文本（view.substr 只在主线程安全），交给后台解析。"""
    try:
        _prewarm_timers.pop(bid, None)
        if not view.is_valid() or _unloading.is_set():
            return
        if not _s("prewarm_analysis", True):
            return
        size = view.size()
        if size > 400000:
            return
        text = view.substr(sublime.Region(0, size))
        if ca_fast.is_warm(text):
            return
        _start_prewarm(text)
    except Exception as e:
        _log_error("prewarm read", e)


def _schedule_prewarm(view):
    """修改/打开/切换后延迟调度一次后台预热（防抖，连续打字时不启动）。"""
    try:
        if not _s("prewarm_analysis", True) or not _s("enable_completions", True):
            return
        if not _is_cpp(view):
            return
        if view.size() > 400000:
            return
        bid = view.buffer_id()
        old = _prewarm_timers.pop(bid, None)
        if old is not None:
            old.cancel()
        t = threading.Timer(0.05,
                            lambda: _post(lambda: _prewarm_read(view, bid)))
        t.daemon = True
        t.start()
        _prewarm_timers[bid] = t
    except Exception as e:
        _log_error("prewarm schedule", e)


def _schedule_status_hint(view):
    """光标移动后 120ms 更新状态栏（防抖，避免连续按键时重复分析）。"""
    try:
        if not _s("show_status_hint", True):
            return
        vid = view.id()
        timer = _status_timers.pop(vid, None)
        if timer is not None:
            timer.cancel()
        timer = threading.Timer(
            0.12, lambda: sublime.set_timeout(
                lambda: _update_status_hint(view), 0))
        timer.daemon = True
        timer.start()
        _status_timers[vid] = timer
    except Exception as e:
        _log_error("status hint schedule", e)


# ---------------------------------------------------------------------------
# 补全
# ---------------------------------------------------------------------------

# 补全压制旗标兼容：INHIBIT_SNIPPET_COMPLETIONS 仅较新 ST4 版本提供，
# ST 4.2 只提供 INHIBIT_WORD_COMPLETIONS；INHIBIT_SNIPPET_COMPLETIONS
# 并不存在（getattr 兜底为 0）。正因如此，插件不再自己提供用户片段，
# 否则必然和 Sublime 原生索引的 .sublime-snippet 重复两份。
_INHIBIT_SNIPPET = getattr(sublime, "INHIBIT_SNIPPET_COMPLETIONS", 0)
_INHIBIT_WORD = getattr(sublime, "INHIBIT_WORD_COMPLETIONS", 0)


def _kind_default():
    return getattr(sublime, "KIND_AMBIGUOUS",
                   (_kind_id("KIND_ID_AMBIGUOUS"), "?", u""))


# 类型标签按 display_language 取用：en 英文 / zh 中文 / both 双语
_KIND_LABEL = {
    "f": (u"function", u"函数"),
    "m": (u"member function", u"成员函数"),
    "v": (u"member variable", u"成员变量"),
    "c": (u"constant", u"常量"),
    "t": (u"type", u"类型"),
    "k": (u"keyword", u"关键字"),
    "u": (u"custom", u"自定义"),
    "s": (u"snippet", u"代码片段"),
    "d": (u"macro", u"宏"),
}


def _kind_label(code):
    """按当前显示语言取 kind 标签（弹窗里每次展开时求值）。"""
    pair = _KIND_LABEL.get(code)
    if pair is None:
        return u""
    lang = _display_language()
    if lang == "zh":
        return pair[1]
    if lang == "both":
        return pair[0] + u" / " + pair[1]
    return pair[0]


def _kind_id(name):
    """安全获取 Sublime 的 kind 常量。

    这些常量随 build 变化，且 ``KIND_ID_CONSTANT`` 从来不在公开 API 里。
    直接引用它会让**每一次**补全都抛 AttributeError：弹窗没了，日志还被
    同一段 traceback 刷屏，看起来就是"补全变慢/用不了"。缺常量时回退到
    AMBIGUOUS，绝不让一个图标毁掉整条补全链路。
    """
    return getattr(sublime, name,
                   getattr(sublime, "KIND_ID_AMBIGUOUS", 0))


_KIND_MAP = {
    "f": lambda: (_kind_id("KIND_ID_FUNCTION"), "f", _kind_label("f")),
    "m": lambda: (_kind_id("KIND_ID_FUNCTION"), "m", _kind_label("m")),
    "v": lambda: (_kind_id("KIND_ID_VARIABLE"), "v", _kind_label("v")),
    # 常量没有独立的 kind id：用变量图标，标签仍是 constant。
    "c": lambda: (_kind_id("KIND_ID_VARIABLE"), "c", _kind_label("c")),
    "t": lambda: (_kind_id("KIND_ID_TYPE"), "T", _kind_label("t")),
    "k": lambda: (_kind_id("KIND_ID_KEYWORD"), "k", _kind_label("k")),
    "u": lambda: (_kind_id("KIND_ID_FUNCTION"), "u", _kind_label("u")),
    "s": lambda: (_kind_id("KIND_ID_SNIPPET"), "S", _kind_label("s")),
    # 宏不是函数：用变量图标 + macro 标签，避免补全列表里宏和函数混淆。
    "d": lambda: (_kind_id("KIND_ID_VARIABLE"), "d", _kind_label("d")),
}


def _annotation(d):
    """补全弹窗右侧短注释：数据同时带中英，语言在渲染时选定。

    没有 annotation_en 的条目（clangd、用户片段）本来就是英文文本，原样用。
    """
    if "annotation_en" not in d:
        return d.get("annotation") or u""
    zh = d.get("annotation") or u""
    en = d.get("annotation_en") or u""
    lang = _display_language()
    if lang == "en":
        return en
    if lang == "both":
        if en and zh and en != zh:
            return u"%s / %s" % (en, zh)
        return en or zh
    return zh


_PLACEHOLDER_RE = re.compile(r"\$\{\d+:([^}]*)\}|\$\{\d+\}|\$\d+")


def _clean_signature(text):
    """把 snippet 文本整理成给人看的签名。

    ``vector<${1:int}>`` → ``vector<int>``，``push_back(${1:x})`` →
    ``push_back(x)``；再去掉弹窗里没有信息量的 ``std::`` 前缀、压掉多余
    空白。详情行因此更短，不会和补全项本身重复。
    """
    s = _PLACEHOLDER_RE.sub(lambda m: m.group(1) or u"", text or u"")
    s = s.replace(u"std::", u"")
    return re.sub(r"\s+", u" ", s).strip()


def _detail(d):
    """补全详情面板文本，按当前显示语言选择。

    内置片段/用户符号同时带中英详情；clangd 和标准库条目本来就是
    英文，没有 detail_en 时清理 insert 作为中性签名返回。
    """
    if "detail_en" not in d:
        return _clean_signature(d.get("detail") or d.get("insert") or u"")
    en = d.get("detail_en") or u""
    zh = d.get("detail") or u""
    lang = _display_language()
    if lang == "en":
        return en or zh
    if lang == "both":
        if en and zh and en != zh:
            return u"%s / %s" % (en, zh)
        return en or zh
    return zh or en


def _make_item(d):
    try:
        kind = _KIND_MAP.get(d.get("kind"), _kind_default)()
    except Exception:
        # 任何 kind 计算失败都不该让整批补全消失。
        kind = (_kind_id("KIND_ID_AMBIGUOUS"), "?", u"")
    insert = d["insert"]
    is_snippet = (bool(d.get("snippet")) or ("\n" in insert)
                  or ("$" in insert))
    fmt = (sublime.COMPLETION_FORMAT_SNIPPET if is_snippet
           else sublime.COMPLETION_FORMAT_TEXT)
    details = _detail(d)
    if details and u"\n" in details:
        # details 只放单行：Sublime 会把这一段交给它的 JSON/HTML 解析器，
        # 多行 snippet 文本会让控制台刷 "Parse Error ... Unexpected
        # character"。取第一行并限长。
        details = details.splitlines()[0][:200]
    ann = _annotation(d)
    return sublime.CompletionItem(
        trigger=d["trigger"],
        annotation=ann,
        completion=insert,
        completion_format=fmt,
        kind=kind,
        details=details,
    )


# ---------------------------------------------------------------------------
# clangd 补全引擎（移植 LSP-clangd：直接驱动真实 clangd 语言服务器）
# ---------------------------------------------------------------------------

# WP5: 指向 ca_state.STATE.clangd_state（唯一字典）。
_clangd_state = ca_state.STATE.clangd_state
_clangd_state_lock = threading.RLock()

# 内置数据库条目按版本分档：C++14 及以下排前面，C++17/20/23 排后面
_LATER_STD_RE = re.compile(r"C\+\+(1[7-9]|2[0-9])")

# 补全引擎三态：
#   builtin 纯 Python（默认）—— 不启动 clangd 进程、不加载 libclang，
#           内存占用与普通 Python 插件相当；补全来自 FastEngine + 内置
#           STL 数据库 + 用户片段。
#   auto    有 clangd 就用，找不到时静默回退 builtin。
#   clangd  强制语义引擎，找不到时状态栏说明原因。
_ENGINE_MODES = ("builtin", "auto", "clangd")


def _completion_engine():
    """当前补全引擎。

    ``completion_engine`` 优先；缺失时兼容 2.3.x 及更早的布尔开关
    ``enable_clangd_engine``，老用户的显式选择不会被静默改掉。
    两者都没有时默认 ``builtin``：纯 Python，不开子进程。
    """
    raw = _s("completion_engine", "")
    if isinstance(raw, str):
        mode = raw.strip().lower()
        if mode in _ENGINE_MODES:
            return mode
    try:
        settings = _settings()
        if settings.has("enable_clangd_engine"):
            return "clangd" if settings.get("enable_clangd_engine") \
                else "builtin"
    except Exception as e:
        _log_error('_completion_engine', e)
    return "builtin"


def _clangd_enabled():
    """auto / clangd 模式下才允许启动 clangd。"""
    return _completion_engine() in ("auto", "clangd")


def _libclang_allowed():
    """是否允许加载 libclang。

    builtin 默认连 libclang 也不碰：只有显式设置 ``builtin_uses_libclang``
    才在纯本地模式下叠加语义补全/诊断，否则"纯本地"就真的是纯 Python。
    """
    if not _s("enable_libclang_engine", True):
        return False
    if not _clangd_enabled() and not _s("builtin_uses_libclang", False):
        return False
    return True


def _clangd_settings_sig(view=None):
    # root 也进入签名：多项目共用单客户端时，不同项目根必须重建，
    # 不能沿用首个视图的 rootUri。
    root = _clangd_root_for(view) if view is not None else None
    return "%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s" % (
        _completion_engine(),
        _s("cxx_standard", "c++14"),
        _s("clangd_binary", "") or "",
        repr(_s("clangd_args", []) or []),
        repr(_s("clangd_extra_fallback_flags", []) or []),
        _s("compiler_path", "") or "",
        repr(_s("compiler_extra_args", []) or []),
        repr(_s("include_paths", []) or []),
        _s("clangd_working_dir", "") or "",
        repr(_diag_filter_flags()),
        root or "")


# clangd 自动重启退避：1s / 2s / 4s / 8s ... 上限 60s。
_CLANGD_RESTART_MIN_DELAY = 1.0
_CLANGD_RESTART_MAX_DELAY = 60.0


def _clangd_restart_delay(attempt):
    """第 attempt 次重启的等待秒数（指数退避，上限 60s）。"""
    try:
        n = max(0, int(attempt))
    except Exception:
        n = 0
    delay = _CLANGD_RESTART_MIN_DELAY * (2 ** min(n, 6))
    return min(delay, _CLANGD_RESTART_MAX_DELAY)


def _clangd_root_for(view):
    wd = _s("clangd_working_dir", "")
    if wd and os.path.isdir(wd):
        return wd
    fname = view.file_name()
    if fname:
        return os.path.dirname(fname)
    try:
        folders = view.window().folders()
    except Exception:
        folders = None
    return folders[0] if folders else None


def _clangd_cdb_dir():
    """compile_commands.json 所在目录（clangd 用 --compile-commands-dir 指向它）。

    优先用 Sublime 的缓存目录；不可用时退回系统临时目录。
    """
    try:
        base = sublime.cache_path()
    except Exception:
        base = None
    if not base:
        base = tempfile.gettempdir()
    d = os.path.join(base, "CppAssistant")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = tempfile.gettempdir()
    return d


_CDB_PATH = None
_CDB_CACHE = ca_state.STATE.CDB_CACHE  # mtime -> 条目字典（避免每键读盘）
_CDB_LOCK = threading.Lock()
_CDB_PRUNE = {"t": 0.0}


def _cdb_update(fname, std, force=False):
    """把单个源文件的编译参数写入 compile_commands.json（clangd 标准姿势）。

    这是让 clangd 按指定 C++ 标准与编译器头文件解析代码的可靠方式
    （比 --query-driver 的 glob 白名单更确定）。文件名 -> 条目字典缓存
    在内存里，只有内容变化才写盘。
    """
    global _CDB_PATH
    if _CDB_PATH is None:
        _CDB_PATH = os.path.join(_clangd_cdb_dir(), "compile_commands.json")
    path = _CDB_PATH
    try:
        mtime = os.path.getmtime(path) if os.path.isfile(path) else None
    except Exception:
        mtime = None
    if _CDB_CACHE["mtime"] != mtime:
        db = {}
        try:
            if mtime is not None:
                with open(path, "r", encoding="utf-8") as f:
                    arr = sublime.decode_value(f.read()) or []
                if isinstance(arr, list):
                    for e in arr:
                        if isinstance(e, dict) and e.get("file"):
                            db[e["file"]] = e
        except Exception:
            db = {}
        _CDB_CACHE["db"] = db
        _CDB_CACHE["mtime"] = mtime
    db = _CDB_CACHE["db"]
    key = fname.replace("\\", "/")
    compiler = _compiler_cache.get("path") or find_compiler() or "clang++"
    args_list = [compiler.replace("\\", "/"), "-std=" + std]
    for a in (_s("compiler_extra_args", []) or []):
        args_list.append(a)
    for inc in (_s("include_paths", []) or []):
        args_list.append("-I" + str(inc))
    entry = {
        "directory": os.path.dirname(key),
        "arguments": args_list + [key],
        # 注意：标准 compile_commands.json 的键是 "file"（不是 "filename"），
        # 键名错误会导致 clangd 拒绝加载整个 CDB（Unknown key），
        # 永远退回 fallback 编译模式
        "file": key,
    }
    with _CDB_LOCK:
        old = db.get(key)
        if old == entry and not force:
            return
        db[key] = entry
        # CDB 长期只增不减会积累成千上万个已删除项目的条目。条目多时
        # 偶尔清理一次不存在的文件（每分钟最多一次，避免频繁 stat）。
        now = time.time()
        if len(db) > 500 and now - _CDB_PRUNE["t"] > 60:
            _CDB_PRUNE["t"] = now
            for k in list(db.keys()):
                try:
                    if not os.path.isfile(k):
                        db.pop(k, None)
                except Exception as e:
                    _log_error('_cdb_update', e)
        try:
            arr = [db[k] for k in sorted(db.keys())]
            payload = sublime.encode_value(arr, False)
            # 原子写（临时文件 + os.replace）：clangd 的 automaticReload 会
            # 监听 CDB 变化，写到一半的文件会被它读走导致解析失败。
            # 多个 Sublime 窗口/实例并发写同理。
            tmp_path = path + ".tmp%d" % os.getpid()
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_path, path)
            _CDB_CACHE["mtime"] = os.path.getmtime(path)
        except Exception as e:
            _log_error("clangd compile_commands write", e)


def _cdb_update_async(fname, std):
    """后台线程里维护 compile_commands.json（读盘 + 全量重写）。

    按键补全路径绝不能同步做磁盘 IO；调用方只负责起线程，失败只记日志。
    """
    try:
        _cdb_update(fname, std)
    except Exception as e:
        _log_error("clangd compile_commands async", e)


def _compiler_include_dirs(cached_only=False):
    """提取编译器的 C++ 头文件搜索路径列表（结果缓存）。

    用途：
      - clangd 的 fallbackFlags 注入 -I，让 fallback 模式也能解析
        libstdc++ 头文件（bits/stdc++.h）；
      - F12 把 std 符号定位到真实系统头文件。

    cached_only=True 时不启动编译器（用于 UI 线程上的 F12）；缓存未
    就绪就返回空列表，由后台预热线程稍后填充。
    """
    compiler = find_compiler()
    key = (compiler,
           repr(_s("compiler_extra_args", []) or []),
           repr(_s("include_paths", []) or []))
    if _include_dirs_cache["done"] and _include_dirs_cache["key"] == key:
        return list(_include_dirs_cache["dirs"])
    if cached_only:
        # 缓存还没预热好（或设置已变）：不要返回旧编译器的路径
        return []
    dirs = []
    if compiler:
        try:
            creationflags = 0x08000000 if os.name == "nt" else 0
            cmd = [compiler, "-E", "-x", "c++", "-v"]
            cmd += [str(a) for a in (_s("compiler_extra_args", []) or [])]
            for inc in (_s("include_paths", []) or []):
                cmd.append("-I" + str(inc))
            cmd.append("-")
            p = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, creationflags=creationflags,
                startupinfo=_hidden_window_startupinfo())
            _, err = p.communicate(timeout=15)
            text = (err or b"").decode("utf-8", "replace")
            in_search = False
            for line in text.splitlines():
                if "#include <...> search starts here" in line:
                    in_search = True
                    continue
                if in_search:
                    if line.startswith("End of search list"):
                        break
                    d = line.strip()
                    # clang 在 macOS 上会给路径加 " (framework directory)"
                    d = re.sub(r"\s+\([^)]*\)\s*$", "", d)
                    if d and os.path.isdir(d) and d not in dirs:
                        dirs.append(d)
        except Exception as e:
            _log_error("compiler include path probe", e)
    _include_dirs_cache.update(key=key, dirs=dirs, done=True)
    return list(dirs)


_include_dirs_cache = ca_state.STATE.include_dirs_cache


def _warm_include_dirs_async():
    th = threading.Thread(target=_compiler_include_dirs)
    th.daemon = True
    th.start()


def _stop_clangd_client(reason="stop"):
    c = _clangd_state["client"]
    _clangd_state["manual_stop"] = True
    if c is not None:
        # stderr 尾部是 clangd 崩溃/退出原因的唯一线索，先记日志再丢客户端。
        try:
            tail = c.stderr_tail(20)
        except Exception:
            tail = None
        if tail:
            print("[CppAssistant] clangd stopped (%s); stderr tail:\n%s" % (
                reason, "\n".join(u"    %s" % line for line in tail)))
        try:
            c.shutdown()
        except Exception as e:
            _log_error('_stop_clangd_client', e)
    _clangd_state["client"] = None
    _clangd_state["sig"] = None
    _clangd_state["root"] = None
    _clangd_state["ready_announced"] = False
    _clangd_state["refreshed"] = None
    _clangd_state["hover_inflight"] = set()
    _clangd_state["sig_inflight"] = set()
    _clangd_state["restart_pending"] = False
    # 缓存的补全/悬停结果属于即将退役的服务端，必须一起丢弃
    with _clangd_state_lock:
        _clangd_state["async_cache"].clear()
        _clangd_state["hover_cache"].clear()


def _on_clangd_exit(client):
    """clangd 读线程在进程退出时调用（可能是崩溃或被杀）。

    1. 记录 stderr 尾部到控制台；
    2. 若是同一活动客户端且不是宿主主动 shutdown，则按指数退避
       在 UI 线程重启并重放 didOpen。
    """
    try:
        tail = client.stderr_tail(20) if client is not None else []
    except Exception:
        tail = []
    if tail:
        print("[CppAssistant] clangd exited; stderr tail:\n%s" %
              "\n".join(u"    %s" % line for line in tail))
    st = _clangd_state
    if client is not None and st.get("client") is not client:
        return
    if st.get("manual_stop") or not _clangd_enabled():
        return
    if st.get("restart_pending"):
        return
    attempt = int(st.get("restart_count") or 0)
    delay = _clangd_restart_delay(attempt)
    st["restart_pending"] = True
    st["restart_count"] = attempt + 1

    def _restart():
        st["restart_pending"] = False
        st["manual_stop"] = False
        if st.get("client") is not None and st["client"].is_alive():
            return
        st["client"] = None
        st["sig"] = None
        view = None
        try:
            view = sublime.active_window().active_view() if \
                sublime.active_window() is not None else None
        except Exception:
            view = None
        if view is None:
            return
        c = _get_clangd_client(view, create=True)
        if c is None:
            return
        st["restart_count"] = 0
        for path, text in list((st.get("open_docs") or {}).items()):
            try:
                c.sync_document(path, text)
            except Exception as e:
                _log_error("clangd replay didOpen", e)

    try:
        sublime.set_timeout(_restart, int(delay * 1000))
    except Exception:
        st["restart_pending"] = False


def _view_for_uri(uri):
    """按 LSP uri 找对应 view（诊断回调用）。"""
    import urllib.parse
    try:
        p = urllib.parse.unquote(uri or "")
    except Exception:
        p = uri or ""
    if p.startswith("file://"):
        p = p[len("file://"):]
    p = p.replace("\\", "/")
    if re.match(r"^/[A-Za-z]:", p):
        p = p[1:]
    if os.name == "nt":
        p = p.lower()
    for w in sublime.windows():
        for v in w.views():
            fname = v.file_name()
            if not fname:
                continue
            f = fname.replace("\\", "/")
            if os.name == "nt":
                f = f.lower()
            if f == p:
                return v
    return None


def _apply_clangd_diagnostics(uri, version=None):
    """把 clangd 诊断交给 UI 线程渲染（lint_engine=clangd 模式）。

    这个函数由 clangd 读线程调用。sublime.windows()/view 不是线程安全
    的，不能在这里查视图；全部工作切回 UI 线程再做。
    WP4：40ms 合并窗口（同一 uri 的连续 publish 只渲染一次）+ 版本号去重。
    """
    try:
        if str(_s("lint_engine", "compiler")) != "clangd":
            return
        if version is not None:
            try:
                if version in _CLANGD_DIAG_SEEN.get(uri, ()):
                    return
            except Exception as e:
                _log_error('_apply_clangd_diagnostics', e)
        key = uri
        timer = _CLANGD_DIAG_TIMERS.pop(key, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception as e:
                _log_error('_apply_clangd_diagnostics', e)

        def _fire(uri=uri, version=version):
            _CLANGD_DIAG_TIMERS.pop(uri, None)
            if version is not None:
                seen = _CLANGD_DIAG_SEEN.setdefault(uri, [])
                if version in seen:
                    return
                seen.append(version)
                if len(seen) > 8:
                    del seen[:-8]
            sublime.set_timeout(
                lambda: _apply_clangd_diagnostics_ui(uri), 0)

        t = threading.Timer(0.04, _fire)
        t.daemon = True
        t.start()
        _CLANGD_DIAG_TIMERS[key] = t
    except Exception as e:
        _log_error("clangd diagnostics schedule", e)


def _apply_clangd_diagnostics_ui(uri):
    """UI 线程：读取 clangd 诊断并渲染。"""
    try:
        if str(_s("lint_engine", "compiler")) != "clangd":
            return
        client = _clangd_state["client"]
        if client is None:
            return
        view = _view_for_uri(uri)
        if view is None or not view.is_valid():
            return
        items = client.diagnostics_for(view.file_name())
        if items is None:
            return
        entries = []
        filters = set(_diag_filter_codes())
        for item in items:
            # Support both old 4-tuple and new 5-tuple (with ctx)
            if len(item) == 5:
                ln, cl, sev, msg, ctx = item
            else:
                ln, cl, sev, msg = item
                ctx = ""
            sev_en = "error" if sev == 1 else "warning"
            # Preserve the warning code before translate_message() strips
            # the [-W...] suffix.
            code_match = re.search(r"\[-W([a-zA-Z0-9-]+)\]", msg)
            code = code_match.group(1) if code_match else ""
            if code and code in filters:
                continue
            # 只存双语原文，语言留给渲染层（translate_message 返回 (en, zh)）
            try:
                en, zh = ca_engine.translate_message(msg)
            except Exception:
                en, zh = msg, msg
            # Translate ctx if present
            ctx_en, ctx_zh = "", ""
            if ctx:
                try:
                    ctx_en, ctx_zh = ca_engine.translate_message(ctx)
                except Exception:
                    ctx_en, ctx_zh = ctx, ctx
            entries.append(ca_types.Diagnostic(
                line=ln + 1, col=cl + 1,
                sev=1 if sev == 1 else 2,
                sev_en=sev_en,
                msg=en, zh=zh,
                ctx=ctx_en, ctx_zh=ctx_zh, tier="compiler",
                code=code))
        st = _lint_state.setdefault(view.id(), {})
        # WP4：clangd 诊断写独立槽，不再覆盖编译器结果（消除互相覆盖闪跳）。
        st["clangd"] = entries
        st["compiler_stale"] = False
        _CLANGD_PUSH_AT[view.id()] = time.time()
        render_diagnostics(view.id())
    except Exception as e:
        _log_error("clangd diagnostics parse", e)


def _on_clangd_notify(method, params):
    """clangd 读线程通知回调（勿做重活）。

    - 首次收到 publishDiagnostics ≈ preamble 构建完成，状态栏提示
      "clangd 引擎已就绪"（此后补全自动升级为 clangd 结果）。
    - lint_engine=clangd 模式下，把诊断交给渲染管线（LSP 式代码审查）。
    """
    if method == "textDocument/publishDiagnostics":
        st = _clangd_state
        if not st.get("ready_announced"):
            st["ready_announced"] = True
            try:
                sublime.set_timeout(
                    lambda: _notify(
                        u"[CppAssistant] clangd engine ready "
                        u"(semantic completion active)"),
                    0)
            except Exception as e:
                _log_error('_on_clangd_notify', e)
        # LSP 规范里 uri 在顶层（PublishDiagnosticsParams）；兼容旧的
        # textDocument.uri 形态，与 parse_publish_diagnostics 的做法一致。
        uri = ((params or {}).get("uri")
               or ((params or {}).get("textDocument") or {}).get("uri")) or ""
        if uri:
            try:
                _apply_clangd_diagnostics(uri, (params or {}).get("version"))
            except Exception as e:
                _log_error("clangd notify callback", e)


def _get_clangd_client(view, create=True):
    """懒启动 clangd（首次打开 C++ 视图后触发）。

    - 相关设置变化时立即重启客户端（之前只更新 sig，旧进程继续跑，
      导致 clangd_binary / cxx_standard / clangd_args 实际不生效）。
    - 没找到 clangd 时每 30 秒重试一次，用户中途安装 clangd 不必重启
      Sublime。
    - 启动失败 5 秒冷却，避免每次补全都重复拉起失败进程。
    - ``create=False``（按键补全路径）：只返回已存活客户端，绝不在 UI
      线程上探测 PATH 或启动进程；客户端由 on_activated_async /
      _warm_clangd_document 的后台线程创建。
    """
    st = _clangd_state
    if not _clangd_enabled():
        return None
    if not create:
        c = st["client"]
        if c is not None and c.is_alive():
            return c
        return None
    root = _clangd_root_for(view)
    sig = _clangd_settings_sig(view)
    if st["sig"] != sig:
        if st["client"] is not None:
            _stop_clangd_client("settings/root changed")
        st["sig"] = sig
        st["no_server"] = False
        st["no_server_since"] = 0.0
        st["last_fail"] = 0.0
    c = st["client"]
    if c is not None and c.is_alive():
        return c
    if c is not None:
        _stop_clangd_client()
    now = time.time()
    if st["no_server"] and now - st["no_server_since"] < 30.0:
        return None
    if now - st["last_fail"] < 5.0:
        return None
    binary = ca_clangd.find_clangd(_s("clangd_binary", "") or None)
    if not binary:
        st["no_server"] = True
        st["no_server_since"] = now
        if _completion_engine() == "clangd":
            _notify(
                u"[CppAssistant] clangd not found (not in PATH), "
                u"completion uses the builtin database. "
                u"Set clangd_binary to point at the executable.")
        else:
            # auto 模式：找不到就安静回退，不必每次弹状态栏
            print("[CppAssistant] clangd not found; completion stays on "
                  "the builtin engine.")
        return None
    std = _s("cxx_standard", "c++14")
    fallback = ["-std=" + std]
    for f in (_s("clangd_extra_fallback_flags", []) or []):
        if f not in fallback:
            fallback.append(f)
    for f in _diag_filter_flags():
        if f not in fallback:
            fallback.append(f)
    # fallback 模式兜底：把编译器的标准库 include 路径喂给 clangd，
    # 否则 CDB 缺条目时 fallback 命令解析不了 bits/stdc++.h。
    # cached_only=True：本函数在补全路径的 UI 线程上跑，绝不能同步
    # 启动 compiler -E（最长 15s）；缓存未热就先不注入 -I，由加载时
    # 的 _warm_include_dirs_async 预热线程补填，下次启动客户端生效。
    for d in _compiler_include_dirs(cached_only=True):
        fallback.append("-I" + d)
    args = ["--background-index=false",
            # 补全风格用 clangd 默认（bundled）：类型/模板只出一条简洁
            # 条目，完整签名显示在右侧详情面板——与 LSP-clangd 的体验
            # 一致。此前传 --completion-style=detailed 会把每个重载展开
            # 成独立长条目（十几个构造函数占满弹窗），既冗长又拖慢渲染
            "-j=2",
            # header-insertion 与 function-arg-placeholders 均用 clangd
            # 默认值（与 LSP-clangd 一致，不显式传 flag）：默认策略 iwyu
            # 会在补全项上附带 #include <X> 的 additionalTextEdits，由
            # 插件应用并做万能头智能判断（已有 bits/stdc++.h 时跳过）。
            # 注意：不同版本 clangd 的取值名不同（旧版 iws / 新版 iwyu），
            # 显式传 flag 反而会令其中一端启动失败，故省略。
            # clangd 读取我们动态维护的 compile_commands.json（标准姿势，
            # 决定 -std 与编译器头文件路径；比 query-driver 白名单可靠）
            "--compile-commands-dir=" + _clangd_cdb_dir().replace("\\", "/")]
    args.extend(_s("clangd_args", []) or [])
    try:
        c = ca_clangd.ClangdClient(binary, args, root,
                                   fallback_flags=fallback,
                                   on_notify=_on_clangd_notify,
                                   on_apply_edit=_on_clangd_apply_edit,
                                   on_exit=_on_clangd_exit)
        c.start()
    except Exception as e:
        st["last_fail"] = now
        _log_error("clangd start", e)
        return None
    st["manual_stop"] = False
    st["client"] = c
    st["root"] = root
    return c


def _warm_clangd_document(view):
    """打开/切换 C++ 文档后把全文推给 clangd 预热（异步，不阻塞）。

    先确保该文件在 compile_commands.json 里（clangd 首次解析文件时
    就按正确参数建立 preamble），再推送全文。
    """
    try:
        if not _clangd_enabled() or not _is_cpp(view):
            return False
        fname = view.file_name()
        if not fname:
            return False
        _cdb_update(fname, _s("cxx_standard", "c++14"))
        client = _get_clangd_client(view)
        if client is None or not client.is_ready():
            return False
        # 不能截断后再发给 clangd：LSP 位置是按全文计算的，截断会让
        # 大文件里的补全/诊断位置整体错位。超大文件直接不启用 clangd。
        size = view.size()
        if size > _CLANGD_MAX_CHARS:
            return False
        text = view.substr(sublime.Region(0, size))
        # 记录最近全文，clangd 重启后用它重放 didOpen（reopen 同一文件）。
        _clangd_state.setdefault("open_docs", {})[fname] = text
        return client.sync_document(fname, text)
    except Exception as e:
        _log_error("clangd document warm-up", e)
        return False


def _snippet_items_for_prefix(prefix):
    """只提供插件内置的关键字片段，用户片段完全交给 Sublime 自己。

    Sublime 会索引所有包（``Packages/User`` 和模板包）里的
    ``.sublime-snippet`` 并在补全时合并进来，而且 ST 4.2 没有
    ``INHIBIT_SNIPPET_COMPLETIONS`` 这个 flag 可以关掉它。我们再塞一份
    就必然出现两条一模一样的 ``ahead``；插入格式也只有 Sublime 自己
    处理才正确（``$1`` / ``${1:x}`` 的位置与缩进）。

    所以：用户片段只读不写、不复制、不在补全里重复提供；模板包里的
    snippet 同样由 Sublime 提供；这里只保留没有对应文件的 Python 内置
    片段（``for`` / ``if`` 之类），它们不会被 Sublime 索引。
    """
    if not prefix:
        return []
    low = prefix.lower()
    out = []
    for trig, body, desc, kd in SNIPPETS:
        if trig.lower().startswith(low):
            en = en_detail(trig) or u""
            out.append({"trigger": trig, "insert": body,
                        "annotation": desc, "annotation_en": en,
                        "kind": kd, "detail": desc,
                        "detail_en": en or desc, "snippet": True})
    return out


def _tier_sort_static(results, prefix):
    """内置数据库兜底：用户片段最前 → C++14 及以下档 → C++17/20/23 档。

    ``analyze()`` 本身也会返回内置片段，这里必须先按 (trigger, insert)
    去重，否则每个内置片段会在弹窗里出现两次。最后再按 trigger 做一次
    跨来源取舍：同一个 ``vector`` 可能同时来自内置类型、用户片段和模板
    包，用户只需要一条。
    """
    out = _snippet_items_for_prefix(prefix)
    seen = set((d.get("trigger"), d.get("insert")) for d in out)
    early = []
    later = []
    for d in results:
        key = (d.get("trigger"), d.get("insert"))
        if key in seen:
            continue
        seen.add(key)
        if _LATER_STD_RE.search(d.get("annotation") or "") or \
                _LATER_STD_RE.search(d.get("annotation_en") or ""):
            later.append(d)
        else:
            early.append(d)
    out.extend(early)
    out.extend(later)
    return _dedupe_by_trigger(out)


def _dedupe_rank(d):
    """同一 trigger 冲突时的优先级（越小越优先）。

    内置类型/函数（带真实签名和模板参数）比同名片段更有用；
    用户片段比模板包片段更贴近个人习惯。
    """
    if not d.get("snippet"):
        return 0
    text = u" ".join((d.get("annotation") or "",
                      d.get("annotation_en") or "",
                      d.get("detail") or ""))
    if u"用户" in text or "user" in text.lower():
        return 1
    return 2


def _dedupe_by_trigger(items):
    """同一 trigger 只保留最高优先级的一条，顺序不变。"""
    out = []
    best = {}
    for d in items:
        trigger = d.get("trigger")
        if not trigger:
            out.append(d)
            continue
        key = trigger.lower()
        if key not in best:
            best[key] = len(out)
            out.append(d)
            continue
        current = out[best[key]]
        if _dedupe_rank(d) < _dedupe_rank(current):
            out[best[key]] = d
    return out


# 补全被接受后的头文件插入（万能头智能判断）--------------------------------

_SNIPPET_FIELD_RE = re.compile(r"\$\{\d+:[^{}]*\}|\$\d+")


def _expand_snippet_text(s):
    """把补全模板里的 snippet 占位符展开成实际插入文本。

    ${1:默认值} -> 默认值；$1/$0 -> 空串。用于把 clangd 的 insert
    （--function-arg-placeholders=true 时形如 push_back(${1:x})）
    与编辑器实际插入的文本做匹配。
    """
    def _sub(m):
        tok = m.group(0)
        if tok.startswith("${"):
            return tok[tok.index(":") + 1:-1]
        return ""
    return _SNIPPET_FIELD_RE.sub(_sub, s or "")


def _strip_duplicate_parens(insert):
    """光标已在一个 '(' 内时，把补全自带的参数括号让给已有括号。

    ``push_back(${1:x})`` -> ``push_back${1:x}``，``push_back()`` ->
    ``push_back``。只处理以 ')' 结尾、且能找到与之配对的 '(' 的插入
    文本；找到的括号体原样保留（占位符仍在，默认值会插进已有括号）。
    返回 None 表示不适用。纯函数，便于单元测试。
    """
    s = insert or ""
    if not s.endswith(")") or "(" not in s:
        return None
    # 从右往左找与末尾 ')' 配对的那个 '('：栈式扫描，字符串/括号都不
    # 转义处理——插入文本是补全模板，不会包含真正的字符串字面量。
    depth = 0
    open_idx = -1
    for i in range(len(s) - 1, -1, -1):
        c = s[i]
        if c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                open_idx = i
                break
    if open_idx <= 0 or depth != 0:
        return None
    body = s[open_idx + 1:-1]
    head = s[:open_idx]
    if not head:
        return None
    # 只动两种形态：带 snippet 占位符且括号体无嵌套括号的参数体，或空
    # 括号。字面参数（如 `f(a, b)` 的文本补全）和嵌套调用体不碰，
    # 避免把 `foo(bar(${1:x}))` 拼成 `foobar(...)` 之类的误伤。
    if "(" in body or ")" in body:
        return None
    if not ("$" in body or body == ""):
        return None
    return head + body


def _stash_paren_fix(view, dicts):
    """记录本次补全候选中以 ')' 结尾的展开文本，供接受后括号修复。

    Sublime 没有 completion-accepted 事件，与 _stash_includes 同一
    套机制：on_text_changed 里比对插入文本，命中后检查其后的缓冲
    文本是否多出 ')' 或 '()'，多则删掉冗余部分。
    """
    try:
        if not _s("fix_duplicate_parens", True):
            return
        items = []
        seen = set()
        for d in dicts:
            expanded = _expand_snippet_text(d.get("insert") or "")
            if not expanded or not expanded.endswith(")"):
                continue
            trig = d.get("trigger") or ""
            if trig in seen:
                continue
            seen.add(trig)
            items.append((trig, expanded))
        bid = view.buffer_id()
        if not items:
            _clangd_state["pending_paren_fix"].pop(bid, None)
            return
        _clangd_state["pending_paren_fix"][bid] = {
            "cc": view.change_count(),
            "items": items,
        }
    except Exception as e:
        _log_error("paren fix staging", e)


def _apply_paren_context(view, text, off, prefix, dicts):
    """按光标上下文处理候选括号：在已有 '(' 内则剥掉候选自带括号，

    同时为所有以 ')' 结尾的候选暂存接受后修复信息。clangd 缓存命中
    与内置引擎两条路径都要走这里，否则同一候选两条路径行为不一致。
    """
    try:
        if not _s("fix_duplicate_parens", True):
            return dicts
        ws = off - len(prefix or "")
        strip_parens = False
        if ws >= 0 and text[ws:off] == (prefix or ""):
            i = ws - 1
            while i >= 0 and text[i] in " \t":
                i -= 1
            after = text[off:off + 2].lstrip()
            strip_parens = (i >= 0 and text[i] == "("
                            and after.startswith(")"))
        if strip_parens:
            for d in dicts:
                ins = d.get("insert")
                if not ins:
                    continue
                stripped = _strip_duplicate_parens(ins)
                if stripped is not None:
                    d["insert"] = stripped
        _stash_paren_fix(view, dicts)
    except Exception as e:
        _log_error("paren context", e)
    return dicts


def _stash_includes(view, dicts):
    """记录本次补全候选附带的 #include 插入指令（clangd header-insertion）。

    Sublime 没有"补全被接受"事件，这里把 (trigger, 展开后插入文本) ->
    头文件列表 暂存起来，on_text_changed 里检测到匹配的插入文本后应用。
    """
    try:
        if not _s("auto_insert_includes", True):
            return
        pbds_ok = bool(_s("cpp_auto_insert_pbds_includes", True))
        items = []
        for d in dicts:
            incs = d.get("includes")
            if not incs:
                continue
            if not pbds_ok:
                incs = [h for h in incs if h not in PBDS_HEADERS]
            if not incs:
                continue
            items.append((d.get("trigger") or "",
                          _expand_snippet_text(d.get("insert") or ""),
                          list(incs)))
        bid = view.buffer_id()
        if not items:
            _clangd_state["pending_includes"].pop(bid, None)
            return
        _clangd_state["pending_includes"][bid] = {
            "cc": view.change_count(),
            "items": items,
        }
    except Exception as e:
        _log_error("include insertion staging", e)


# PBDS 符号：bits/stdc++.h 不包含 ext/pb_ds，必须单独插入头文件。
_PBDS_COMPLETION_RE = re.compile(
    r"(?:__gnu_pbds|pb_ds|gp_hash_table|cc_hash_table|"
    r"tree_order_statistics_node_update|rb_tree_tag|splay_tree_tag|"
    r"ov_tree_tag|hash_standard_resize_policy|"
    r"hash_exponential_size_policy|order_of_key|find_by_order)")


def _attach_pbds_includes(dicts):
    """给 PBDS 相关补全项挂上 ext/pb_ds 头文件。"""
    if not _s("cpp_auto_insert_pbds_includes", True):
        return dicts
    try:
        for d in dicts:
            if d.get("includes"):
                continue
            blob = u"%s %s" % (d.get("trigger") or "", d.get("insert") or "")
            if _PBDS_COMPLETION_RE.search(blob):
                d["includes"] = list(PBDS_HEADERS)
    except Exception as e:
        _log_error("pbds include attach", e)
    return dicts


def _apply_pending_includes(view, hdrs):
    """补全被接受后的实际应用入口（on_text_changed 回调后调）。

    规则（对齐用户需求）：
      - 缓冲里已有 #include <bits/stdc++.h>（万能头）-> 什么都不插；
      - 否则把补全项携带的头文件插入到最后一个 #include 行之后；
      - 目标头文件已经在文件里 -> 跳过该条。
    实际编辑交给 TextCommand（UI 线程执行），这里只做线程切换。
    """
    try:
        if not hdrs:
            return
        # 本函数由 on_text_changed_async 调用，运行在 Sublime 的 worker
        # 线程；view.run_command 必须在 UI 线程执行。本插件其它从后台
        # 线程发起 run_command 的位置都用 set_timeout 切回，这里此前
        # 遗漏，导致异常被吞、补全后 #include 静默插不上。XC-new-1
        includes = [str(h) for h in hdrs]
        sublime.set_timeout(
            lambda: view.run_command("ca_insert_pending_includes",
                                     {"includes": includes})
            if view.is_valid() else None, 0)
    except Exception as e:
        _log_error("include insertion apply", e)


class CaInsertPendingIncludesCommand(sublime_plugin.TextCommand):
    """把缺失的 #include <X> 插到最后一个 #include 行之后（无则插文件开头）。

    万能头 ``bits/stdc++.h`` 会压掉普通头文件的插入，但它**不包含**
    PBDS（``ext/pb_ds/*``），所以 PBDS 头文件不受万能头影响。
    """

    def run(self, edit, includes=None):
        view = self.view
        if not includes:
            return
        if not view.is_valid():
            return
        text = view.substr(sublime.Region(0, view.size()))
        has_bits = "bits/stdc++.h" in text
        pbds_ok = bool(_s("cpp_auto_insert_pbds_includes", True))
        missing = []
        seen = set()
        for h in includes:
            h = str(h).strip()
            if not h or h in seen:
                continue
            seen.add(h)
            if h in PBDS_HEADERS:
                if not pbds_ok:
                    continue
            elif has_bits:
                continue
            if ('#include <%s>' % h) in text or ('#include "%s"' % h) in text:
                continue
            missing.append(h)
        if not missing:
            return
        lines = text.split("\n")
        last_inc = -1
        for i, ln in enumerate(lines):
            if ln.strip().startswith("#include"):
                last_inc = i
        if last_inc >= 0:
            pt = view.text_point(last_inc, len(lines[last_inc]))
            block = "\n" + "\n".join("#include <%s>" % h for h in missing)
        else:
            pt = 0
            block = "\n".join("#include <%s>" % h for h in missing) + "\n"
        view.insert(edit, pt, block)
        _notify("[CppAssistant] added %s"
                               % ", ".join("#include <%s>" % h
                                           for h in missing))
        # 头文件变了：让 clangd 立刻重新同步文档，随后的补全不用重新输入
        # 就能拿到新的符号表（也顺手丢掉 include 缓存）。
        if _is_cpp(view):
            sublime.set_timeout(lambda: _warm_clangd_document(view), 0)


class CaFixTrailingParensCommand(sublime_plugin.TextCommand):
    """删掉接受补全后紧跟插入文本的多余括号。

    ``_maybe_fix_trailing_parens`` 算出最终缓冲坐标后调用本命令（Sublime
    不允许在 on_text_changed 里直接改缓冲）。``length`` 只会是 1（一个
    多余的 ``)``）或 2（一对多余的 ``()``）；坐标越界时什么都不做。
    """

    def run(self, edit, pt=None, length=None):
        if pt is None or not length:
            return
        view = self.view
        try:
            pt = int(pt)
            length = int(length)
        except (TypeError, ValueError):
            return
        if length <= 0:
            return
        size = view.size()
        if pt < 0 or pt >= size:
            return
        end = min(pt + length, size)
        if end <= pt:
            return
        # 只删括号字符，避免把调用方算错坐标时的普通代码吃掉。
        doomed = view.substr(sublime.Region(pt, end))
        if doomed.strip("()"):
            return
        view.erase(edit, sublime.Region(pt, end))


def _maybe_refresh_popup(view, key):
    """clangd 异步结果到达后，若弹窗仍开着且文本未变，重开弹窗换上新结果。

    与 LSP 插件行为一致；refreshed 键防止刷新循环。
    """
    st = _clangd_state
    if st["refreshed"] == key:
        return
    try:
        if view.change_count() != key[1]:
            return
        if hasattr(view, "is_auto_complete_visible") and \
                not view.is_auto_complete_visible():
            return
        st["refreshed"] = key
        view.run_command("hide_auto_complete")
        _post(lambda: _if_valid(view,
                                lambda: view.run_command("auto_complete")))
    except Exception as e:
        _log_error('_maybe_refresh_popup', e)


class CaEventListener(sublime_plugin.EventListener):
    # ---- 补全 ----
    def on_query_completions(self, view, prefix, locations):
        if not _s("enable_completions", True):
            return None
        if not _is_cpp(view):
            return None
        # 性能：按键路径只读一次全文，且窗口降到 200KB（WP3 门槛：全文
        # 读取 ≤ 1 次且 ≤ 200KB）。clangd 分支复用这份文本，不再二次
        # substr；缓冲区超过窗口时本回合放弃 clangd（其 LSP 位置按全文
        # 计算，截断会让结果整体错位），由内置引擎在窗口内分析。
        off = locations[0]
        cap = 200000
        size = view.size()
        if size <= cap:
            text = view.substr(sublime.Region(0, size))
        else:
            # 大文件：取光标附近窗口（向后留 8KB 让 call_info / 括号配对能
            # 看到光标后的内容），并把 off 换成窗口内偏移。绝不在光标
            # 落于窗口之外时直接返回 None——那会让大文件后半段完全没有
            # 补全（WP3 曾引入该退化）。
            lead = 8000
            start = off - (cap - lead)
            if start < 0:
                start = 0
            end = start + cap
            if end > size:
                end = size
                start = max(0, end - cap)
            text = view.substr(sublime.Region(start, end))
            off = off - start
            if off < 0 or off > len(text):
                return None
        # 补全匹配风格：true=LSP-clangd 风格（默认）；false=严格前缀基础模式
        clangd_style = bool(_s("enable_clangd_style_completion", True))
        # 用户片段/模板片段自 v2.3.4 起交给 Sublime 原生索引提供（见
        # _snippet_items_for_prefix）。若在此设置 INHIBIT_SNIPPET_COMPLETIONS，
        # 在定义了该 flag 的较新 ST 版本上会把原生片段一并压制，用户片段
        # 反而消失。这里只保留可选的单词补全压制（下方 clangd_style 分支）。
        flags = 0
        dicts = None
        if _clangd_enabled():
            dicts = self._clangd_items(view, text, off, prefix)
        if dicts is None:
            # 内置兜底（clangd 未启用/未找到/本次超时）：
            # FastEngine 先给出同文件局部符号，再合并 STL/片段数据库。
            try:
                if _s("enable_fast_engine", True):
                    results = ca_fast.complete(
                        text, off, prefix=prefix,
                        cache_key=view.buffer_id(),
                        version=view.change_count(),
                        clangd_style=clangd_style)
                else:
                    results = ca_engine.analyze(
                        text, off,
                        cache_key=view.buffer_id(),
                        cache_version=view.change_count(),
                        clangd_style=clangd_style)
            except Exception as e:
                _log_error("fast completion engine", e)
                try:
                    results = ca_engine.analyze(
                        text, off,
                        cache_key=view.buffer_id(),
                        cache_version=view.change_count(),
                        clangd_style=clangd_style)
                except Exception as e2:
                    _log_error("completion engine", e2)
                    return None
            # libclang 语义补全：只在后台已加载引擎且 TU 已缓存时使用，
            # 绝不在 UI 线程冷启动/冷解析（PCH 预热后通常 <20ms）。
            # 注意上限是 cap 而不是 400000：text 已在上面被截到 cap，
            # 若文本被截断而 off 是全文偏移，传给 libclang 的 (text, off)
            # 会错位，产生错误位置的结果。超过窗口的文件直接跳过语义补全。
            if (size <= cap and _libclang_allowed()
                    and _s("libclang_completion", True)):
                lib_items = _libclang_completions(view, text, off)
                if lib_items:
                    seen_lc = set(d.get("trigger") for d in lib_items)
                    results = lib_items + [
                        d for d in results
                        if d.get("trigger") not in seen_lc]
                    _clangd_state["stats"]["libclang"] += 1
            dicts = _tier_sort_static(results, prefix)
            _attach_pbds_includes(dicts)
            _stash_includes(view, dicts)
            _clangd_state["stats"]["builtin"] += 1
            _last_completion_source[view.buffer_id()] = u"builtin"
        else:
            _clangd_state["stats"]["clangd"] += 1
            _last_completion_source[view.buffer_id()] = u"clangd"
        if not dicts:
            return None
        if clangd_style:
            # LSP-clangd 风格下压制 Sublime 内置单词补全（两种引擎都压：
            # 否则用户代码里的标识符如 revertDSU 会混进语义补全列表）
            flags |= _INHIBIT_WORD
        # 跨来源再收一次：clangd 结果也会带上用户片段/模板包，同一
        # trigger 只留一条（内置类型优先，其次用户片段）。
        dicts = _dedupe_by_trigger(dicts)
        dicts = _apply_paren_context(view, text, off, prefix, dicts)
        items = [_make_item(d) for d in dicts]
        return sublime.CompletionList(items, flags)

    def _clangd_items(self, view, text, off, prefix):
        """真实 clangd 补全；返回 dict 列表或 None（走兜底）。

        命中顺序：用户/内置片段（最前）→ clangd 结果（保持服务端
        相关性排序，全部符合当前 C++ 标准）。
        空结果视为"preamble 未就绪"，返回 None 走内置数据库兜底，
        且不缓存、不触发弹窗刷新（避免刷新成空弹窗）。
        """
        st = _clangd_state
        # 按键路径：只读已就绪客户端，绝不探测 PATH / 启动进程。
        client = _get_clangd_client(view, create=False)
        if client is None:
            return None
        fname = view.file_name()
        if not fname:
            return None
        # 按键路径只读一次全文（on_query_completions 的 200KB 窗口）。
        # LSP 位置按全文计算，截断文本会让结果整体错位，所以缓冲区超出
        # 窗口时本回合直接放弃 clangd（不再二次 substr），由内置引擎
        # 在已读窗口内兜底。
        size = view.size()
        if size > _CLANGD_MAX_CHARS:
            return None
        if size != len(text):
            return None
        if off > len(text):
            return None
        std = _s("cxx_standard", "c++14")
        clangd_style = bool(_s("enable_clangd_style_completion", True))
        # 键含 C++ 标准 + 补全模式：改标准/模式后 clangd 的答案集会变，不能让旧键命中。
        key = (view.buffer_id(), view.change_count(), off, std, clangd_style)
        with _clangd_state_lock:
            cache = st["async_cache"]
            if key in cache:
                items = cache.get(key)
                if items:
                    dicts = _snippet_items_for_prefix(prefix) + items
                    _attach_pbds_includes(dicts)
                    _stash_includes(view, dicts)
                    dicts = _apply_paren_context(view, text, off, prefix,
                                                 dicts)
                    return dicts
                return None
        # 语义优先 + 稳定弹窗：preamble 已热时先做一次极短同步等待
        # （clangd_completion_wait_ms，默认 40ms，低于弹窗感知阈值），
        # 命中就直接返回语义结果——首弹窗即准确，不再"先内置再跳变成
        # clangd"。只有超时/冷启动才退回"内置兜底 + 异步刷新"。
        wait_ms = int(_s("clangd_completion_wait_ms", 40) or 0)

        def on_arrival(parsed):
            if not parsed:
                return  # 未就绪/真无结果：不缓存不刷新
            with _clangd_state_lock:
                cache[key] = parsed
                if len(cache) > 32:
                    for k in list(cache.keys())[:-32]:
                        cache.pop(k, None)
            sublime.set_timeout(
                lambda: _maybe_refresh_popup(view, key), 0)

        # compile_commands.json 的维护（读盘 + 全量 JSON 重写）不能在
        # 按键路径上同步做：改为后台线程里补写，补全路径只读已就绪状态。
        # clangd 首次解析文件时若 CDB 缺条目会退回 fallback 编译模式，
        # on_activated_async / _warm_clangd_document 早已在后台补齐。
        threading.Thread(target=_cdb_update_async,
                         args=(fname, std)).start()
        if not client.is_preamble_ready(fname):
            # preamble 还在构建（c++23 等高档标准 + bits/stdc++.h
            # 冷启动实测可达 10s+）：本回合直接用内置数据库兜底，
            # 只发起纯异步请求触发文档同步，结果到达后自动刷新弹窗。
            # （就绪前 clangd 的补全请求一律返回空，同步等待纯属白等）
            client.completion(fname, text, off, timeout=0,
                              on_arrival=on_arrival)
            return None
        # preamble 已热：同步优先（不带 on_arrival，命中即同步返回，
        # 首弹窗就是语义结果，不会二次跳变）。
        parsed = client.completion(fname, text, off,
                                   timeout=wait_ms / 1000.0)
        if parsed:
            with _clangd_state_lock:
                cache[key] = parsed
                if len(cache) > 32:
                    for k in list(cache.keys())[:-32]:
                        cache.pop(k, None)
            dicts = _snippet_items_for_prefix(prefix) + parsed
            _attach_pbds_includes(dicts)
            _stash_includes(view, dicts)
            return dicts
        # 同步等待超时（或用户显式设 clangd_completion_wait_ms=0 不阻塞）：
        # 本次先弹内置兜底，再发纯异步请求，clangd 结果到达后刷新弹窗。
        client.completion(fname, text, off, timeout=0,
                          on_arrival=on_arrival)
        return None

    # ---- 语法检查触发 ----
    def on_load_async(self, view):
        self._maybe_lint(view)
        _schedule_prewarm(view)
        # clangd 预热：延迟 300ms，等编辑器把文件展示稳定后推送全文
        _post(lambda: _if_valid(view, lambda: _warm_clangd_document(view)),
              300)

    def on_activated_async(self, view):
        # 切换标签页时补一次文档同步：clangd 需要当前文本才能给
        # 准确的补全/诊断，尤其是文件在外部被修改后。
        if _is_cpp(view) and _clangd_enabled():
            _post(lambda: _if_valid(view,
                                    lambda: _warm_clangd_document(view)),
                  50)
        _schedule_status_hint(view)
        _schedule_prewarm(view)

    # ---- 状态栏：调用签名 / 补全来源 ----
    def on_selection_modified_async(self, view):
        if _is_cpp(view):
            _schedule_status_hint(view)

    # ---- 补全被接受后的头文件插入 ----
    def on_text_changed_async(self, view, changes):
        self._maybe_fix_trailing_parens(view, changes)
        self._maybe_apply_pending_includes(view, changes)

    def _maybe_fix_trailing_parens(self, view, changes):
        """检测"补全带出了多余括号"并删掉冗余的一个 ')' 或一对 '()'。

        在已有 ``()`` 前接受 ``push_back(${1:x})`` 这类补全时会留下
        ``push_back(x)()``；在没有补全括号保护的场景（设置关闭、剥括
        号不适用）也会留下 ``push_back(x))``。这里比对本次插入文本与
        暂存候选，命中且其后紧跟冗余括号时交给 TextCommand 删除。
        误报后果只是删掉一个紧跟的空括号对，风险可接受。
        """
        try:
            if not _is_cpp(view):
                return
            if not _s("fix_duplicate_parens", True):
                return
            pend = _clangd_state["pending_paren_fix"].get(view.buffer_id())
            if not pend:
                return
            cc = view.change_count()
            if cc <= pend["cc"] or cc > pend["cc"] + 8:
                # 太旧或与快照脱节：直接丢弃（下次补全会重新暂存）
                _clangd_state["pending_paren_fix"].pop(view.buffer_id(), None)
                return
            items = pend["items"]
            fix = None  # (erase_start, erase_len)，最终缓冲坐标
            delta = 0
            for ch in changes:
                try:
                    a_pt, b_pt, txt = ch[0], ch[1], ch[2]
                except Exception:
                    continue
                start = a_pt + delta
                delta += len(txt) - (b_pt - a_pt) \
                    if isinstance(txt, str) else 0
                if not isinstance(txt, str) or len(txt) < 2 \
                        or not txt.endswith(")"):
                    continue
                hit = False
                for _trig, expanded in items:
                    if expanded and expanded in txt:
                        hit = True
                        break
                if not hit:
                    continue
                after_pt = start + len(txt)
                size = view.size()
                if after_pt >= size:
                    continue
                after = view.substr(
                    sublime.Region(after_pt, min(after_pt + 2, size)))
                if after.startswith("()"):
                    fix = (after_pt, 2)
                elif after.startswith(")"):
                    fix = (after_pt, 1)
                break
            _clangd_state["pending_paren_fix"].pop(view.buffer_id(), None)
            if not fix:
                return
            erase_pt, erase_len = fix
            sublime.set_timeout(
                lambda: view.run_command("ca_fix_trailing_parens",
                                         {"pt": erase_pt,
                                          "length": erase_len})
                if view.is_valid() else None, 0)
        except Exception as e:
            _log_error("paren fix detect", e)

    def _maybe_apply_pending_includes(self, view, changes):
        """检测"补全被接受"并触发智能头文件插入。

        Sublime 没有 completion-accepted 事件，这里比对本次编辑插入的
        文本与暂存的补全候选：匹配到即视为补全被接受，取出该候选携带
        的头文件列表交给 TextCommand 应用（万能头判断在 TextCommand 里）。
        误报场景（手打/粘贴出与候选完全一致的文本）后果只是补一条正确的
        #include，可接受。
        """
        try:
            if not _is_cpp(view):
                return
            if not _s("auto_insert_includes", True):
                return
            pend = _clangd_state["pending_includes"].get(view.buffer_id())
            if not pend:
                return
            cc = view.change_count()
            if cc <= pend["cc"] or cc > pend["cc"] + 8:
                # 太旧或与快照脱节：直接丢弃（下次补全会重新暂存）
                _clangd_state["pending_includes"].pop(view.buffer_id(), None)
                return
            inserted = []
            for ch in changes:
                try:
                    txt = ch[2]
                except Exception:
                    txt = None
                if isinstance(txt, str) and txt:
                    inserted.append(txt)
            if not inserted:
                return
            joined = "\n".join(inserted)
            hit = None
            for trig, expanded, incs in pend["items"]:
                if expanded and expanded in joined:
                    hit = incs
                    break
                if trig and trig in joined:
                    hit = incs
                    break
            _clangd_state["pending_includes"].pop(view.buffer_id(), None)
            if not hit:
                return
            _apply_pending_includes(view, hit)
        except Exception as e:
            _log_error("include insertion detect", e)

    def on_pre_save(self, view):
        if _s("format_on_save", False) and _is_cpp(view):
            view.run_command("ca_format_document", {"sync": True})

    def on_post_save_async(self, view):
        self._maybe_lint(view)
        # A saved header may have changed what other open translation units
        # include: the semantic cache is keyed by the main buffer text, so
        # stale TUs would otherwise survive indefinitely.
        eng = _semantic_state.get("engine")
        if eng is not None:
            try:
                eng.clear()
            except Exception as e:
                _log_error("libclang cache clear on save", e)
        if _is_cpp(view) and _clangd_enabled():
            sublime.set_timeout(
                lambda: _warm_clangd_document(view), 0)

    def on_modified_async(self, view):
        self._maybe_lint(view, debounce=True)
        self._maybe_signature_help(view)
        _schedule_prewarm(view)

    # ---- hover 悬停（诊断消息 + clangd 文档）----
    def on_hover(self, view, point, hover_zone):
        # 参考 LSP-clangd（documents.py:on_hover）：用同步 on_hover（UI 线程）。
        # 诊断弹窗是本地即时操作、无需 IO；clangd 文档悬停走 run_hover，其内部
        # 会读词后跳到 worker 线程做 IO，不阻塞 UI。
        # （早期用 on_hover_async + set_timeout，悬停事件高频触发时弹窗不稳定。）
        try:
            if hover_zone != 1:  # 仅正文区（sublime.HOVER_TEXT）
                return
            if not _is_cpp(view):
                return
            # 悬停到诊断上：先弹诊断消息（本地、即时），不走 clangd 往返。
            if _diag_at_point(view, point):
                _show_diag_popup(view, point)
                return
            # 否则走 clangd 文档悬停。
            run_hover(view, point)
        except Exception as e:
            _log_error("hover trigger", e)

    # ---- signature help 触发（80ms 防抖）----
    def _maybe_signature_help(self, view):
        try:
            if not _is_cpp(view):
                return
            if not _clangd_enabled() or \
                    not _s("enable_signature_help", True):
                return
            vid = view.id()
            t = _sig_timers.pop(vid, None)
            if t is not None:
                t.cancel()
            tmr = threading.Timer(
                0.08, lambda: sublime.set_timeout(
                    lambda: run_signature_help(view), 0))
            tmr.daemon = True
            tmr.start()
            _sig_timers[vid] = tmr
        except Exception as e:
            _log_error("signature help trigger", e)

    def _maybe_lint(self, view, debounce=False):
        if not _is_cpp(view):
            return
        if not _s("enable_linting", True):
            return
        vid = view.id()
        # 第一级：即时基础检查（毫秒级，不等编译器）
        if _s("instant_basic_check", True):
            bt = _basic_timers.pop(vid, None)
            if bt is not None:
                bt.cancel()
            btmr = None

            def fire_basic():
                if _basic_timers.get(vid) is btmr:
                    _basic_timers.pop(vid, None)
                sublime.set_timeout(lambda: run_basic_check(view), 0)

            btmr = threading.Timer(0.06, fire_basic)
            btmr.daemon = True
            btmr.start()
            _basic_timers[vid] = btmr
        # 第二级：完整检查。
        # lint_engine=clangd 时诊断由 publishDiagnostics 推送（LSP 式），
        # 不启动编译器进程；compiler 模式走编译器检查（防抖）。
        # 客户端 ready 只代表进程可用，不代表当前视图能同步；未保存文件、
        # 超大文件或 didChange 失败都必须回退编译器，不能静默零诊断。
        if str(_s("lint_engine", "compiler")) == "clangd":
            client = _clangd_state.get("client")
            if _clangd_enabled() and client is not None and client.is_ready():
                sync = None

                def sync_clangd():
                    if _clangd_sync_timers.get(vid) is sync:
                        _clangd_sync_timers.pop(vid, None)
                    if not view.is_valid():
                        return
                    # 只有真的发了 didChange（文本相对上次同步有变化）才清
                    # 旧诊断：净零编辑时 change_document 不发 didChange。
                    fname = view.file_name()
                    unsupported = not fname or view.size() > _CLANGD_MAX_CHARS
                    sent = _warm_clangd_document(view)
                    st = _lint_state.setdefault(vid, {})
                    if sent:
                        if st.get("compiler"):
                            st["compiler"] = []
                            render_diagnostics(vid)
                    elif unsupported or not client.has_document(fname):
                        # ready 不等于可同步。保留旧标记并明确回退，避免
                        # 未保存/超大视图表现为 clean。False 且文档已存在
                        # 表示净零编辑，应保留 clangd 的现有诊断。
                        st["compiler_stale"] = True
                        st["compiler_status"] = "fallback"
                        sublime.set_timeout(lambda: run_lint(view), 0)

                old_sync = _clangd_sync_timers.pop(vid, None)
                if old_sync is not None:
                    old_sync.cancel()
                sync = threading.Timer(
                    0.18, lambda: sublime.set_timeout(sync_clangd, 0))
                sync.daemon = True
                sync.start()
                _clangd_sync_timers[vid] = sync
                return
        # 半成品成员表达式不再取消完整检查：编译器结果到达后，渲染层只
        # 抑制光标仍停留处的 transient member 错误，其它诊断照常显示。
        # 这样用户停在 `a.pu` 也不会永久失去 trailing 完整检查。
        t = _lint_timers.pop(vid, None)
        if t is not None:
            t.cancel()
        delay = float(_s("lint_debounce", 0.5)) if debounce else 0.0
        if delay <= 0:
            sublime.set_timeout(lambda: run_lint(view), 50)
        else:
            tmr = None

            def fire_lint():
                if _lint_timers.get(vid) is tmr:
                    _lint_timers.pop(vid, None)
                sublime.set_timeout(lambda: run_lint(view), 0)

            tmr = threading.Timer(delay, fire_lint)
            tmr.daemon = True
            tmr.start()
            _lint_timers[vid] = tmr

    def on_close(self, view):
        vid = view.id()
        for timers in (_lint_timers, _basic_timers, _sig_timers,
                       _status_timers, _clangd_sync_timers):
            t = timers.pop(vid, None)
            if t is not None:
                t.cancel()
        bid = view.buffer_id()
        _pt = _prewarm_timers.pop(bid, None)
        if _pt is not None:
            _pt.cancel()
        _last_completion_source.pop(vid, None)
        _last_completion_source.pop(bid, None)
        proc = _lint_procs.pop(vid, None)
        if proc is not None:
            try:
                proc.kill()
            except Exception as e:
                _log_error('on_close', e)
        _phantom_sets.pop(vid, None)
        _diag_store.pop(vid, None)
        _diag_items.pop(vid, None)
        _lint_gen.pop(vid, None)
        _basic_gen.pop(vid, None)
        _lint_state.pop(vid, None)
        _LINT_CACHE.pop(vid, None)
        _RENDER_FP.pop(vid, None)
        _CLANGD_PUSH_AT.pop(vid, None)
        # clangd：关闭文档并清理该缓冲的异步补全缓存
        fname = view.file_name()
        client = _clangd_state["client"]
        if fname:
            _clangd_state.setdefault("open_docs", {}).pop(fname, None)
        if fname and client is not None:
            try:
                client.close_document(fname)
            except Exception as e:
                _log_error('on_close', e)
        with _clangd_state_lock:
            for k in [k for k in _clangd_state["async_cache"]
                      if k[0] == bid]:
                _clangd_state["async_cache"].pop(k, None)
            _clangd_state["pending_includes"].pop(bid, None)
            _clangd_state["pending_paren_fix"].pop(bid, None)
        with _libclang_completion_lock:
            for k in [k for k in _libclang_completion_cache if k[0] == bid]:
                _libclang_completion_cache.pop(k, None)


# ---------------------------------------------------------------------------
# 预编译头（PCH）加速：通过 -include 直接挂载，不创建任何 .cpp 临时文件
# ---------------------------------------------------------------------------

_PCH_ROOT = os.path.join(tempfile.gettempdir(), "CppAssistantPCH")
_PCH_READY = ca_state.STATE.PCH_READY      # 已就绪的 pch 签名
_PCH_BUILDING = ca_state.STATE.PCH_BUILDING  # 正在构建中的签名
_PCH_LOCK = threading.Lock()

# PCH 内容：仅用于生成 .gch；后续通过 -include 命令行挂载
PCH_HEADER_TEXT = (
    "// CppAssistant precompiled header (jiangly style)\n"
    "#ifndef CA_ASSISTANT_PCH_H\n"
    "#define CA_ASSISTANT_PCH_H\n"
    "#include <bits/stdc++.h>\n"
    "#endif\n"
)


_compiler_version_cache = ca_state.STATE.compiler_version_cache


def _compiler_version(compiler):
    """编译器版本号（如 '15.2.0'），用于 PCH 签名。

    .gch 与编译器构建版本严格绑定：MSYS2/Homebrew 滚动升级 g++ 后，
    旧 .gch 会报 "not compatible with this GCC"，若签名不含版本号，
    插件会继续挂载坏 PCH 导致语法检查静默失效。缓存一次，几乎零开销。
    """
    v = _compiler_version_cache.get(compiler)
    if v is not None:
        return v
    ver = "unknown"
    try:
        # 旧版 ST4（Python 3.3）没有 subprocess.CREATE_NO_WINDOW 命名常量
        creationflags = 0x08000000 if os.name == "nt" else 0
        startupinfo = _hidden_window_startupinfo()
        proc = subprocess.Popen(
            [compiler, "-dumpfullversion"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=creationflags,
            startupinfo=startupinfo)
        out, _ = proc.communicate(timeout=10)
        if proc.returncode == 0 and out:
            ver = out.decode("utf-8", "replace").strip() or "unknown"
    except Exception as e:
        _log_error("compiler version query", e)
    _compiler_version_cache[compiler] = ver
    return ver


def _pch_paths(compiler, std):
    # PCH 必须与真正的编译参数匹配：-D / -I / 额外 -std 变化后旧 .gch
    # 可能不兼容或内容不一致，签名里带上这些设置。
    flags = repr((_s("compiler_extra_args", []) or [],
                  _s("include_paths", []) or []))
    flags_sig = "%08x" % (zlib.crc32(flags.encode("utf-8")) & 0xffffffff)
    sig = (re.sub(r"[^\w]", "_", os.path.normcase(compiler))
           + "_" + re.sub(r"[^\w]", "_", _compiler_version(compiler))
           + "_" + std + "_" + flags_sig)
    d = os.path.join(_PCH_ROOT, sig)
    hdr = os.path.join(d, "ca_pch.h")
    return sig, hdr, hdr + ".gch"


def _sweep_old_pch(keep_sig):
    """删除 _PCH_ROOT 下除 keep_sig 外的旧缓存目录（编译器升级后
    旧 .gch 单个可达 150MB，必须清理）。"""
    try:
        for name in os.listdir(_PCH_ROOT):
            if name == keep_sig:
                continue
            p = os.path.join(_PCH_ROOT, name)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
            except OSError as e:
                _log_error("pch sweep remove", e)
    except OSError as e:
        _log_error("pch sweep list", e)


def _build_pch(compiler, std):
    """后台线程构建 PCH；完成后加入 _PCH_READY。"""
    sig, hdr, gch = _pch_paths(compiler, std)
    with _PCH_LOCK:
        if sig in _PCH_BUILDING:
            return
        _PCH_BUILDING.add(sig)
    try:
        if not os.path.isdir(os.path.dirname(hdr)):
            os.makedirs(os.path.dirname(hdr))
        with open(hdr, "w", encoding="utf-8") as f:
            f.write(PCH_HEADER_TEXT)
        # 旧版 ST4（Python 3.3）没有 subprocess.CREATE_NO_WINDOW 命名常量
        creationflags = 0x08000000 if os.name == "nt" else 0
        startupinfo = _hidden_window_startupinfo()
        cmd = [compiler, "-std=" + str(std), "-x", "c++-header"]
        cmd += [str(a) for a in (_s("compiler_extra_args", []) or [])]
        for inc in (_s("include_paths", []) or []):
            cmd.append("-I" + str(inc))
        cmd += [hdr, "-o", gch]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=creationflags,
            startupinfo=startupinfo)
        proc.wait(timeout=180)
        if proc.returncode == 0 and os.path.isfile(gch):
            _PCH_READY.add(sig)
            _sweep_old_pch(sig)
    except Exception as e:
        _log_error("PCH build", e)
    finally:
        with _PCH_LOCK:
            _PCH_BUILDING.discard(sig)


def _warm_pch_async():
    def worker():
        compiler = find_compiler()
        if compiler is None:
            return
        std = str(_s("cxx_standard", "c++14"))
        _, _, gch = _pch_paths(compiler, std)
        if not os.path.isfile(gch):
            _build_pch(compiler, std)

    th = threading.Thread(target=worker)
    th.daemon = True
    th.start()


def _announce_engine_mode():
    """一次性说明当前补全引擎，避免"为什么没有语义补全"的困惑。"""
    try:
        mode = _completion_engine()
        if mode == "builtin":
            print("[CppAssistant] completion engine: builtin (pure Python, "
                  "no clangd process). Switch in Preferences > Package "
                  "Settings > CppAssistant > Completion engine.")
        elif mode == "auto":
            print("[CppAssistant] completion engine: auto "
                  "(clangd when available)")
        else:
            print("[CppAssistant] completion engine: clangd")
    except Exception as e:
        _log_error("announce engine mode", e)


def _lint_open_views():
    """启动时为已打开（会话恢复）的 C++ 视图做一次初始分析。

    Sublime 在插件加载前就已恢复会话里的文件，这些视图不会触发
    on_load_async；on_activated_async 也只预热 clangd/状态栏、不做诊断。
    不主动遍历的话，用户不编辑就永远看不到诊断。
    """
    try:
        for window in (sublime.windows() or []):
            for view in (window.views() or []):
                try:
                    if not _is_cpp(view):
                        continue
                    if not _s("enable_linting", True):
                        continue
                    # 即时基础层（纯 Python，毫秒级）
                    if _s("instant_basic_check", True):
                        run_basic_check(view)
                    # 完整层：clangd 模式预热文档触发 publishDiagnostics，
                    # compiler 模式直接跑编译器检查。
                    if str(_s("lint_engine", "compiler")) == "clangd":
                        _warm_clangd_document(view)
                    else:
                        run_lint(view)
                except Exception:
                    continue
    except Exception as e:
        _log_error("initial lint open views", e)


def plugin_loaded():
    _unloading.clear()
    # 后台预热 PCH 和编译器 include 路径。设置全部按需从 API 读取，
    # 缓存按设置签名自愈，因此不需要 add_on_change 监听。
    if _s("enable_linting", True) and _s("enable_pch", True):
        # 尽早后台预热 PCH，让首次编译器检查就享受加速
        sublime.set_timeout(_warm_pch_async, 1200)
    # F12 的 std fallback 需要编译器 include 路径。先异步探一次，
    # 避免第一次按 F12 时在 UI 线程启动编译器。
    sublime.set_timeout(_warm_include_dirs_async, 800)
    # 应用 menu_language（默认 en 也会写一个空覆盖文件，清掉旧版本可能
    # 留下的无效菜单）。延迟一点，等 Sublime 完成资源扫描。
    sublime.set_timeout(_sync_menu_language, 300)
    # 非法设置值会被 Sublime 静默忽略，加载后立刻提示一次。
    sublime.set_timeout(_report_settings_problems, 900)
    # 当前补全引擎写一行到 console：纯本地模式下列表里看不到 clangd，
    # 需要让用户知道怎么切回去。
    sublime.set_timeout(_announce_engine_mode, 1000)
    # 会话恢复的文件在插件加载前就已打开，不会触发 on_load_async；
    # 主动为已打开的 C++ 视图做一次初始分析（否则用户不编辑就无诊断）。
    sublime.set_timeout(_lint_open_views, 600)


# ---------------------------------------------------------------------------
# 语法检查
# ---------------------------------------------------------------------------

def find_compiler():
    configured = _s("compiler_path", "") or ""
    now = time.time()
    if _compiler_cache["done"] and _compiler_cache["configured"] == configured:
        # 找到编译器后缓存整个会话；没找到时每 30 秒重探一次，
        # 用户中途把 g++ 加进 PATH 不必重启 Sublime。
        if _compiler_cache["path"] is not None or \
                now - _compiler_cache["checked"] < 30.0:
            return _compiler_cache["path"]
    if configured and os.path.isfile(configured):
        _compiler_cache.update(configured=configured, path=configured,
                               done=True, checked=now)
        return configured
    for cand in ("g++", "clang++"):
        w = shutil.which(cand)
        if w:
            _compiler_cache.update(configured=configured, path=w, done=True,
                                   checked=now)
            return w
    _compiler_cache.update(configured=configured, path=None, done=True,
                           checked=now)
    return None


def _normalize_diag_filter(value):
    """Normalize ``-Wunused-variable`` / ``Wunused-variable`` / code forms."""
    return ca_filters.normalize_diagnostic_filter(value)


def _diag_filter_codes():
    return ca_filters.diagnostic_filter_codes(
        _s("diagnostic_filters", []) or [])


def _diag_filter_flags():
    """Compiler flags that suppress the configured diagnostics."""
    return ca_filters.diagnostic_filter_flags(
        _s("diagnostic_filters", []) or [],
        bool(_s("suppress_unused_warnings", True)))


def _settings_sig(compiler):
    """影响诊断"内容"的设置签名，用于结果缓存失效判断。

    显示语言与幽灵提示条不在其中：它们只影响渲染，不影响 clangd/编译器
    的产出，因此切换语言不会作废缓存（渲染时按当前语言取用）。
    """
    return (str(_s("cxx_standard", "c++14")),
            repr(_s("compiler_extra_args", [])),
            repr(_s("include_paths", [])),
            bool(_s("enable_pch", True)),
            compiler or "",
            str(_s("lint_engine", "compiler")),
            str(_s("libclang_path", "") or ""),
            repr(_s("libclang_args", []) or []),
            bool(_s("libclang_pch", True)),
            repr(_diag_filter_flags()))


def _semantic_args():
    """Compiler-like arguments shared by libclang lint/completion/F12."""
    args = ["-std=" + str(_s("cxx_standard", "c++14"))]
    args += [str(a) for a in (_s("compiler_extra_args", []) or [])]
    for inc in (_s("include_paths", []) or []):
        args.append("-I" + str(inc))
    args += _diag_filter_flags()
    return args


def _semantic_engine():
    """Load/reuse the libclang engine (background threads only).

    A failed discovery is retried at most every 30 seconds so completion and
    F12 do not repeatedly pay for filesystem probing.
    """
    if not _libclang_allowed():
        _semantic_state.update(ready=False, engine=None)
        return None
    path = str(_s("libclang_path", "") or "")
    args = [str(a) for a in (_s("libclang_args", []) or [])]
    pch = bool(_s("libclang_pch", True))
    sig = (path, pch, tuple(args))
    now = time.time()
    st = _semantic_state
    if st["sig"] == sig and st["error"] and now - st["checked"] < 30.0:
        return None
    try:
        eng = ca_semantic.engine(path or None, enable_pch=pch, args=args)
        st.update(ready=True, sig=sig, error="", checked=now, engine=eng)
        return eng
    except Exception as e:
        st.update(ready=False, sig=sig, error=str(e), checked=now,
                  engine=None)
        _log_error("libclang engine", e)
        return None


def _semantic_engine_if_ready():
    """UI-thread-safe accessor: never loads libclang itself."""
    if not _libclang_allowed():
        return None
    st = _semantic_state
    if not st["ready"] or st["engine"] is None:
        return None
    path = str(_s("libclang_path", "") or "")
    args = [str(a) for a in (_s("libclang_args", []) or [])]
    pch = bool(_s("libclang_pch", True))
    if st["sig"] != (path, pch, tuple(args)):
        return None
    return st["engine"]


def _libclang_completions(view, text, off):
    """Cached libclang completion items for this exact buffer revision.

    ``clang_codeCompleteAt`` can take hundreds of milliseconds, so it runs
    on a worker thread: the first popup shows the builtin results and is
    refreshed when the semantic items arrive (same pattern as clangd's
    ``on_arrival``).  Returns only already-computed items.
    """
    key = (view.buffer_id(), view.change_count(), off)
    with _libclang_completion_lock:
        cached = _libclang_completion_cache.get(key)
    if cached is not None:
        return cached
    eng = _semantic_engine_if_ready()
    if eng is None or eng.is_busy():
        return []
    with _libclang_completion_lock:
        if key in _libclang_completion_inflight:
            return []
        _libclang_completion_inflight.add(key)
    fname = view.file_name()
    args = _semantic_args()
    vid = view.id()

    def worker():
        items = []
        try:
            items = eng.complete(text, off, fname, args,
                                 cache_key=("lint", vid),
                                 allow_parse=False)
        except Exception as e:
            _log_error("libclang completion", e)

        def deliver():
            with _libclang_completion_lock:
                _libclang_completion_inflight.discard(key)
                _libclang_completion_cache[key] = items
                while len(_libclang_completion_cache) > 16:
                    _libclang_completion_cache.pop(
                        next(iter(_libclang_completion_cache)))
            if items and view.is_valid():
                _maybe_refresh_popup(view, key)

        sublime.set_timeout(deliver, 0)

    th = threading.Thread(target=worker)
    th.daemon = True
    th.start()
    return []


def _release_libclang():
    """Unload libclang so the pure-local mode frees its memory.

    Switching to ``builtin`` should actually shrink the process, not just
    stop using an already-loaded native library.  The actual close can
    block behind an in-flight libclang parse, so it runs on a worker
    thread: the UI thread must never wait for the engine lock.
    """
    st = _semantic_state
    st.update(ready=False, engine=None, sig=None, checked=0.0)
    with _libclang_completion_lock:
        _libclang_completion_cache.clear()
        _libclang_completion_inflight.clear()

    def _close():
        try:
            ca_semantic.release()
        except Exception as e:
            _log_error("libclang close", e)

    th = threading.Thread(target=_close)
    th.daemon = True
    th.start()


def _display_language():
    """读取用户设置的诊断显示语言。

    合法值: 'en' (英文, 默认), 'zh' (中文), 'both' (双语)
    """
    v = str(_s("display_language", "en")).lower().strip()
    if v in ("zh", "en", "both"):
        return v
    return "en"


def _msg(en, zh):
    """按 display_language 选择一条用户可见文案。

    用于此前大量硬编码英文的状态栏 / 提示消息，让它们也跟随语言设置。
    """
    lang = _display_language()
    if lang == "en":
        return en
    if lang == "both":
        if en and zh and en != zh:
            return u"%s / %s" % (en, zh)
        return en or zh
    return zh or en


def _msgf(en_tpl, zh_tpl, *args):
    """带 % 格式化的 _msg：两边各写模板，共享同一组参数。"""
    return _msg(en_tpl % args, zh_tpl % args)


def _compile_with_cmd(cmd, src, workdir, view_id):
    """执行一次编译器调用，返回合并的 stdout/stderr 字节串或 None（超时/被取代）。"""
    # Windows: CREATE_NO_WINDOW (0x08000000) hides console window
    # 旧版 ST4（Python 3.3）的 subprocess 没有 CREATE_NO_WINDOW 命名常量，
    # 必须直接写 0x08000000，审查器要求的是显式隐藏而非命名常量
    creationflags = 0x08000000 if os.name == "nt" else 0
    startupinfo = _hidden_window_startupinfo()
    # 强制 C locale：诊断词汇（error:/warning:）必须保持英文形态才能被
    # _DIAG_RE 匹配，本地化输出（错误:/警告:）会让诊断整体消失（XS6）。
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    proc = None
    out = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            cwd=workdir, creationflags=creationflags,
            startupinfo=startupinfo, env=env)
        _lint_procs[view_id] = proc
        try:
            out, _ = proc.communicate(
                input=src.encode("utf-8"),
                timeout=float(_s("lint_timeout", 12)))
        except Exception:
            # 超时或进程被新检查取代：终止本次进程
            out = None
            if proc is not None:
                try:
                    proc.kill()
                except Exception as e:
                    _log_error('_compile_with_cmd', e)
    except Exception as e:
        _log_error("compiler launch", e)
        out = None
        if proc is not None:
            try:
                proc.kill()
            except Exception as e:
                _log_error('_compile_with_cmd', e)
    finally:
        if _lint_procs.get(view_id) is proc:
            _lint_procs.pop(view_id, None)
    return out


def _commit_compiler_diags(view_id, gen, src, diags, status, ckey):
    """抽出的 lint 落地：代次校验 + 写状态 + 缓存 + 触发渲染（set_timeout）。

    worker 线程调用；落地在 UI 线程执行。过期代次直接丢弃。返回 None。
    """
    src_hash = _source_hash(src)

    def commit():
        if gen != _lint_gen.get(view_id):
            return
        st = _lint_state.setdefault(view_id, {})
        st["compiler"] = diags
        st["compiler_src_hash"] = src_hash
        st["compiler_stale"] = False
        st["compiler_status"] = status
        _LINT_CACHE[view_id] = (ckey, diags, status)
        render_diagnostics(view_id)

    sublime.set_timeout(commit, 0)


def _commit_compiler_incomplete(view_id, gen):
    """超时/失败/被杀：只标 stale + timeout，不伪装 clean。worker 线程调用。"""
    def commit():
        if gen != _lint_gen.get(view_id):
            return
        st = _lint_state.setdefault(view_id, {})
        st["compiler_stale"] = True
        st["compiler_status"] = "timeout"
        render_diagnostics(view_id)

    sublime.set_timeout(commit, 0)


def _lint_work(view_id, src, workdir, fname, gen, ckey):
    """工作线程：通过 stdin 传递源码调用编译器（被新请求取代时会被立刻终止）。

    性能优化：
      1. 源码通过 stdin 传递，**不创建任何临时 .cpp 文件**
      2. 使用 -include PCH 加速
      3. 过期进程立即终止
    """
    compiler = find_compiler()
    if compiler is None:
        # 无编译器：退化为纯 Python 检查。tier 保留 basic，渲染层的
        # [instant] 标签因此如实；状态标 basic_only，绝不伪装成编译器
        # ok。FastEngine 的结构诊断（数组越界等）也一并保留。
        if _s("enable_fast_engine", True):
            try:
                problems = ca_fast.basic_checks(
                    src, cache_key=("basic", view_id),
                    version=_source_hash(src))
                diags = _basic_diags(problems)
            except Exception as e:
                _log_error("no-compiler basic check", e)
                diags = _basic_diags(ca_engine.basic_checks(src))
            try:
                diags = _merge_fast_diags(
                    diags,
                    ca_fast.diagnostics(
                        src, cache_key=("fastdiag", view_id),
                        version=_source_hash(src)))
            except Exception as e:
                _log_error("no-compiler structural check", e)
        else:
            diags = _basic_diags(ca_engine.basic_checks(src))

        _commit_compiler_diags(view_id, gen, src, diags, "basic_only", ckey)
        return

    cmd = [compiler, "-fsyntax-only",
           "-std=" + str(_s("cxx_standard", "c++14")),
           "-Wall", "-fno-diagnostics-show-caret", "-x", "c++"]
    # Suppress unused variable warnings by default (CSP-S/NOIP style)
    cmd += _diag_filter_flags()
    cmd += [str(a) for a in _s("compiler_extra_args", [])]
    for inc in _s("include_paths", []):
        cmd.append("-I" + str(inc))
    # PCH 加速：使用 -include 直接挂载
    pch_hdr = pch_gch = None
    if _s("enable_pch", True) and "bits/stdc++.h" in src:
        std = str(_s("cxx_standard", "c++14"))
        sig, hdr, gch = _pch_paths(compiler, std)
        if os.path.isfile(gch):
            cmd += ["-include", hdr]
            pch_hdr, pch_gch = hdr, gch
        elif sig not in _PCH_BUILDING:
            threading.Thread(
                target=_build_pch, args=(compiler, std), daemon=True).start()
    # 关键：通过 - 指定从 stdin 读取源码（不创建任何 .cpp 临时文件）
    cmd.append("-")

    out = _compile_with_cmd(cmd, src, workdir, view_id)

    # 陈旧 PCH 自愈：编译器升级（MSYS2 pacman -Syu 等）后旧 .gch 不再
    # 兼容，g++ 会输出 "not compatible with this GCC" 之类的 cc1plus
    # 错误且不带 file:line，诊断解析器接不住 → 语法检查静默失效。
    # 检测到即删除坏缓存、后台重建，并立即用无 PCH 命令重试本次检查。
    if out is not None and pch_gch is not None:
        text = _decode(out)
        if ("ca_pch.h" in text and "error" in text) or \
                "not compatible" in text or \
                "one or both PCHs" in text:
            try:
                os.remove(pch_gch)
                if pch_hdr and os.path.isfile(pch_hdr):
                    os.remove(pch_hdr)
            except OSError as e:
                _log_error("pch remove stale", e)
            _PCH_READY.discard(
                _pch_paths(compiler, str(_s("cxx_standard", "c++14")))[0])
            std = str(_s("cxx_standard", "c++14"))
            threading.Thread(
                target=_build_pch, args=(compiler, std), daemon=True).start()
            cmd_nopch = [c for c in cmd]
            if "-include" in cmd_nopch:
                i = cmd_nopch.index("-include")
                del cmd_nopch[i:i + 2]
            out = _compile_with_cmd(cmd_nopch, src, workdir, view_id)

    if out is None:
        # 超时、启动失败或被新检查取代都不能表现为 clean。仅当前代次
        # 负责更新状态；被取代的旧代次直接丢弃。
        _commit_compiler_incomplete(view_id, gen)
        return
    text = _decode(out)
    entries = ca_engine.parse_compiler_output(text)
    diags = []
    for entry in entries:
        diags.append(ca_types.Diagnostic(
            file=entry.get("file") or "",
            line=entry.get("line"), col=entry.get("col"),
            sev=entry.get("sev") or 0,
            sev_en=entry.get("sev_en") or "error",
            code=entry.get("code") or "",
            msg=entry.get("msg") or "", zh=entry.get("zh") or "",
            ctx=entry.get("ctx") or "", ctx_zh=entry.get("ctx_zh") or "",
            notes=entry.get("notes"), tier="compiler"))
    _commit_compiler_diags(view_id, gen, src, diags, "ok", ckey)


def _lint_work_libclang(view_id, src, workdir, fname, gen, ckey):
    """Background libclang diagnostics with compiler fallback."""
    eng = _semantic_engine()
    if eng is None:
        _lint_work(view_id, src, workdir, fname, gen, ckey)
        return
    try:
        diags = eng.compiler_diagnostics(
            src, fname, _semantic_args(), cache_key=("lint", view_id))
    except Exception as e:
        _log_error("libclang lint", e)
        _lint_work(view_id, src, workdir, fname, gen, ckey)
        return

    _commit_compiler_diags(view_id, gen, src, diags, "ok", ckey)


def _source_hash(src):
    """Strong content identity used to distinguish stale compiler results."""
    return hashlib.sha256(src.encode("utf-8")).hexdigest()


def _decode(b):
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def _basic_diags(problems):
    """把 basic_checks 的输出包装为统一诊断结构（tier=basic）。

    basic_checks 每条给出 (行, 列, 级别, 英文, 中文)，语言仍由渲染层选定。
    basic_checks 的列是 0 基（ca_engine 与 ca_fast 一致），而渲染层按编译器
    诊断的 1 基列处理，所以这里统一 +1。
    """
    out = []
    for (ln, cl, sv, en, zh) in problems:
        sev_num = 1 if sv == "error" else 2
        out.append(ca_types.Diagnostic(
            line=ln, col=int(cl) + 1,
            sev=sev_num,
            sev_en="error" if sv == "error" else "warning",
            msg=en, zh=zh,
            tier="basic"))
    return out


def _merge_fast_diags(basic, fast):
    """把 ca_fast.diagnostics() 的结构诊断并入即时 tier（tier=basic）。

    basic_checks 只跑词法（括号/字面量/全角/#if），数组越界等需要
    parser 的诊断由完整分析产出。两条路径的词法诊断文案一致，按
    (行, 0基列, 英文) 去重后只补充结构条目。fast 的列是 0 基，
    与 _basic_diags 一样在入口统一 +1。
    """
    if not fast:
        return basic
    seen = set((d["line"], d["col"] - 1, d["msg"]) for d in basic)
    out = list(basic)
    for d in fast:
        key = (d.get("line"), d.get("col"), d.get("en") or "")
        if key in seen:
            continue
        seen.add(key)
        is_err = d.get("severity") == "error"
        out.append(ca_types.Diagnostic(
            line=d.get("line"), col=int(d.get("col") or 0) + 1,
            sev=1 if is_err else 2,
            sev_en="error" if is_err else "warning",
            msg=d.get("en"), zh=d.get("zh"),
            tier="basic", code=d.get("code") or ""))
    return out


def run_basic_check(view):
    """第一级即时检查：纯 Python 词法扫描，毫秒级反馈结构性问题。"""
    if not view.is_valid() or not _is_cpp(view):
        return
    if not _s("enable_linting", True) or not _s("instant_basic_check", True):
        return
    vid = view.id()
    gen = _basic_gen.get(vid, 0) + 1
    _basic_gen[vid] = gen
    size = view.size()
    # 即时检查也必须覆盖全文；静默截断会让尾部错误表现为 clean。
    src = view.substr(sublime.Region(0, size))
    src_hash = _source_hash(src)

    def worker():
        try:
            if _s("enable_fast_engine", True):
                # 一次分析产出两路诊断。原先 basic_checks 与 diagnostics
                # 各用一个 cache_key，等于对同一份文本做两次全量扫描
                # （实测 31KB 文件：词法 37ms + 完整分析 40ms）。改为先
                # 取完整分析，再从它的 token 流导出词法 tier，两者共用
                # 同一次 lex/parse。
                a = ca_fast.analyze(src, cache_key=("fastdiag", vid),
                                    version=src_hash)
                problems = ca_fast.basic_checks_from_analysis(a)
                diags = _basic_diags(problems)
                # 词法 tier 没有数组越界等 parser 级诊断（README 承诺
                # `int a[10]; a[10] = 1` 立刻标红），这里并入结构诊断。
                try:
                    diags = _merge_fast_diags(
                        diags, ca_fast.diagnostics_from_analysis(a))
                except Exception as e:
                    _log_error("fast structural check", e)
            else:
                problems = ca_engine.basic_checks(src)
                diags = _basic_diags(problems)
        except Exception as e:
            _log_error("basic check", e)
            try:
                problems = ca_engine.basic_checks(src)
                diags = _basic_diags(problems)
            except Exception as e2:
                _log_error("basic check fallback", e2)
                return

        def done():
            if not view.is_valid() or _basic_gen.get(vid) != gen:
                return
            st = _lint_state.setdefault(vid, {})
            # 源码变化后旧 compiler 标记只能标 stale，不能清空：完整检查
            # 超时或失败时仍需保留最后已知诊断，并明确显示结果不完整。
            # clangd 的诊断没有 src hash，由其发布版本单独维护。
            if str(_s("lint_engine", "compiler")) != "clangd":
                last_hash = st.get("compiler_src_hash")
                if last_hash != src_hash and \
                        (st.get("compiler") or st.get("compiler_status") == "ok"):
                    st["compiler_stale"] = True
                    st["compiler_status"] = "pending"
            st["basic"] = diags
            st["basic_src_hash"] = src_hash
            render_diagnostics(vid)

        sublime.set_timeout(done, 0)

    th = threading.Thread(target=worker)
    th.daemon = True
    th.start()


def _incomplete_member_line(view):
    """返回光标仍在输入的成员表达式行；没有则返回 0。"""
    try:
        pt = view.sel()[0].begin()
        line_region = view.line(pt)
        before = view.substr(sublime.Region(line_region.begin(), pt))
        after = view.substr(sublime.Region(pt, line_region.end()))
        # 光标停在分号/括号等后续语法前时，左侧片段不是正在输入的尾串。
        if after.strip():
            return 0
        if re.search(r"(?:\.|->)\s*[A-Za-z_]\w*$", before) or \
                re.search(r"(?:\.|->)\s*$", before):
            return view.rowcol(pt)[0] + 1
    except Exception as e:
        _log_error('_incomplete_member_line', e)
    return 0


def _is_incomplete_member(view):
    """光标所在行是否正卡在未完成的成员访问上（``a.pu`` / ``p->``）。"""
    return _incomplete_member_line(view) != 0


def run_lint(view):
    """第二级编译器完整检查：带结果缓存与过期进程终止。

    性能优化：
      - 文本与设置未变 → 零延迟复用上次诊断
      - 进程被新检查取代 → 立即终止，绝不排队
      - 源码通过 stdin 传递，零临时文件
    """
    if not view.is_valid() or not _is_cpp(view):
        return
    if not _s("enable_linting", True):
        return
    vid = view.id()
    # 完整检查不能静默截断；编译器必须看到与编辑器一致的全文。
    src = view.substr(sublime.Region(0, view.size()))
    fname = view.file_name()
    if fname and os.path.isdir(os.path.dirname(fname)):
        workdir = os.path.dirname(fname)
    else:
        workdir = tempfile.gettempdir()
    compiler = find_compiler()
    ckey = (_source_hash(src), len(src), _settings_sig(compiler))
    st = _lint_state.setdefault(vid, {})
    cached = _LINT_CACHE.get(vid)
    # 无论是否命中缓存，都要先作废在途编译：否则"输入错误→删掉错误"回到
    # 旧文本命中缓存后，之前那次针对错误文本的编译晚到，会因 gen 未变而
    # 把陈旧错误重新写回（删掉的错误又冒出来的根因，XC-new-11）。
    gen = _lint_gen.get(vid, 0) + 1
    _lint_gen[vid] = gen
    old = _lint_procs.pop(vid, None)
    if old is not None:
        try:
            old.kill()
        except Exception as e:
            _log_error('run_lint', e)
    if cached and cached[0] == ckey:
        # 文本与设置都没变：直接复用上次结果，零延迟。状态随缓存条目
        # 保留（无编译器时是 basic_only，不能伪装成编译器 ok）。
        st["compiler"] = cached[1]
        st["compiler_src_hash"] = ckey[0]
        st["compiler_stale"] = False
        st["compiler_status"] = cached[2] if len(cached) > 2 else "ok"
        render_diagnostics(vid)
        return
    st["compiler_stale"] = True
    st["compiler_status"] = "pending"
    # 状态栏只由 render_diagnostics 写（诊断计数的唯一写入者）：linting
    # 作为渲染输入（compiler_status == "pending"），不再在这里直写。
    render_diagnostics(vid)
    if str(_s("lint_engine", "compiler")) == "libclang" and \
            _libclang_allowed():
        th = threading.Thread(target=_lint_work_libclang,
                              args=(vid, src, workdir, fname, gen, ckey))
    else:
        th = threading.Thread(target=_lint_work,
                              args=(vid, src, workdir, fname, gen, ckey))
    th.daemon = True
    th.start()



# 诊断文本里按语言取用的固定片段（诊断内容本身由 ca_engine 提供双语）
_BASIC_TAG = {"en": u"[instant]", "zh": u"[即时检查]",
              "both": u"[instant / 即时检查]"}
_STATUS_CLEAN = {"en": u"\u2714 no syntax errors",
                 "zh": u"\u2714 无语法错误",
                 "both": u"\u2714 无语法错误(no errors)"}
_STATUS_LINTING = {"en": u"linting...",
                   "zh": u"正在语法检查...",
                   "both": u"正在语法检查(linting)..."}
_STATUS_STALE = {"en": u" (stale)",
                 "zh": u"（旧结果）",
                 "both": u" (stale / 旧结果)"}
_STATUS_PENDING = {"en": u"lint pending; showing last results",
                   "zh": u"完整检查待完成；显示最后结果",
                   "both": u"lint pending; showing last results / 完整检查待完成"}
_STATUS_TIMEOUT = {"en": u"lint timed out or failed; results incomplete",
                   "zh": u"完整检查超时或失败；结果不完整",
                   "both": u"lint timed out or failed; results incomplete / 检查未完成"}
_STATUS_BASIC_ONLY = {"en": u"no compiler: basic checks only",
                      "zh": u"未检测到编译器：仅基础检查",
                      "both": u"no compiler: basic checks only / 未检测到编译器"}
_SEV_TAG = {"en": {True: u"[error]", False: u"[warning]"},
            "zh": {True: u"[错误]", False: u"[警告]"},
            "both": {True: u"[error / 错误]", False: u"[warning / 警告]"}}


def _loc_str(lang, line, col):
    """诊断面板里的位置前缀，按显示语言生成。"""
    if lang == "zh":
        return u"第%d行%d列" % (line, col)
    if lang == "both":
        return u"line %d:%d (第%d行%d列)" % (line, col, line, col)
    return u"line %d:%d" % (line, col)


_MEMBER_ERROR_RE = re.compile(
    r"(?:has|have)\s+no\s+member\s+named|no\s+member\s+named|"
    r"not\s+a\s+member\s+of|is\s+not\s+a\s+member", re.IGNORECASE)


def _diag_identity(d):
    """Only exact duplicates collapse; independent same-line findings survive."""
    return (d.get("line"), d.get("col"), d.get("sev_en") or "",
            d.get("code") or "", d.get("msg") or "")


def _diagnostics_stale(st, view_id=None):
    """诊断是否已过期：编译器结果过期、clangd 客户端已死，或 30s 无推送。"""
    if bool(st.get("compiler_stale")):
        return True
    client = _clangd_state.get("client")
    clangd_engine = str(_s("lint_engine", "compiler")) == "clangd"
    if client is not None:
        try:
            if not client.is_ready():
                return True
        except Exception:
            return True
    elif clangd_engine and st.get("clangd"):
        # 引擎要求 clangd 但客户端已缺席：旧 clangd 波浪线不能当真。
        return True
    if clangd_engine and view_id is not None and st.get("clangd"):
        pushed = _CLANGD_PUSH_AT.get(view_id)
        if pushed is not None and time.time() - pushed > _CLANGD_STALE_AFTER:
            return True
    return False


def _diag_for_text(d, view):
    """给诊断补上文件名（面板 / 剪贴板 / popup 共用 ca_ui.format_diag）。"""
    if d.get("file"):
        return d
    nd = dict(d)
    nd["file"] = view.file_name() or u"<untitled>"
    return nd


def _diag_note_for_text(d, note, view):
    """给 note 补上位置与文件名。"""
    nd = dict(note or {})
    if not nd.get("file"):
        nd["file"] = d.get("file") or view.file_name() or u"<untitled>"
    if nd.get("line") is None:
        nd["line"] = d.get("line")
    if nd.get("col") is None:
        nd["col"] = d.get("col")
    return nd


def _inline_diagnostics_mode():
    """行末内联诊断模式：all（错误+警告，默认）/ errors（仅错误）/ off。"""
    mode = str(_s("inline_diagnostics", "all") or "all").strip().lower()
    if mode not in ("all", "errors", "off"):
        return "all"
    return mode


def _inline_message_text(msgs, limit=120, max_items=3):
    """把同一行的多条诊断消息拼成一段行末文本（每条截断到 limit）。"""
    out = []
    for t in msgs[:max_items]:
        t = u"%s" % (t,)
        if len(t) > limit:
            t = t[:limit - 3] + u"..."
        out.append(t)
    return u"  \u00b7  ".join(out)


def _caret_line_diag_text(view):
    """光标所在行的第一条诊断消息（状态栏用，免去悬停）。没有则返回 None。"""
    try:
        sel = view.sel()
        if not sel:
            return None
        row = view.rowcol(sel[0].begin())[0]
        for d in (_diag_items.get(view.id()) or []):
            try:
                if max(int(d.get("line") or 0) - 1, 0) != row:
                    continue
            except Exception:
                continue
            text = ca_engine.format_message(d.get("msg"), d.get("zh"),
                                            _display_language())
            if len(text) > 80:
                text = text[:77] + u"..."
            is_err = d.get("sev_en") in ("error", "fatal error")
            icon = u"\u2716" if is_err else u"\u26a0"
            return u"%s %s" % (icon, text)
    except Exception:
        return None
    return None


def render_diagnostics(view_id):
    """合并两级检查结果，按精确诊断身份去重后渲染。"""
    view = _view_by_id(view_id)
    if view is None or not view.is_valid():
        return
    if not _is_cpp(view):
        return

    st = _lint_state.get(view_id, {})
    comp = st.get("compiler") or []
    clangd_diags = st.get("clangd") or []
    basic_diags = list(st.get("basic") or [])

    # Apply diagnostic filters.  translate_message() removes the [-W...]
    # suffix, so match against the preserved "code" field rather than msg.
    filters = set(_diag_filter_codes())
    if filters:
        def _filter(src):
            out = []
            for d in src:
                code = _normalize_diag_filter(d.get("code"))
                if code and code in filters:
                    continue
                out.append(d)
            return out
        comp = _filter(comp)
        clangd_diags = _filter(clangd_diags)
        basic_diags = _filter(basic_diags)

    incomplete_line = _incomplete_member_line(view)
    # WP4 诊断分槽合并：来源优先级 clangd > compiler > basic；同一
    # (line, col) 重叠时按 tier 优先级取一，消除双画与互相覆盖闪跳。
    diags = []
    occupied = set()
    seen = set()
    for source, src_diags in (("clangd", clangd_diags),
                              ("compiler", comp),
                              ("basic", basic_diags)):
        for d in src_diags:
            if incomplete_line and d.get("line") == incomplete_line and \
                    _MEMBER_ERROR_RE.search(d.get("msg") or ""):
                continue
            key = _diag_identity(d)
            if key in seen:
                continue
            pos = (d.get("line"), d.get("col"))
            # 两个确认级来源（clangd 与 compiler）在同一 (line, col) 重叠时
            # 按 tier 优先级取一（clangd 优先），消除双画；基础级是独立
            # 启发式猜测，仅按 identity 去重（既有的同位置启发式保留约定）。
            if source != "basic" and pos in occupied:
                continue
            seen.add(key)
            if source != "basic":
                occupied.add(pos)
            diags.append(d)
    diags.sort(key=lambda x: (x["line"], x["col"]))
    _diag_items[view.id()] = diags

    # ---- 诊断显示：波浪线优先、消息按需 ----
    # 始终画波浪线（便宜、即时、不挤代码）。内联 phantom 只给"已确认级"
    # (编译器/clangd)，且默认关闭（show_phantoms=false）——每行都塞一个
    # phantom 会把代码顶下去、打字时刷屏。即时基础级(tier=basic) 是启发式
    # 猜测，只画波浪线、绝不出 phantom，与确认级在视觉上区分开。
    # 消息按需：悬停任意错误弹出消息（on_hover_async）；完整列表进诊断面板
    # (_diag_store) + 状态栏计数。
    err_regions = []
    warn_regions = []
    prov_err_regions = []    # 即时基础级（猜测）：只画波浪线
    prov_warn_regions = []
    phantoms = []
    panel_lines = []
    n_err = n_warn = 0
    max_pt = view.size()
    lang = _display_language()
    # 诚实 stale：编译器结果过期，或 clangd 客户端 dead / 30s 无推送。
    stale = _diagnostics_stale(st, view_id)
    compiler_stale = bool(st.get("compiler_stale")) or stale
    show_ph = bool(_s("show_phantoms", False))
    inline_mode = _inline_diagnostics_mode()
    inline_line_msgs = {}
    # gutter 图标（参考 LSP-clangd）：优先用 LSP 的 PNG 图标
    # （Packages/LSP/icons/error.png | warning.png，已装 LSP 时），否则退回
    # ST 内置 icon 名（dot/circle/bookmark，单色）。只给"已确认级"画图标；
    # 即时基础级是猜测，保持只有波浪线。设 diagnostics_gutter_marker=""
    # 可整体关闭。详见 _gutter_icons()。
    marker = _s("diagnostics_gutter_marker", "auto")
    err_icon, warn_icon = _gutter_icons(marker)
    err_icon_regions = []
    warn_icon_regions = []

    for d in diags:
        ln = max(int(d["line"]) - 1, 0)
        col = max(int(d["col"]) - 1, 0)
        try:
            pt = view.text_point(ln, col)
        except Exception:
            continue
        if pt > max_pt:
            continue
        # 一次取该行片段再按标识符规则定位词尾，避免逐字符 substr
        # （诊断密集时每条最多 80 次 substr，UI 线程开销明显）。
        line_end = view.line(pt).b
        limit = min(line_end, pt + 80)
        tail = view.substr(sublime.Region(pt, limit))
        # \w 匹配标识符字符（字母/数字/下划线，含 Unicode），保证像
        # push_back / my_var 这类带下划线的标识符被完整画上波浪线。
        # （旧实现用 [^\W_]+ 排除了下划线，push_back 只画到 push 就停了。）
        m = re.match(r"\w+", tail)
        if m:
            end = pt + m.end()
        else:
            # 标点/括号处报错（如 expected ';'）：覆盖整段非空白 token；
            # 旧实现只画 1 个字符，波浪线太小几乎悬不准。
            m2 = re.match(r"\S+", tail)
            end = pt + (m2.end() if m2 else 1)
        if end > max_pt:
            end = max_pt
        region = sublime.Region(pt, end)
        is_err = d.get("sev_en") in ("error", "fatal error")
        provisional = d.get("tier") == "basic"
        if is_err:
            n_err += 1
            (prov_err_regions if provisional else err_regions).append(region)
        else:
            n_warn += 1
            (prov_warn_regions if provisional else warn_regions).append(region)
        # gutter 图标只给已确认级（即时基础级是猜测，保持只有波浪线）
        if not provisional and (err_icon or warn_icon):
            (err_icon_regions if is_err else warn_icon_regions).append(region)

        # 语言在渲染时才决定：诊断缓存因此与 display_language 无关
        text = ca_engine.format_message(d.get("msg"), d.get("zh"), lang)
        if provisional:
            text = u"%s %s" % (_BASIC_TAG[lang], text)
        elif compiler_stale:
            text += _STATUS_STALE[lang]
        # 内联 phantom：仅确认级 + 用户显式开启（默认关，消息走悬停/面板）
        if show_ph and not provisional and len(phantoms) < 40:
            phantoms.append(sublime.Phantom(
                region,
                ca_ui.phantom_html("error" if is_err else "warning", text),
                sublime.LAYOUT_BELOW))
        # 行末内联消息（Sublime 构建输出风格）：错误总显示，警告按模式决定。
        if inline_mode != "off" and (is_err or inline_mode == "all"):
            inline_line_msgs.setdefault(ln, []).append((is_err, text))
        # 面板输出（与剪贴板 / popup 共用 ca_ui.format_diag）
        panel_lines.append(ca_ui.format_diag(_diag_for_text(d, view), lang))
        for note in (d.get("notes") or []):
            panel_lines.append(u"    note " + ca_ui.format_note(
                _diag_note_for_text(d, note, view), lang))

    # ---- 行末内联消息 phantom（LAYOUT_INLINE，Sublime 构建输出风格） ----
    inline_phantoms = []
    if inline_line_msgs:
        layout_inline = getattr(sublime, "LAYOUT_INLINE", 1)
        for ln_i in sorted(inline_line_msgs.keys())[:80]:
            entries = inline_line_msgs[ln_i]
            msgs = [e[1] for e in entries]
            any_err = any(e[0] for e in entries)
            try:
                line_pt = view.text_point(ln_i, 0)
                end_pt = view.line(line_pt).b
            except Exception:
                continue
            inline_phantoms.append(sublime.Phantom(
                sublime.Region(end_pt, end_pt),
                ca_ui.inline_phantom_html(
                    "error" if any_err else "warning",
                    _inline_message_text(msgs)),
                layout_inline))

    flags = (sublime.DRAW_SQUIGGLY_UNDERLINE | sublime.DRAW_NO_FILL |
             sublime.DRAW_NO_OUTLINE)
    icon_flags = (getattr(sublime, "HIDE_ON_MINIMAP", 0) |
                  getattr(sublime, "DRAW_NO_FILL", 0) |
                  getattr(sublime, "DRAW_NO_OUTLINE", 0) |
                  getattr(sublime, "NO_UNDO", 0))
    err_scope = ca_ui.scope_for(True, False, stale)
    warn_scope = ca_ui.scope_for(False, False, stale)
    prov_err_scope = ca_ui.scope_for(True, True, stale)
    prov_warn_scope = ca_ui.scope_for(False, True, stale)

    # WP4 渲染指纹：按 (key, region 列表) 跳过未变化的 erase/add_regions。
    fp = _RENDER_FP.setdefault(view.id(), {})

    def _apply_regions(key, regions, scope, icon, region_flags):
        sig = (scope, icon, region_flags,
               tuple((r.begin(), r.end()) for r in regions))
        if fp.get(key) == sig:
            return
        fp[key] = sig
        view.erase_regions(key)
        if regions:
            view.add_regions(key, regions, scope, icon, region_flags)

    _apply_regions("ca_errors", err_regions, err_scope, "", flags)
    _apply_regions("ca_warnings", warn_regions, warn_scope, "", flags)
    _apply_regions("ca_prov_errors", prov_err_regions,
                   prov_err_scope, "", flags)
    _apply_regions("ca_prov_warnings", prov_warn_regions,
                   prov_warn_scope, "", flags)
    _apply_regions("ca_errors_icon",
                   err_icon_regions if err_icon else [],
                   err_scope, err_icon, icon_flags)
    _apply_regions("ca_warnings_icon",
                   warn_icon_regions if warn_icon else [],
                   warn_scope, warn_icon, icon_flags)

    all_phantoms = list(phantoms) + list(inline_phantoms)
    ps = _phantom_sets.get(view.id())
    if ps is None:
        if all_phantoms:
            ps = sublime.PhantomSet(view, "ca")
            _phantom_sets[view.id()] = ps
            ps.update(all_phantoms)
    else:
        ps.update(all_phantoms)

    # ---- 状态栏：诊断计数的唯一写入者（ca_ui.status_segments）----
    cstatus = st.get("compiler_status")
    note = None
    if cstatus == "timeout":
        note = _STATUS_TIMEOUT[lang]
    elif cstatus == "basic_only":
        # 无编译器：状态栏始终如实标注，干净文件也不再静默为空。
        note = _STATUS_BASIC_ONLY[lang]
    elif cstatus == "pending":
        note = _STATUS_LINTING[lang]
    elif compiler_stale:
        note = _STATUS_PENDING[lang]
    elif not (n_err or n_warn) and (comp or st.get("basic")):
        note = _STATUS_CLEAN[lang]
    if note or n_err or n_warn:
        status = ca_ui.status_segments(
            engine=str(_s("lint_engine", "compiler")),
            counts=(n_err, n_warn), note=note)
        if compiler_stale and cstatus != "pending":
            status += _STATUS_STALE[lang]
    else:
        status = u""
    view.set_status(ca_ui.STATUS_KEY, status)

    _diag_store[view.id()] = panel_lines


def _view_by_id(vid):
    for w in sublime.windows():
        for v in w.views():
            if v.id() == vid:
                return v
    return None


# ---------------------------------------------------------------------------
# clangd hover 悬停文档 / signature help 函数签名提示
# ---------------------------------------------------------------------------

_sig_timers = ca_state.STATE.sig_timers   # view_id -> threading.Timer（签名提示防抖）


def _html_escape(s):
    """HTML 转义（单一实现：ca_ui.html_escape，含引号）。"""
    return ca_ui.html_escape(s)

# 这些控制流关键字的括号内不弹签名提示
_SIG_KEYWORD_BLACKLIST = frozenset((
    "if", "for", "while", "switch", "return", "sizeof", "catch",
    "else", "do", "new", "delete", "throw", "static_assert",
))


def _clangd_fetch(fname, method, text, offset, timeout=0.5):
    """向 clangd 发送 hover / signatureHelp 请求的公共入口。

    返回解析结果或 None；找不到客户端/文件时返回 None。
    """
    client = _clangd_state["client"]
    if client is None or not client.is_ready():
        return None
    if method == "hover":
        return client.hover(fname, text, offset, timeout=timeout)
    return client.signature_help(fname, text, offset, timeout=timeout)


class CaHoverCommand(sublime_plugin.TextCommand):
    """在指定位置弹出 clangd 悬停文档（UI 线程执行）。"""

    def is_enabled(self, **kwargs):
        return True

    def run(self, edit, point=None, body=None):
        view = self.view
        if not body:
            return
        html = ca_ui.popup_html(None, body)
        try:
            view.show_popup(html, sublime.HIDE_ON_MOUSE_MOVE_AWAY,
                            location=point, max_width=640)
            _clangd_state["sig_active"] = False
        except Exception as e:
            _log_error("hover popup", e)


class CaSignaturePopupCommand(sublime_plugin.TextCommand):
    """弹出函数签名提示 popup（UI 线程执行）。"""

    def run(self, edit, got=None):
        view = self.view
        if not got:
            return
        lines = got.get("lines") or []
        body_parts = []
        for label, active in lines:
            esc = ca_ui.html_escape(label)
            if active:
                body_parts.append(
                    '<div class="sig-active">\u276f %s</div>' % esc)
            else:
                body_parts.append('<div class="sig-other">%s</div>' % esc)
        doc = got.get("doc")
        if doc:
            body_parts.append(
                '<div class="sig-doc">%s</div>' % ca_ui.html_escape(doc))
        html = ca_ui.popup_html(None, u"".join(body_parts),
                                body_is_html=True)
        try:
            view.show_popup(html,
                            sublime.HIDE_ON_MOUSE_MOVE_AWAY, max_width=640)
            _clangd_state["sig_active"] = True
        except Exception as e:
            _log_error("signature popup", e)


def _diag_at_point(view, point):
    """返回 point 所在行的诊断（按行宽松匹配：悬停该行任意处都能看消息）。

    早期实现要求鼠标精确落在出错词的 region 内，悬停在波浪线/行内其它
    位置就匹配不到（表现为"鼠标放上去没弹窗"）。改为按行匹配后，只要
    悬停在有诊断的那一行就弹出该行全部诊断（上限 5 条）。
    只在 UI 线程调用（view 的 rowcol 非线程安全）。
    """
    try:
        diags = _diag_items.get(view.id()) or []
    except Exception:
        return []
    if not diags:
        return []
    try:
        row = view.rowcol(point)[0]
    except Exception:
        return []
    out = []
    for d in diags:
        try:
            if max(int(d["line"]) - 1, 0) == row:
                out.append(d)
        except Exception:
            continue
    return out


def _gutter_icons(marker):
    """返回 (错误图标, 警告图标)；空串表示不画该级 gutter 图标。

    优先用 LSP-clangd 的 PNG（Packages/LSP/icons/error.png | warning.png，
    已装 LSP 时），否则退回 ST 内置 icon 名（dot/circle/bookmark，单色）。
    marker（diagnostics_gutter_marker）：
      ""       → 都关闭
      "auto"   → 有 LSP 用其 PNG，否则内置 circle/dot（默认）
      内置名    → 错误用它、警告用 dot
      PNG 路径  → 错误与警告都用它
    """
    if not isinstance(marker, str):
        marker = "auto"
    if marker == "":
        return ("", "")

    def _lsp_png(name):
        try:
            if sublime is not None and hasattr(sublime, "find_resources"):
                for h in (sublime.find_resources(name) or []):
                    if h.startswith("Packages/LSP/icons/"):
                        return h
        except Exception as e:
            _log_error('_lsp_png', e)
        return None

    if "/" in marker or marker.endswith(".png"):
        return (marker, marker)
    if marker in ("dot", "circle", "bookmark"):
        return (marker, "dot")
    # auto / 未知值：优先 LSP 的 PNG，否则内置名
    return (_lsp_png("error.png") or "circle",
            _lsp_png("warning.png") or "dot")


def _show_diag_popup(view, point):
    """悬停到诊断上：弹出该处诊断消息（本地、即时，不走 clangd 往返）。"""
    try:
        if not view.is_valid():
            return
        diags = _diag_at_point(view, point)
        if not diags:
            return
        lang = _display_language()
        parts = []
        for d in diags[:5]:
            text = ca_engine.format_message(d.get("msg"), d.get("zh"), lang)
            is_err = d.get("sev_en") in ("error", "fatal error")
            tag = _SEV_TAG[lang][bool(is_err)]
            provisional = d.get("tier") == "basic"
            head = u"%s%s" % (tag, _BASIC_TAG[lang] if provisional else u"")
            loc = _loc_str(lang, d.get("line"), d.get("col"))
            parts.append(u'<div><b>%s</b> %s</div><pre>%s</pre>' % (
                ca_ui.html_escape(head), ca_ui.html_escape(loc),
                ca_ui.html_escape(text)))
        view.show_popup(
            ca_ui.popup_html(None, u"".join(parts), body_is_html=True),
            sublime.HIDE_ON_MOUSE_MOVE_AWAY,
            location=point, max_width=640)
        _clangd_state["sig_active"] = False
    except Exception as e:
        _log_error("diag hover popup", e)


def run_hover(view, point):
    """Read the hovered symbol on the UI thread, then request the hover
    document on a worker thread. Only the finished popup hops back with
    set_timeout, so a slow clangd can never stall typing.
    """
    try:
        if not view.is_valid() or not _is_cpp(view):
            return
        if not _clangd_enabled() or \
                not _s("enable_hover", True):
            return
        fname = view.file_name()
        if not fname:
            return
        try:
            word = view.substr(view.word(point)).strip()
        except Exception:
            return
        if not word:
            return
        st = _clangd_state
        # 同一符号且弹窗已开：不重复请求
        if view.is_popup_visible() and st.get("hover_word") == word:
            return
        st["hover_word"] = word
        seq = st["hover_seq"] = st.get("hover_seq", 0) + 1
        size = view.size()
        if size > _CLANGD_MAX_CHARS:
            return
        text = view.substr(sublime.Region(0, size))
        cache_key = (fname, view.change_count(), point, word)
        with _clangd_state_lock:
            cached = st["hover_cache"].get(cache_key)
        if cached:
            view.run_command("ca_hover", {"point": point, "body": cached})
            return
        if cache_key in st["hover_inflight"]:
            return
        st["hover_inflight"].add(cache_key)

        def work():
            try:
                got = _clangd_fetch(fname, "hover", text, point)
                if not got:
                    st["hover_inflight"].discard(cache_key)
                    return

                def show():
                    try:
                        st["hover_inflight"].discard(cache_key)
                        if not view.is_valid() or \
                                _clangd_state.get("hover_seq") != seq:
                            return
                        with _clangd_state_lock:
                            cache = st["hover_cache"]
                            cache[cache_key] = got[1]
                            if len(cache) > 32:
                                cache.clear()
                        view.run_command("ca_hover", {"point": point,
                                                      "body": got[1]})
                    except Exception as e:
                        _log_error("hover popup show", e)

                sublime.set_timeout(show, 0)
            except Exception as e:
                st["hover_inflight"].discard(cache_key)
                _log_error("hover", e)

        th = threading.Thread(target=work)
        th.daemon = True
        th.start()
    except Exception as e:
        _log_error("hover", e)


def _show_local_signature(view, point, text, change_count):
    """builtin 模式下的签名提示：只查同文件，纯 Python，无子进程。

    FastEngine 的 ``call_info`` 已经能给出完整签名、当前实参下标和形参
    声明，直接复用它，纯本地模式的签名体验与 clangd 基本一致。
    """
    try:
        info = ca_fast.call_info(text, point,
                                 cache_key=view.buffer_id(),
                                 version=change_count)
        if not info:
            if _clangd_state.pop("sig_active", None):
                try:
                    if view.is_popup_visible():
                        view.hide_popup()
                except Exception as e:
                    _log_error('_show_local_signature', e)
            return
        signature = info.signature or (u"%s(...)" % info.name)
        doc = None
        if info.param:
            doc = _msgf(u"arg %d/%d: %s", u"参数 %d/%d：%s",
                        info.arg_index + 1, info.arg_count, info.param)
        view.run_command("ca_signature_popup",
                         {"got": {"lines": [(signature, True)],
                                  "doc": doc}})
    except Exception as e:
        _log_error("local signature help", e)


def run_signature_help(view):
    """检测光标是否在函数调用括号内；是则请求签名提示并弹窗。

    触发判定：从光标向前找最近的未闭合 "("，且它前面是函数名
    （标识符，排除 if/for/while 等控制流关键字）。
    打字过程中每次输入都会重新检测（80ms 防抖）。
    """
    try:
        if not view.is_valid() or not _is_cpp(view):
            return
        if not _s("enable_signature_help", True):
            return
        # 补全弹窗开着时不打扰
        if hasattr(view, "is_auto_complete_visible") and \
                view.is_auto_complete_visible():
            return
        client = _clangd_state["client"]
        use_clangd = _clangd_enabled() and client is not None \
            and client.is_ready()
        fname = view.file_name()
        if use_clangd and not fname:
            return
        try:
            pt = view.sel()[0].begin()
        except Exception:
            return
        # 向前扫描找未闭合的 "("（最多回看 600 字符）
        look = view.substr(sublime.Region(max(0, pt - 600), pt))
        depth = 0
        paren_off = -1
        i = len(look) - 1
        while i >= 0:
            ch = look[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                if depth == 0:
                    paren_off = i
                    break
                depth -= 1
            i -= 1
        ok = False
        name = ""
        if paren_off >= 0:
            j = paren_off - 1
            while j >= 0 and (look[j].isalnum() or look[j] == "_"):
                j -= 1
            name = look[j + 1:paren_off]
            if name and (name[0].isalpha() or name[0] == "_") and \
                    name not in _SIG_KEYWORD_BLACKLIST:
                ok = True
        if not ok:
            # 已离开括号：若是我们的签名弹窗则关闭
            if _clangd_state.pop("sig_active", None):
                try:
                    if view.is_popup_visible():
                        view.hide_popup()
                except Exception as e:
                    _log_error('run_signature_help', e)
            return
        size = view.size()
        if size > _CLANGD_MAX_CHARS:
            return
        text = view.substr(sublime.Region(0, size))
        cc = view.change_count()
        if not use_clangd:
            # builtin（或 auto 且 clangd 未就绪）：本地签名提示。
            _show_local_signature(view, pt, text, cc)
            return
        inflight = (fname, cc, pt)
        if inflight in _clangd_state["sig_inflight"]:
            return
        _clangd_state["sig_inflight"].add(inflight)
        seq = _clangd_state["sig_seq"] = \
            _clangd_state.get("sig_seq", 0) + 1

        def work():
            try:
                got = _clangd_fetch(fname, "signature", text, pt)
                if not got:
                    _clangd_state["sig_inflight"].discard(inflight)
                    return

                def show():
                    try:
                        st = _clangd_state
                        st["sig_inflight"].discard(inflight)
                        if not view.is_valid() or \
                                st.get("sig_seq") != seq:
                            return
                        # 结果生成期间又打了字或移动了光标：作废
                        if view.change_count() != cc:
                            return
                        sel = view.sel()
                        if not sel or sel[0].begin() != pt:
                            return
                        view.run_command("ca_signature_popup", {"got": got})
                    except Exception as e:
                        _log_error("signature popup", e)

                sublime.set_timeout(show, 0)
            except Exception as e:
                _clangd_state["sig_inflight"].discard(inflight)
                _log_error("signature help", e)

        th = threading.Thread(target=work)
        th.daemon = True
        th.start()
    except Exception as e:
        _log_error("signature help", e)


# ---------------------------------------------------------------------------
# 语言切换命令
# ---------------------------------------------------------------------------

class CaSetDisplayLanguageCommand(sublime_plugin.ApplicationCommand):
    """Set display_language through the settings API and re-render open views.

    诊断条目同时携带中英文文本，语言在渲染时才选定，所以切换语言
    不需要作废任何缓存。
    """

    def run(self, lang):
        if lang not in ("en", "zh", "both"):
            _notify(
                "[CppAssistant] invalid language: %s" % lang)
            return
        _set_setting("display_language", lang)
        _refresh_cpp_views()
        _notify("[CppAssistant] diagnostic language: %s" % lang)
        # Menu language follows the diagnostic language; "both" keeps the
        # English menu because a bilingual menu is not practical.
        menu_lang = "zh" if lang == "zh" else "en"
        _set_setting("menu_language", menu_lang)
        _sync_menu_language(menu_lang)

    def is_checked(self, lang=None):
        return _display_language() == lang


class CaSetLanguageCommand(sublime_plugin.ApplicationCommand):
    """One switch for every language surface.

    Sets the menu bar, the completion popup (details, type labels, origin)
    and diagnostics/error messages at once. Previously menu_language and
    display_language had to be changed separately, which is why a Chinese
    user could still see English completion hints.
    """

    def run(self, lang):
        if lang not in ("en", "zh", "both"):
            _notify(
                "[CppAssistant] invalid language: %s" % lang)
            return
        _set_setting("display_language", lang)
        menu_lang = "zh" if lang == "zh" else "en"
        _set_setting("menu_language", menu_lang)
        _sync_menu_language(menu_lang)
        _refresh_cpp_views()
        label = {"en": "English", "zh": u"简体中文",
                 "both": "English / 中文"}.get(lang, lang)
        _notify("[CppAssistant] language: %s" % label)

    def is_checked(self, lang=None):
        return _display_language() == lang


class CaToggleMenuLanguageCommand(sublime_plugin.ApplicationCommand):
    """Toggle menu language between English and Chinese."""

    def run(self):
        current = _s("menu_language", "en")
        new_lang = "en" if current == "zh" else "zh"
        _set_setting("menu_language", new_lang)
        _sync_menu_language(new_lang)
        _notify(
            "[CppAssistant] menu language: %s"
            % ("中文" if new_lang == "zh" else "English"))


class CaSetCompletionModeCommand(sublime_plugin.ApplicationCommand):
    """Switch the completion matching style.

    clangd = LSP-clangd 风格（作用域内前缀 + 模糊匹配）；
    basic  = 仅严格前缀匹配。补全缓存键含该模式，改完自愈。
    """

    def run(self, mode):
        if mode not in ("clangd", "basic"):
            _notify(
                "[CppAssistant] invalid completion mode: %s" % mode)
            return
        if not _set_setting("enable_clangd_style_completion",
                            mode == "clangd"):
            return
        _notify("[CppAssistant] completion mode: %s" % mode)

    def is_checked(self, mode=None):
        return bool(_s("enable_clangd_style_completion", True)) == \
            (mode == "clangd")


class CaSetCompletionEngineCommand(sublime_plugin.ApplicationCommand):
    """Switch the completion engine.

    builtin = 纯 Python（FastEngine + 内置 STL 数据库，不开子进程）；
    auto    = 有 clangd 就用，找不到时静默回退 builtin；
    clangd  = 内嵌 LSP 客户端驱动真实 clangd（语义补全）。
    """

    def run(self, engine):
        if engine not in _ENGINE_MODES:
            _notify(
                "[CppAssistant] invalid completion engine: %s" % engine)
            return
        if not _set_setting("completion_engine", engine):
            return
        # 客户端和它的补全缓存都属于上一个引擎，一起退役；
        # 切回 clangd/auto 时由首次补全懒启动。
        _stop_clangd_client()
        if engine == "builtin":
            # 纯本地模式连 libclang 也释放，内存才真的降下来。
            _release_libclang()
        label = {"builtin": "builtin (pure Python, no clangd)",
                 "auto": "auto (clangd when available)",
                 "clangd": "clangd"}.get(engine, engine)
        _notify("[CppAssistant] completion engine: %s" % label)

    def is_checked(self, engine=None):
        return _completion_engine() == engine


class CaSetLintEngineCommand(sublime_plugin.ApplicationCommand):
    """Switch the diagnostics source (lint_engine).

    compiler = 后台调用 g++/clang++ 完整检查；
    clangd   = 直接用 clangd 推送的 publishDiagnostics（要求
               completion_engine 为 auto 或 clangd）；
    libclang = 通过 ctypes 调用 libclang C API（可选，PCH 加速）。
    """

    def run(self, engine):
        if engine not in ("compiler", "clangd", "libclang"):
            _notify(
                "[CppAssistant] invalid lint engine: %s" % engine)
            return

        # 诊断引擎有前置条件：clangd 诊断依赖 clangd 客户端运行，而客户端
        # 只在 completion_engine 为 auto/clangd 时启动；libclang 诊断同样
        # 被 _libclang_allowed() 在 builtin 模式下拦下。默认补全引擎是
        # builtin，若只改 lint_engine 就会出现"选了 clangd/libclang 却
        # 完全没有诊断"的静默失效（XC-new-3）。这里自动补足前置条件，
        # 并明确告知用户，避免悄悄失效。
        note = ""
        if engine == "clangd" and not _clangd_enabled():
            _set_setting("completion_engine", "auto")
            _stop_clangd_client()  # 让首次补全按新 sig 懒启动 clangd
            note = " (completion engine -> auto)"
        elif engine == "libclang" and not _libclang_allowed():
            # 打开 builtin 下的 libclang 叠加开关，语义引擎才会真正加载。
            _set_setting("builtin_uses_libclang", True)
            note = " (builtin_uses_libclang -> true)"

        _set_setting("lint_engine", engine)
        # clangd 模式等它推下一轮；其余模式立刻补一次检查
        _refresh_cpp_views(rerun_lint=(engine in ("compiler", "libclang")))
        if engine == "clangd":
            for w in sublime.windows():
                for v in w.views():
                    if _is_cpp(v):
                        _warm_clangd_document(v)
        elif engine == "libclang":
            # 后台加载 libclang 并预热 PCH，首次补全/F12 即可命中缓存
            th = threading.Thread(target=_semantic_engine)
            th.daemon = True
            th.start()
        _notify(
            "[CppAssistant] lint engine: %s%s" % (engine, note))

    def is_checked(self, engine=None):
        return str(_s("lint_engine", "compiler")) == engine


class CaPanelClearCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        view = self.view
        view.erase(edit, sublime.Region(0, view.size()))


class CaShowDiagnosticsCommand(sublime_plugin.WindowCommand):
    def run(self):
        view = self.window.active_view()
        if view is None:
            return
        lines = _diag_store.get(view.id(), [])
        panel = self.window.create_output_panel("ca_diagnostics")
        panel.settings().set("word_wrap", True)
        panel.run_command("ca_panel_clear")
        txt = "\n".join(lines) if lines else u"No diagnostics."
        panel.run_command("append", {"characters": txt, "force": True})
        self.window.run_command("show_panel",
                                {"panel": "output.ca_diagnostics"})


class CaCopyDiagnosticCommand(sublime_plugin.TextCommand):
    """Copy the diagnostic at the current cursor position to clipboard.

    Formats as: [file:line:col] Severity: message (zh)
    """

    def run(self, edit):
        view = self.view
        vid = view.id()
        diags = _diag_items.get(vid, [])
        if not diags:
            _notify("No diagnostics to copy")
            return

        # Get current cursor position
        sel = view.sel()
        if not sel:
            _notify("No selection")
            return
        cursor = sel[0].begin()
        row, col = view.rowcol(cursor)
        current_line = row + 1  # 1-based

        # Find diagnostics on current line; prefer errors over warnings.
        line_diags = [d for d in diags if d.get("line") == current_line]
        if not line_diags:
            _notify("No diagnostic on current line")
            return
        line_diags.sort(
            key=lambda d: 0 if d.get("sev_en") in ("error", "fatal error")
            else 1)
        diag = line_diags[0]

        # 与诊断面板共用 ca_ui.format_diag（单一文本格式）
        text = ca_ui.format_diag(_diag_for_text(diag, view),
                                 _display_language())
        sublime.set_clipboard(text)
        _notify("Diagnostic copied to clipboard")


class CaShowEngineStatusCommand(sublime_plugin.TextCommand):
    """补全引擎诊断：查看 clangd 是否真正接管补全（排查用）。

    弹窗 + 控制台同时输出：clangd 路径、客户端状态、最近补全来源
    统计（clangd / 内置兜底）、当前 C++ 标准等。
    """

    def run(self, edit):
        view = self.view
        st = _clangd_state
        stats = st.get("stats") or {}
        binary = ca_clangd.find_clangd(_s("clangd_binary", "") or None)
        c = st["client"]
        lines = [
            u"CppAssistant completion engine status",
            u"-----------------------------",
            u"clangd binary: %s" % (
                binary or u"not found (no clangd in PATH)"),
        ]
        if c is None:
            lines.append(u"clangd client: not started")
        else:
            try:
                lines.append(u"clangd client: alive=%s ready=%s" %
                             (c.is_alive(), c.is_ready()))
                try:
                    fname = view.file_name()
                    pre = c.is_preamble_ready(fname) if fname else False
                except Exception:
                    pre = False
                lines.append(u"preamble ready (diagnostics received): %s"
                             % pre)
                if not pre:
                    lines.append(u"(preamble still building: high standards "
                                 u"such as c++23 plus bits/stdc++.h need "
                                 u"about 10s from a cold start; completion "
                                 u"uses the builtin database meanwhile)")
            except Exception:
                lines.append(u"clangd client: status unavailable")
        lines.append(u"no_server flag: %s" % st.get("no_server"))
        lines.append(u"completion_engine: %s" % _completion_engine())
        lines.append(u"libclang in builtin mode: %s" %
                     _s("builtin_uses_libclang", False))
        lines.append(u"clangd_style: %s" %
                     _s("enable_clangd_style_completion", True))
        lines.append(u"enable_fast_engine: %s" %
                     _s("enable_fast_engine", True))
        try:
            fs = ca_fast.engine()
            stats_fast = fs.stats
            lines.append(
                u"FastEngine: analyses %d (incremental %d, reused tokens %d) "
                u"/ completions %d / definitions %d / checks %d "
                u"/ last %.2f ms / cache %d"
                % (stats_fast.get("analyses", 0),
                   stats_fast.get("incremental", 0),
                   stats_fast.get("reused_tokens", 0),
                   stats_fast.get("completions", 0),
                   stats_fast.get("definitions", 0),
                   stats_fast.get("checks", 0),
                   stats_fast.get("last_ms", 0.0),
                   fs.cache_size()))
        except Exception:
            lines.append(u"FastEngine: status unavailable")
        lines.append(u"cxx_standard: %s" %
                     _s("cxx_standard", "c++14"))
        lines.append(u"enable_libclang_engine: %s" %
                     _s("enable_libclang_engine", True))
        try:
            eng = _semantic_state.get("engine")
            if eng is None:
                if _semantic_state.get("error"):
                    lines.append(u"libclang: unavailable (%s)" %
                                 _semantic_state["error"])
                else:
                    lines.append(u"libclang: not loaded yet")
            else:
                lines.append(u"libclang: %s (%s)" %
                             (eng.path, eng.version))
                lines.append(u"libclang resource dir: %s" %
                             (eng.resource_dir or u"not found"))
                pch = eng.pch_status()
                lines.append(
                    u"libclang PCH: enabled=%s clang++=%s builds=%d "
                    u"hits=%d misses=%d building=%d"
                    % (pch["enabled"], pch["clang"] or u"not found",
                       pch["builds"], pch["hits"], pch["misses"],
                       pch["building"]))
                if pch.get("error"):
                    lines.append(u"libclang PCH error: %s" % pch["error"])
                s = eng.stats
                lines.append(
                    u"libclang stats: parses %d / reparses %d / "
                    u"completions %d / definitions %d / diagnostics %d "
                    u"/ last %.2f ms"
                    % (s.get("parses", 0), s.get("reparses", 0),
                       s.get("completions", 0), s.get("definitions", 0),
                       s.get("diagnostics", 0), s.get("last_ms", 0.0)))
        except Exception:
            lines.append(u"libclang: status unavailable")
        lines.append(u"completion source this session: clangd %d / "
                     u"libclang %d / builtin %d"
                     % (stats.get("clangd", 0), stats.get("libclang", 0),
                        stats.get("builtin", 0)))
        lines.append(u"current file saved: %s (clangd skips unsaved files)"
                     % bool(view.file_name()))
        lines.append(u"current file detected as C++: %s" % _is_cpp(view))
        msg = u"\n".join(lines)
        print("[CppAssistant] engine status")
        print(msg)
        sublime.message_dialog(msg)


class CaSetInlineDiagnosticsCommand(sublime_plugin.ApplicationCommand):
    """行末内联诊断消息（Sublime 构建输出风格）：all / errors / off。"""

    def run(self, mode):
        if mode not in ("all", "errors", "off"):
            _notify("[CppAssistant] invalid inline diagnostics mode: %s" % mode)
            return
        if not _set_setting("inline_diagnostics", mode):
            return
        _refresh_cpp_views()
        _notify("[CppAssistant] inline diagnostics: %s" % mode)

    def is_checked(self, mode=None):
        return _inline_diagnostics_mode() == mode


class CaTogglePhantomsCommand(sublime_plugin.ApplicationCommand):
    """显示/隐藏行内幽灵提示条（状态栏与波浪线不受影响）。"""

    def run(self):
        new = not bool(_s("show_phantoms", False))
        _set_setting("show_phantoms", new)
        _refresh_cpp_views()
        _notify("[CppAssistant] inline phantoms: %s" %
                               ("on" if new else "off"))

    def is_checked(self):
        return bool(_s("show_phantoms", False))


# ---------------------------------------------------------------------------
# 格式化（jiangly 码风）
# ---------------------------------------------------------------------------

CLANG_FORMAT_STYLE_DEFAULT = (
    "{ BasedOnStyle: Google, IndentWidth: 4, ColumnLimit: 100, "
    "AccessModifierOffset: -4, DerivePointerAlignment: false, "
    "PointerAlignment: Left, AllowShortIfStatementsOnASingleLine: false, "
    "AllowShortLoopsOnASingleLine: false, "
    "AllowShortCaseLabelsOnASingleLine: false, "
    "AllowShortFunctionsOnASingleLine: Inline, "
    "SortIncludes: Never, FixNamespaceComments: false, "
    "AlignConsecutiveAssignments: false, "
    "AlignConsecutiveDeclarations: false, "
    "AlignTrailingComments: false, InsertBraces: false }"
)


def _find_clang_format():
    p = _s("clang_format_path", "") or ""
    if p and os.path.isfile(p):
        return p
    return shutil.which("clang-format")


def _run_clang_format(src, clang_format, style, extra_args=None):
    """运行 clang-format；成功返回文本，失败返回 None。"""
    if clang_format is None:
        return None
    # 旧版 ST4（Python 3.3）没有 subprocess.CREATE_NO_WINDOW 命名常量
    creationflags = 0x08000000 if os.name == "nt" else 0
    startupinfo = _hidden_window_startupinfo()
    proc = None
    try:
        cmd = [clang_format, "--assume-filename=x.cpp",
               "--style=" + style] + list(extra_args or [])
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=creationflags,
            startupinfo=startupinfo)
        out, err = proc.communicate(input=src.encode("utf-8"), timeout=15)
    except Exception:
        out, err = None, b"timeout/error"
        if proc is not None:
            try:
                proc.kill()
            except Exception as e:
                _log_error('_run_clang_format', e)
    if out is not None and proc is not None and proc.returncode == 0:
        return _decode(out)
    if err:
        print("[CppAssistant] clang-format failed:",
              _decode(err).strip())
    return None


def _format_source(src, clang_format, style, width):
    """在工作线程里跑格式化，返回 (新文本, 引擎名)。

    只做纯计算，不碰 Sublime API；clang-format 不可用或失败时退回
    内置 jiangly 风格引擎。
    """
    formatted = _run_clang_format(src, clang_format, style)
    if formatted is not None:
        return formatted, u"clang-format"
    return ca_engine.format_code(src, width), u"builtin fallback engine"


def _format_range_source(src, clang_format, style, width,
                         start_line, end_line, start_offset, end_offset):
    """只格式化选区覆盖的完整行，返回 (新文本, 引擎名)。

    clang-format 的 ``--lines`` 会输出完整文件（选区外的行保持不变）；
    不可用时退回 ca_engine 的范围格式化器，同样只改选中的行。
    """
    formatted = _run_clang_format(
        src, clang_format, style,
        ["--lines=%d:%d" % (start_line, end_line)])
    if formatted is not None:
        return formatted, u"clang-format"
    return (ca_engine.format_code_range(
        src, start_offset, end_offset, width), u"builtin fallback engine")


class CaFormatDocumentCommand(sublime_plugin.TextCommand):
    """格式化整个文档。

    命令面板/键位调用时在线程里跑，避免大文件或 clang-format 启动
    时卡住界面；format_on_save 以 sync=True 调用，保证保存前文本已经
    替换完毕。异步期间若缓冲区被修改或视图关闭，结果直接丢弃。
    """

    def run(self, edit, sync=False):
        view = self.view
        if not _is_cpp(view):
            _set_status(view, "ca_fmt", _msg(u"only C/C++ files are supported", u"仅支持 C/C++ 文件"))
            return
        src = view.substr(sublime.Region(0, view.size()))
        if not src.strip():
            return
        try:
            anchor_row = view.rowcol(view.sel()[0].begin())[0]
        except Exception:
            anchor_row = 0
        clang_format = _find_clang_format()
        style = _s("clang_format_style", CLANG_FORMAT_STYLE_DEFAULT)
        width = int(_s("indent_width", 4))
        change_count = view.change_count()

        if sync:
            new_text, engine_name = _format_source(
                src, clang_format, style, width)
            self._apply(view, src, change_count, anchor_row,
                        new_text, engine_name)
            return

        _status_transient(view, _msg(u"formatting...", u"正在格式化..."))

        def worker():
            try:
                result = _format_source(src, clang_format, style, width)
            except Exception as e:
                _log_error("format document", e)
                sublime.set_timeout(
                    lambda: _set_status(view, 
                        "ca_fmt", _msg(u"format failed", u"格式化失败")),
                    0)
                return
            sublime.set_timeout(
                lambda: self._apply(view, src, change_count, anchor_row,
                                    result[0], result[1]),
                0)

        threading.Thread(target=worker, daemon=True).start()

    def _apply(self, view, src, change_count, anchor_row,
               new_text, engine_name):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_fmt",
                                _msg(u"cancelled: buffer changed",
                                     u"已取消：缓冲区已更改"))
                return
            if new_text == src:
                _set_status(view, "ca_fmt", _msg(
                    u"no changes, already jiangly style",
                    u"无需修改，已是 jiangly 风格"))
                return
            view.run_command("ca_format_apply", {"text": new_text})
            last_row = view.rowcol(view.size())[0]
            pt = view.text_point(min(anchor_row, last_row), 0)
            view.sel().clear()
            view.sel().add(sublime.Region(pt, pt))
            view.show_at_center(pt)
            _set_status(view, 
                "ca_fmt", _msgf(u"formatted with jiangly style (%s)",
                                u"已按 jiangly 风格格式化（%s）", engine_name))
        except Exception as e:
            _log_error("format apply", e)


class CaFormatApplyCommand(sublime_plugin.TextCommand):
    def run(self, edit, text=None):
        if text is None:
            return
        view = self.view
        view.replace(edit, sublime.Region(0, view.size()), text)


def _range_line_bounds(view, region):
    """把选区扩展成完整行，返回 (start_row, end_row, start_pt, end_pt)。

    结束位置在行首时向前退一行，避免三击选中整行后把下一行也格式化。
    """
    start_row = view.rowcol(region.begin())[0]
    end_row = view.rowcol(region.end())[0]
    if region.end() > region.begin():
        end_col = view.rowcol(region.end())[1]
        if end_col == 0 and end_row > start_row:
            end_row -= 1
    start_pt = view.text_point(start_row, 0)
    end_pt = view.line(view.text_point(end_row, 0)).end()
    return start_row, end_row, start_pt, end_pt


class CaFormatSelectionCommand(sublime_plugin.TextCommand):
    """只格式化当前选区（或光标所在行）。

    优先请求 clangd 的 textDocument/rangeFormatting；clangd 未就绪时
    退回 clang-format --lines，再退回内置范围格式化器。选区外的文本
    不会被修改。
    """

    def run(self, edit, sync=False):
        view = self.view
        if not _is_cpp(view):
            _set_status(view, "ca_fmt", _msg(u"only C/C++ files are supported", u"仅支持 C/C++ 文件"))
            return
        selections = view.sel()
        if not selections:
            return
        region = selections[0]
        start_row, end_row, start_pt, end_pt = _range_line_bounds(view, region)
        src = view.substr(sublime.Region(0, view.size()))
        if not src.strip():
            return
        change_count = view.change_count()
        width = int(_s("indent_width", 4))
        clang_format = _find_clang_format()
        style = _s("clang_format_style", CLANG_FORMAT_STYLE_DEFAULT)
        fname = view.file_name()
        # 设置读取留在 UI 线程，工作线程只碰纯数据与客户端
        client = (_clangd_state["client"]
                  if _clangd_enabled() else None)

        if sync:
            result = self._compute(fname, src, start_pt, end_pt,
                                   start_row, end_row, clang_format,
                                   style, width, client)
            self._apply(view, src, change_count, start_pt, end_pt, *result)
            return

        _status_transient(
            view, _msg(u"formatting selection...", u"正在格式化选区..."))

        def worker():
            try:
                result = self._compute(
                    fname, src, start_pt, end_pt, start_row, end_row,
                    clang_format, style, width, client)
            except Exception as e:
                _log_error("format selection", e)
                sublime.set_timeout(
                    lambda: _set_status(view, 
                        "ca_fmt", _msg(u"format failed", u"格式化失败")), 0)
                return
            sublime.set_timeout(
                lambda: self._apply(view, src, change_count, start_pt,
                                    end_pt, *result), 0)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _compute(fname, src, start_pt, end_pt, start_row, end_row,
                 clang_format, style, width, client):
        """返回 (新文本, 引擎名)；clangd 不可用/失败时走本地格式化。"""
        if (fname and client is not None
                and client.is_ready() and len(src) <= _CLANGD_MAX_CHARS):
            edits = client.range_formatting(
                fname, src, start_pt, end_pt, timeout=2.5)
            if edits is not None:
                if not edits:
                    return src, u"clangd (no changes)"
                return (ca_clangd.apply_text_edits(src, edits),
                        u"clangd")
        return _format_range_source(
            src, clang_format, style, width,
            start_row + 1, end_row + 1, start_pt, end_pt)

    def _apply(self, view, src, change_count, start_pt, end_pt,
               new_text, engine_name):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_fmt", _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if new_text == src:
                _set_status(view, "ca_fmt",
                                _msg(u"no changes in selection", u"选区无需修改"))
                return
            delta = len(new_text) - len(src)
            view.run_command("ca_format_apply", {"text": new_text})
            size = view.size()
            new_start = min(max(start_pt, 0), size)
            new_end = min(max(end_pt + delta, new_start), size)
            view.sel().clear()
            view.sel().add(sublime.Region(new_start, new_end))
            view.show_at_center(new_start)
            _set_status(view, 
                "ca_fmt", _msgf(u"formatted selection with %s",
                                u"已用 %s 格式化选区", engine_name))
        except Exception as e:
            _log_error("format selection apply", e)


# ---------------------------------------------------------------------------
# F12 跳转定义
# ---------------------------------------------------------------------------

# ca_engine 的定义类型标签以英文为主，中文按 display_language 还原
_DEF_LABEL_ZH = {
    u"type definition": u"类型定义",
    u"macro definition": u"宏定义",
    u"type alias": u"类型别名",
    u"function definition": u"函数定义",
    u"variable definition": u"变量定义",
    u"namespace definition": u"命名空间定义",
    u"parameter definition": u"参数定义",
    u"member variable definition": u"成员变量定义",
    u"enumerator definition": u"枚举值定义",
}

# FastEngine 符号类型 -> F12 候选标签（渲染层按 display_language 翻译）
_FAST_DEF_LABEL = {
    "type": u"type definition",
    "enum": u"type definition",
    "alias": u"type alias",
    "template type": u"type alias",
    "macro": u"macro definition",
    "function": u"function definition",
    "method": u"function definition",
    "namespace": u"namespace definition",
    "parameter": u"parameter definition",
    "member variable": u"member variable definition",
    "enumerator": u"enumerator definition",
    "variable": u"variable definition",
    "symbol": u"symbol definition",
}


def _goto_label(label, extra):
    lang = _display_language()
    if lang == "en":
        return label
    zh = extra.get("label_zh") or _DEF_LABEL_ZH.get(label, label)
    if lang == "both":
        return u"%s / %s" % (label, zh)
    return zh


def _goto_detail(detail, extra):
    lang = _display_language()
    zh = extra.get("detail_zh")
    if not zh or lang == "en":
        return detail
    if lang == "both":
        return u"%s / %s" % (detail, zh)
    return zh


class CaGotoDefinitionCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        view = self.view
        window = view.window()
        if window is None:
            return
        try:
            word_region = view.word(view.sel()[0].end())
        except IndexError:
            return
        symbol = view.substr(word_region).strip()
        if not re.match(r"^[A-Za-z_]\w*$", symbol):
            _set_status(view, "ca_goto",
                            _msg(u"no valid identifier under the cursor",
                                 u"光标下没有有效的标识符"))
            return

        # 优先取整段文本（不超 800KB），便于在全文搜索定义
        size = view.size()
        if size > 800000:
            text = view.substr(sublime.Region(0, 800000))
        else:
            text = view.substr(sublime.Region(0, size))
        fname = view.file_name()
        cur_vid = view.id()

        # 收集其它已打开视图的文本
        all_views_text = []
        for v in window.views():
            if v.id() == cur_vid or not _is_cpp(v):
                continue
            vsize = v.size()
            if vsize > 800000:
                vtext = v.substr(sublime.Region(0, 800000))
            else:
                vtext = v.substr(sublime.Region(0, vsize))
            all_views_text.append((vtext, v.id(), v.file_name()))

        # include 搜索路径: 用户设置（项目头文件）+ 编译器系统头文件路径
        inc_paths = list(_s("include_paths", []))
        system_inc = _compiler_include_dirs(cached_only=True)
        if not system_inc:
            # 缓存还没预热好：后台补一次，本次 F12 先按已有路径查找
            _warm_include_dirs_async()

        # FastEngine 同文件定义优先（毫秒级、结构感知），随后再走原有
        # 高级查找（其它打开文件 / 本地头 / 标准库 fallback）。
        candidates_raw = []
        # libclang 精准定义（跨文件/标准库）：只在后台已加载且 TU 已缓存时
        # 使用，避免 F12 在 UI 线程冷解析。PCH 预热后通常 <5ms。
        if fname and _libclang_allowed() and \
                _s("libclang_goto", True):
            eng = _semantic_engine_if_ready()
            if eng is not None and not eng.is_busy():
                try:
                    lc_hits = eng.find_definitions(
                        text, word_region.end(), fname, _semantic_args(),
                        cache_key=("lint", cur_vid), allow_parse=False)
                except Exception as e:
                    _log_error("libclang goto definition", e)
                    lc_hits = []
                for hit in lc_hits:
                    hit_file = hit.get("file") or fname
                    same = os.path.normcase(hit_file) == \
                        os.path.normcase(fname)
                    src = "local" if same else "file"
                    extra = None if same else {"path": hit_file}
                    label = _FAST_DEF_LABEL.get(
                        hit.get("kind"), u"definition")
                    candidates_raw.append((
                        -2, src, hit["line"], hit["col"], label,
                        hit.get("preview") or hit.get("label") or symbol,
                        extra))
        if _s("enable_fast_engine", True):
            try:
                fast_hits = ca_fast.find_definitions(
                    text, symbol, word_region.end(),
                    cache_key=("goto", cur_vid),
                    version=view.change_count())
            except Exception as e:
                _log_error("fast goto definition", e)
                fast_hits = []
            for hit in fast_hits:
                label = _FAST_DEF_LABEL.get(
                    hit.get("kind"), u"variable definition")
                candidates_raw.append((
                    -1, "local", hit["line"], hit["col"], label,
                    hit.get("preview") or hit.get("label") or symbol, None))

        # 用高级查找函数（包含 std 库 fallback）
        candidates_raw.extend(ca_engine.goto_definition_advanced(
            symbol, text, view, inc_paths, all_views_text,
            system_include_paths=system_inc))

        # 转换为内部 candidate 格式
        candidates = []
        for prio, src, line, col, label, detail_or_preview, extra in candidates_raw:
            extra = extra or {}
            label = _goto_label(label, extra)
            detail_or_preview = _goto_detail(detail_or_preview, extra)
            if src in ("local", "open", "file"):
                # 真实文件位置
                if src == "open":
                    vid = (extra or {}).get("vid")
                    path = (extra or {}).get("path")
                elif src == "file":
                    path = (extra or {}).get("path")
                    vid = None
                else:  # local
                    vid = cur_vid
                    path = fname
                candidates.append((vid, path, line, col, label,
                                   detail_or_preview, src, prio))
            elif src == "system_header_path":
                # 实际存在的系统头文件路径
                path = (extra or {}).get("path")
                candidates.append((None, path, line, col, label,
                                   detail_or_preview, src, prio))
            else:  # std_symbol / std_header
                path = (extra or {}).get("path")
                candidates.append((None, path, line, col, label,
                                   detail_or_preview, src, prio))

        # 去重（同 file:line:col）
        dedup = set()
        uniq = []
        for c in candidates:
            key = (os.path.normcase(c[1]) if c[1] else c[0], c[2], c[3])
            if key in dedup:
                continue
            dedup.add(key)
            uniq.append(c)
        candidates = uniq

        if not candidates:
            window.run_command("goto_definition")
            _set_status(view, "ca_goto", _msgf(
                u"definition of '%s' not found "
                u"(local files and standard library)",
                u"未找到“%s”的定义（本文件与标准库）", symbol))
            return

        def jump(idx):
            vid, path, line, col, label, preview, src, _ = candidates[idx]
            # 0. 本文件内的定义（src=="local"）：直接在当前视图定位。
            #    未保存的缓冲区 fname=None、path 为空，走下面的 open_file
            #    分支会失效（光标不动却报"jumped to"）；这里用当前 view
            #    处理，已保存文件同样受益（无需重新打开文件）。
            if src == "local" and view.is_valid():
                pt = view.text_point(max(0, line - 1), max(0, col))
                view.sel().clear()
                view.sel().add(sublime.Region(pt, pt))
                view.show_at_center(pt)
                return
            # 1. 其它已打开视图
            if vid is not None and vid != cur_vid:
                tv = _view_by_id(vid)
                if tv is not None:
                    window.focus_view(tv)
                    pt = tv.text_point(line - 1, col)
                    tv.sel().clear()
                    tv.sel().add(sublime.Region(pt, pt))
                    tv.show_at_center(pt)
                return
            # 2. 文件路径（本地头或系统头） -> open_file
            if path:
                try:
                    window.open_file("%s:%d:%d" % (path, line, col + 1),
                                     sublime.ENCODED_POSITION)
                except Exception:
                    _set_status(view, "ca_goto",
                                    _msgf(u"cannot open '%s'",
                                          u"无法打开“%s”", path))
                return
            # 3. 标准库符号提示（无路径可打开）
            if src in ("std_symbol", "std_header"):
                # 标准库符号只给提示，没有可跳转的本地位置
                return

        if len(candidates) == 1:
            jump(0)
            c = candidates[0]
            src_label = {
                "local": _msg(u"This file", u"本文件"),
                "open": _msg(u"Open file", u"已打开文件"),
                "file": _msg(u"Local header", u"本地头文件"),
                "std_symbol": _msg(u"Standard library", u"标准库"),
                "std_header": _msg(u"System header", u"系统头文件"),
                "system_header_path": _msg(u"System header", u"系统头文件")
            }.get(c[6], c[6])
            _set_status(view, "ca_goto",
                            _msgf(u"jumped to '%s' (%s)",
                                  u"已跳转到“%s”（%s）", symbol, src_label))
            return

        shown = []
        for vid, path, line, col, label, preview, src, prio in candidates:
            src_label = {
                "local": _msg(u"This file", u"本文件"),
                "open": _msg(u"Open file", u"已打开文件"),
                "file": _msg(u"Local header", u"本地头文件"),
                "std_symbol": _msg(u"Standard library", u"标准库"),
                "std_header": _msg(u"System header", u"系统头文件"),
                "system_header_path": _msg(u"System header", u"系统头文件")
            }.get(src, src)
            if path:
                where = os.path.basename(path)
            else:
                where = u"<unsaved>"
            shown.append([u"%s · %s · %s:%d" % (label, src_label, where, line),
                          preview])

        def on_done(idx):
            if idx >= 0:
                jump(idx)

        window.show_quick_panel(shown, on_done, sublime.MONOSPACE_FONT)


# ---------------------------------------------------------------------------
# clangd 代码操作 / 重命名 / 查找引用
# ---------------------------------------------------------------------------

def _clangd_client_for(view, status_key):
    """取得已就绪的 clangd 客户端；不可用时在状态栏说明原因。"""
    if not _clangd_enabled():
        _set_status(view, status_key,
                        _msg(u"clangd engine is disabled", u"clangd 引擎未启用"))
        return None
    if not view.file_name():
        _set_status(view, status_key, _msg(
            u"save the file before using clangd features",
            u"请先保存文件再使用 clangd 功能"))
        return None
    client = _get_clangd_client(view)
    if client is None or not client.is_ready():
        _set_status(view, status_key,
                        _msg(u"clangd is not ready", u"clangd 尚未就绪"))
        return None
    return client


def _read_text_file(path):
    """读取 UTF-8 文本文件，保留 BOM 信息；无法解码时抛出异常。

    工作区编辑会写回文件，因此这里不做替换字符解码，避免破坏非
    UTF-8 源文件。引用预览会捕获异常并显示空行。
    """
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    return data.decode("utf-8"), "utf-8"


def _newline_style(text):
    if "\r\n" in text:
        return "\r\n"
    if "\r" in text:
        return "\r"
    return "\n"


def _find_open_view(path):
    """在所有窗口中查找已打开的视图；找不到返回 None。"""
    if not path:
        return None
    for window in sublime.windows():
        try:
            view = window.find_open_file(path)
        except Exception:
            view = None
        if view is not None:
            return view
    return None


def _on_clangd_apply_edit(params, respond):
    """clangd 读线程调用：把 workspace/applyEdit 排到 UI 线程执行。

    clangd 的 ``clangd.applyTweak`` 等命令通过这个反向请求落地编辑；
    必须回复 ``{"applied": bool}``，否则 executeCommand 会报错。
    """
    edit = params.get("edit") if isinstance(params, dict) else None
    if not isinstance(edit, dict):
        respond(False, "missing edit")
        return

    def apply():
        try:
            changed, edits, error = _apply_workspace_edit(
                None, edit, None)
            if error:
                respond(False, error)
                return
            respond(True)
            try:
                window = sublime.active_window()
                view = window.active_view() if window is not None else None
                if view is not None:
                    _set_status(view, 
                        "ca_action", u"applied clangd edit (%d file(s), "
                        u"%d edit(s))" % (changed, edits))
            except Exception as e:
                _log_error('apply', e)
        except Exception as e:
            _log_error("apply clangd edit", e)
            try:
                respond(False, "apply failed")
            except Exception as e:
                _log_error('apply', e)

    sublime.set_timeout(apply, 0)


def _apply_workspace_edit(view, edit, change_count):
    """应用 clangd 的 WorkspaceEdit。

    返回 ``(changed_files, edit_count, error)``。打开的文件整缓冲区替换
    （一次 undo），未打开的文件直接写回磁盘；包含文件创建/改名/删除的
    复杂重构暂不支持，会整体拒绝，避免只应用一半。所有目标先完成读取
    与编辑计算，再统一写回，避免解码失败时只改了一部分文件。
    """
    parsed = ca_clangd.parse_workspace_edit(edit)
    if parsed["resource_ops"]:
        return (0, 0, u"this action needs unsupported file operations")
    files = parsed["files"]
    if not files:
        return (0, 0, u"clangd returned no edits")
    if view is not None and change_count is not None:
        if not view.is_valid() or view.change_count() != change_count:
            return (0, 0, _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))

    pending_views = []
    pending_files = []
    for uri, edits in files:
        path = ca_clangd.uri_to_path(uri)
        if not path:
            continue
        target = _find_open_view(path)
        if target is not None:
            try:
                text = target.substr(sublime.Region(0, target.size()))
                new_text = ca_clangd.apply_text_edits(text, edits)
            except Exception as e:
                _log_error("workspace edit view", e)
                return (0, 0, u"could not apply clangd edits")
            if new_text != text:
                pending_views.append((target, new_text, len(edits)))
        else:
            try:
                text, encoding = _read_text_file(path)
                newline = _newline_style(text)
                normalized = text.replace("\r\n", "\n").replace("\r", "\n")
                new_text = ca_clangd.apply_text_edits(normalized, edits)
                if new_text == normalized:
                    continue
                if newline != "\n":
                    new_text = new_text.replace("\n", newline)
                data = new_text.encode(encoding)
            except Exception as e:
                _log_error("workspace edit file", e)
                return (0, 0, u"could not read or write %s"
                        % os.path.basename(path))
            pending_files.append((path, data, len(edits)))

    changed_files = 0
    edit_count = 0
    for target, new_text, count in pending_views:
        try:
            target.run_command("ca_format_apply", {"text": new_text})
            changed_files += 1
            edit_count += count
        except Exception as e:
            _log_error("workspace edit apply view", e)
    for path, data, count in pending_files:
        try:
            with open(path, "wb") as f:
                f.write(data)
            changed_files += 1
            edit_count += count
        except Exception as e:
            _log_error("workspace edit apply file", e)
    return (changed_files, edit_count, None)


def _apply_edit_status(view, edit, change_count, status_key, title):
    """应用 WorkspaceEdit 并写状态栏，供代码操作和重命名共用。"""
    changed, edits, error = _apply_workspace_edit(
        view, edit, change_count)
    if error:
        _set_status(view, status_key, error)
        return
    if changed == 0:
        _set_status(view, status_key,
                        _msgf(u"no changes from: %s", u"“%s”未产生修改", title))
        return
    _set_status(view, 
        status_key, _msgf(u"applied '%s' (%d file(s), %d edit(s))",
                          u"已应用“%s”（%d 个文件，%d 处修改）",
                          title, changed, edits))


def _location_start(loc):
    rng = loc.get("range") if isinstance(loc, dict) else None
    start = rng.get("start") if isinstance(rng, dict) else None
    if not isinstance(start, dict):
        return (0, 0)
    try:
        return (int(start.get("line", 0) or 0),
                int(start.get("character", 0) or 0))
    except Exception:
        return (0, 0)


def _location_preview(loc, cache):
    """取引用所在行的文本作为 quick panel 的第二行。"""
    path = ca_clangd.uri_to_path(loc.get("uri"))
    line0, _ = _location_start(loc)
    target = _find_open_view(path)
    if target is not None:
        try:
            pt = target.text_point(line0, 0)
            return target.substr(target.line(pt)).strip()[:160]
        except Exception as e:
            _log_error('_location_preview', e)
    if path not in cache:
        try:
            text, _ = _read_text_file(path)
            cache[path] = text.split("\n")
        except Exception:
            cache[path] = []
    lines = cache[path]
    if 0 <= line0 < len(lines):
        return lines[line0].strip()[:160]
    return ""


def _jump_to_location(window, loc):
    """在已打开视图或新标签页中跳到引用位置。"""
    if window is None:
        return
    path = ca_clangd.uri_to_path(loc.get("uri"))
    if not path:
        return
    line0, char0 = _location_start(loc)
    target = _find_open_view(path)
    if target is None:
        window.open_file("%s:%d:%d" % (path, line0 + 1, char0 + 1),
                         sublime.ENCODED_POSITION)
        return
    try:
        text = target.substr(sublime.Region(0, target.size()))
        point = ca_clangd.offset_from_position(
            text, {"line": line0, "character": char0})
        target_window = target.window()
        if target_window is not None:
            target_window.focus_view(target)
        target.sel().clear()
        target.sel().add(sublime.Region(point, point))
        target.show_at_center(point)
    except Exception as e:
        _log_error("jump to reference", e)


def _find_workspace_edit(value, depth=0):
    """在命令参数里递归查找 WorkspaceEdit（兼容 clangd.applyFix）。"""
    if depth > 4:
        return None
    if isinstance(value, dict):
        if "changes" in value or "documentChanges" in value:
            return value
        for item in value.values():
            found = _find_workspace_edit(item, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_workspace_edit(item, depth + 1)
            if found is not None:
                return found
    return None


class CaCodeActionsCommand(sublime_plugin.TextCommand):
    """列出光标/选区处的 clangd 代码操作并应用。"""

    def run(self, edit):
        view = self.view
        if not _is_cpp(view):
            _set_status(view, "ca_action",
                            _msg(u"only C/C++ files are supported", u"仅支持 C/C++ 文件"))
            return
        client = _clangd_client_for(view, "ca_action")
        if client is None:
            return
        selections = view.sel()
        if not selections:
            return
        region = selections[0]
        text = view.substr(sublime.Region(0, view.size()))
        if len(text) > _CLANGD_MAX_CHARS:
            _set_status(view, "ca_action", _msg(u"file is too large for clangd", u"文件过大，无法使用 clangd"))
            return
        fname = view.file_name()
        start, end = region.begin(), region.end()
        change_count = view.change_count()
        _status_transient(
            view, _msg(u"loading code actions...", u"正在加载代码操作..."))

        def worker():
            try:
                actions = client.code_actions(
                    fname, text, start, end, timeout=2.5)
            except Exception as e:
                _log_error("code actions", e)
                actions = None
            sublime.set_timeout(
                lambda: self._show(view, actions, change_count, client), 0)

        threading.Thread(target=worker, daemon=True).start()

    def _show(self, view, actions, change_count, client):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_action", _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if actions is None:
                _set_status(view, 
                    "ca_action", u"clangd did not return code actions")
                return
            if not actions:
                _set_status(view, 
                    "ca_action", _msg(u"no code actions at this position",
                                      u"此位置没有可用的代码操作"))
                return
            items = []
            for action in actions:
                note = action.get("kind") or ""
                if action.get("preferred"):
                    note = (note + u" · preferred").strip(u" ·")
                if action.get("disabled"):
                    note = u"unavailable: " + action["disabled"]
                items.append([action.get("title") or "", note])

            def on_done(idx):
                if idx >= 0:
                    self._execute(view, actions[idx], change_count, client)

            window = view.window()
            if window is not None:
                window.show_quick_panel(
                    items, on_done, sublime.MONOSPACE_FONT)
        except Exception as e:
            _log_error("show code actions", e)

    def _execute(self, view, action, change_count, client):
        if action.get("disabled"):
            _set_status(view, 
                "ca_action", u"unavailable: " + action["disabled"])
            return
        title = (action.get("title") or u"code action").splitlines()[0]
        edit = action.get("edit")
        if edit:
            _apply_edit_status(
                view, edit, change_count, "ca_action", title)
            return
        command = action.get("command")
        if command:
            self._run_command(view, command, change_count, title, client)
            return
        _status_transient(
            view, _msg(u"resolving code action...", u"正在解析代码操作..."))
        raw = action.get("action") or {}

        def worker():
            try:
                resolved = client.resolve_code_action(raw, timeout=2.5)
            except Exception as e:
                _log_error("resolve code action", e)
                resolved = None
            sublime.set_timeout(
                lambda: self._after_resolve(
                    view, resolved, title, change_count, client), 0)

        threading.Thread(target=worker, daemon=True).start()

    def _after_resolve(self, view, resolved, title, change_count, client):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_action", _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if not resolved:
                _set_status(view, 
                    "ca_action", u"clangd could not resolve this action")
                return
            edit = resolved.get("edit")
            if edit:
                _apply_edit_status(
                    view, edit, change_count, "ca_action", title)
                return
            command = resolved.get("command")
            if command:
                self._run_command(
                    view, command, change_count, title, client)
                return
            _set_status(view, "ca_action",
                            _msg(u"this action returned no edits",
                                 u"此操作未返回任何修改"))
        except Exception as e:
            _log_error("apply resolved code action", e)

    @staticmethod
    def _run_command(view, command, change_count, title, client):
        if not isinstance(command, dict):
            _set_status(view, "ca_action",
                            _msg(u"unsupported code action command",
                                 u"不支持的代码操作命令"))
            return
        name = command.get("command") or u""
        arguments = command.get("arguments") or []
        edit = _find_workspace_edit(arguments)
        if edit is not None:
            _apply_edit_status(
                view, edit, change_count, "ca_action", title)
            return
        if not name or client is None:
            _set_status(view, 
                "ca_action", _msgf(u"unsupported clangd command: %s",
                                   u"不支持的 clangd 命令：%s", name))
            return
        # clangd.applyTweak 等命令通过 workspace/executeCommand 执行，
        # 编辑由服务端反向请求 workspace/applyEdit 送回。
        _status_transient(
            view, _msgf(u"running %s...", u"正在执行 %s...", name))

        def worker():
            try:
                result, error = client.execute_command(
                    name, arguments, timeout=15.0)
            except Exception as e:
                _log_error("execute code action command", e)
                result, error = None, u"command failed"
            sublime.set_timeout(
                lambda: CaCodeActionsCommand._after_command(
                    view, result, error, title), 0)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _after_command(view, result, error, title):
        try:
            if not view.is_valid():
                return
            if error:
                _set_status(view, 
                    "ca_action", u"clangd command failed: %s" % error)
            elif result:
                _set_status(view, 
                    "ca_action", u"clangd command applied: %s" % title)
            else:
                _set_status(view, 
                    "ca_action", u"clangd command finished: %s" % title)
        except Exception as e:
            _log_error("code action command finished", e)


def _require_clangd_point(view, status_key):
    """clangd 命令前置检查：取 client -> 取 sel -> 取 point。

    返回 (client, point)；任一环节缺失返回 (None, None) 或 (client, None)。
    调用方在无 point 时直接 return（与原先 3 处逐行内联检查等价）。
    """
    client = _clangd_client_for(view, status_key)
    if client is None:
        return None, None
    selections = view.sel()
    if not selections:
        return client, None
    return client, selections[0].begin()


class CaRenameCommand(sublime_plugin.TextCommand):
    """用 clangd 做语义重命名（跨文件，含头文件）。"""

    def run(self, edit):
        view = self.view
        if not _is_cpp(view):
            _set_status(view, "ca_rename",
                            _msg(u"only C/C++ files are supported", u"仅支持 C/C++ 文件"))
            return
        client, point = _require_clangd_point(view, "ca_rename")
        if client is None or point is None:
            return
        word = view.substr(view.word(point)).strip()
        if not re.match(r"^[A-Za-z_]\w*$", word):
            _set_status(view, 
                "ca_rename", u"place the cursor on an identifier")
            return
        window = view.window()
        if window is None:
            return
        change_count = view.change_count()

        def on_done(new_name):
            new_name = (new_name or "").strip()
            if not new_name or new_name == word:
                return
            if not re.match(r"^[A-Za-z_]\w*$", new_name):
                _set_status(view, 
                    "ca_rename", u"invalid C++ identifier: %s" % new_name)
                return
            if view.change_count() != change_count:
                _set_status(view, 
                    "ca_rename", u"buffer changed; try rename again")
                return
            self._start(view, client, point, word, new_name, change_count)

        window.show_input_panel(
            u"Rename '%s' to:" % word, word, on_done, None, None)

    @staticmethod
    def _start(view, client, point, old_name, new_name, change_count):
        fname = view.file_name()
        text = view.substr(sublime.Region(0, view.size()))
        if len(text) > _CLANGD_MAX_CHARS:
            _set_status(view, "ca_rename", _msg(u"file is too large for clangd", u"文件过大，无法使用 clangd"))
            return
        _status_transient(view, _msg(u"renaming...", u"正在重命名..."))

        def worker():
            try:
                edit, error = client.rename(
                    fname, text, point, new_name, timeout=3.0)
            except Exception as e:
                _log_error("rename", e)
                edit, error = None, _msg(u"rename failed", u"重命名失败")
            sublime.set_timeout(
                lambda: CaRenameCommand._finish(
                    view, edit, error, old_name, new_name, change_count), 0)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _finish(view, edit, error, old_name, new_name, change_count):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_rename", _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if error:
                _set_status(view, 
                    "ca_rename", _msgf(u"rename failed: %s", u"重命名失败：%s",
                                       error))
                return
            if not edit:
                _set_status(view, "ca_rename",
                                _msg(u"clangd returned no edits",
                                     u"clangd 未返回任何修改"))
                return
            window = view.window()
            if window is None:
                return
            changed, edits, err = _apply_workspace_edit(
                view, edit, change_count)
            if err:
                _set_status(view, "ca_rename", err)
                return
            _set_status(view, 
                "ca_rename", _msgf(u"renamed '%s' to '%s' (%d file(s), %d edit(s))",
                                   u"已将“%s”重命名为“%s”（%d 个文件，%d 处修改）",
                                   old_name, new_name, changed, edits))
        except Exception as e:
            _log_error("rename apply", e)


class CaFindReferencesCommand(sublime_plugin.TextCommand):
    """用 clangd 查找符号引用，并在 quick panel 中选择跳转。"""

    def run(self, edit):
        view = self.view
        if not _is_cpp(view):
            _set_status(view, "ca_refs",
                            _msg(u"only C/C++ files are supported", u"仅支持 C/C++ 文件"))
            return
        client, point = _require_clangd_point(view, "ca_refs")
        if client is None or point is None:
            return
        text = view.substr(sublime.Region(0, view.size()))
        if len(text) > _CLANGD_MAX_CHARS:
            _set_status(view, "ca_refs", _msg(u"file is too large for clangd", u"文件过大，无法使用 clangd"))
            return
        fname = view.file_name()
        change_count = view.change_count()
        _status_transient(view, _msg(u"finding references...", u"正在查找引用..."))

        def worker():
            try:
                refs = client.references(
                    fname, text, point, include_declaration=True,
                    timeout=2.5)
            except Exception as e:
                _log_error("find references", e)
                refs = None
            sublime.set_timeout(
                lambda: self._show(view, refs, change_count), 0)

        threading.Thread(target=worker, daemon=True).start()

    def _show(self, view, refs, change_count):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, "ca_refs", _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if refs is None:
                _set_status(view, 
                    "ca_refs", _msg(u"clangd did not return references",
                                    u"clangd 未返回引用"))
                return
            # 去重：同一文件同一位置只显示一次
            seen = set()
            unique = []
            for loc in refs:
                key = (loc.get("uri"),
                       _location_start(loc))
                if key in seen:
                    continue
                seen.add(key)
                unique.append(loc)
            if not unique:
                _set_status(view, "ca_refs",
                                _msg(u"no references found", u"未找到引用"))
                return
            # 按文件分组：先按路径排序，再在每项前面标 [该文件第 n 个/共 m 个]，
            # quick panel 里同一文件的引用会连续出现，也保留了快速过滤。
            def sort_key(loc):
                path = ca_clangd.uri_to_path(loc.get("uri"))
                line0, char0 = _location_start(loc)
                return (path or loc.get("uri") or "", line0, char0)

            unique.sort(key=sort_key)
            shown = unique[:1000]
            counts = {}
            for loc in unique:
                file_key = ca_clangd.uri_to_path(loc.get("uri")) or \
                    loc.get("uri") or u""
                counts[file_key] = counts.get(file_key, 0) + 1
            cache = {}
            seen_in_file = {}
            items = []
            for loc in shown:
                path = ca_clangd.uri_to_path(loc.get("uri"))
                line0, char0 = _location_start(loc)
                where = os.path.basename(path) or loc.get("uri") or u"?"
                file_key = path or loc.get("uri") or u""
                seen_in_file[file_key] = seen_in_file.get(file_key, 0) + 1
                items.append([
                    u"[%d/%d] %s:%d:%d" % (
                        seen_in_file[file_key], counts.get(file_key, 0),
                        where, line0 + 1, char0 + 1),
                    _location_preview(loc, cache),
                ])

            def on_done(idx):
                if idx >= 0:
                    _jump_to_location(view.window(), shown[idx])

            window = view.window()
            if window is not None:
                window.show_quick_panel(
                    items, on_done, sublime.MONOSPACE_FONT)
            suffix = u"" if len(unique) <= len(shown) else \
                _msgf(u" (showing first %d)", u"（仅显示前 %d 条）", len(shown))
            _set_status(view, 
                "ca_refs", _msgf(u"%d reference(s)%s", u"共 %d 处引用%s",
                                 len(unique), suffix))
        except Exception as e:
            _log_error("show references", e)


def _template_root():
    return os.path.join(sublime.packages_path(), "User",
                        "CppAssistantTemplates")


def _template_pack_dir(pack_id):
    safe = ca_template_packs.safe_pack_id(pack_id)
    if not safe:
        return ""
    return os.path.join(_template_root(), safe)


def _template_pack_state(pack_id):
    path = _template_pack_dir(pack_id)
    if not os.path.isdir(path):
        return "not installed"
    if os.path.exists(os.path.join(path, ".disabled")):
        return "disabled"
    return "enabled"


def _snippet_cache_reload():
    try:
        ca_user_snippets.clear_cache()
    except Exception as e:
        _log_error("snippet cache reload", e)


def _install_pack_async(pack, on_done=None):
    """Install one catalog pack, bundled first and URL as a fallback.

    ``on_done(ok, message)`` is called on the UI thread.  Bundled packs are
    copied synchronously (a few KB); downloads run in a worker thread.
    """
    pack_id = ca_template_packs.safe_pack_id(pack.get("id") or "")
    if not pack_id:
        if on_done:
            on_done(False, "Template pack has an invalid id")
        return
    url = pack.get("url")
    bundled = bool(pack.get("bundled", not url))

    if bundled:
        try:
            count = ca_template_packs.install_pack(
                pack_id, _template_pack_dir(pack_id))
        except Exception as e:
            _log_error("install bundled template pack", e)
            count = 0
        if count:
            _snippet_cache_reload()
            if on_done:
                on_done(True, "Installed %s (%d snippets)"
                        % (pack.get("name") or pack_id, count))
            return
        if not url:
            if on_done:
                on_done(False, "Bundled template pack not found: %s"
                        % pack_id)
            return

    if not url:
        if on_done:
            on_done(False, "No download URL for pack: %s"
                    % (pack.get("name") or pack_id))
        return

    dest_dir = _template_pack_dir(pack_id)

    def work():
        tmp_dir = None
        try:
            import urllib.request
            import zipfile
            tmp_dir = tempfile.mkdtemp(prefix="ca_template_")
            zip_path = os.path.join(tmp_dir, pack_id + ".zip")
            with urllib.request.urlopen(url, timeout=30) as resp:
                with open(zip_path, "wb") as out:
                    shutil.copyfileobj(resp, out)
            extract_dir = os.path.join(tmp_dir, "unpacked")
            if not os.path.isdir(extract_dir):
                os.makedirs(extract_dir)
            with zipfile.ZipFile(zip_path, "r") as zf:
                root = os.path.abspath(extract_dir)
                for member in zf.namelist():
                    name = member.replace("\\", "/")
                    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                        raise Exception("Invalid zip path: %s" % member)
                    target = os.path.abspath(os.path.join(root, name))
                    if target != root and not target.startswith(root + os.sep):
                        raise Exception("Zip slip attempt detected: %s"
                                        % member)
                zf.extractall(extract_dir)
            # dest_dir 在首个片段落盘时才创建：压缩包里没有 .sublime-snippet
            # 而失败时，不能在 User/CppAssistantTemplates 下残留空目录
            #（否则 Manage Templates 会列出一个空的 "[enabled]" 包）。
            count = 0
            for dirpath, _, filenames in os.walk(extract_dir):
                for fname in filenames:
                    if not fname.endswith(".sublime-snippet"):
                        continue
                    if not os.path.isdir(dest_dir):
                        os.makedirs(dest_dir)
                    shutil.copyfile(os.path.join(dirpath, fname),
                                    os.path.join(dest_dir, fname))
                    count += 1
            if not count:
                raise Exception("Archive contains no .sublime-snippet files")
            disabled = os.path.join(dest_dir, ".disabled")
            if os.path.exists(disabled):
                os.remove(disabled)
            _snippet_cache_reload()
            sublime.set_timeout(
                lambda: on_done(True, "Installed %s (%d snippets)"
                                % (pack.get("name") or pack_id, count)), 0)
        except Exception as e:
            _log_error("template pack install", e)
            if on_done:
                sublime.set_timeout(
                    lambda e=e: on_done(False,
                                        "Failed to install template pack: %s"
                                        % str(e)), 0)
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    th = threading.Thread(target=work)
    th.daemon = True
    th.start()


class CaInstallTemplatePackCommand(sublime_plugin.WindowCommand):
    """Install a bundled or downloadable template pack from the catalog."""

    def run(self):
        packs = ca_template_packs.catalog_packs()
        if not packs:
            sublime.error_message("Template catalog not found")
            return

        items = []
        for p in packs:
            pid = str(p.get("id") or "")
            name = p.get("name") or pid
            desc = p.get("description") or ""
            state = _template_pack_state(pid)
            items.append([name, "[%s] %s" % (state, desc)])

        def on_done(idx):
            if idx < 0:
                return
            pack = packs[idx]

            def finished(ok, message):
                if ok:
                    _notify("[CppAssistant] " + message)
                else:
                    sublime.error_message(message)

            _install_pack_async(pack, finished)

        self.window.show_quick_panel(items, on_done)


class CaManageTemplatesCommand(sublime_plugin.WindowCommand):
    """Enable/disable installed packs, and install missing bundled packs."""

    def run(self):
        root = _template_root()
        catalog = {}
        for p in ca_template_packs.catalog_packs():
            pid = str(p.get("id") or "")
            if pid:
                catalog[pid] = p

        entries = []
        seen = set()
        if os.path.isdir(root):
            try:
                names = sorted(os.listdir(root))
            except OSError:
                names = []
            for name in names:
                path = os.path.join(root, name)
                if not os.path.isdir(path):
                    continue
                seen.add(name)
                pack = catalog.get(name) or {}
                enabled = not os.path.exists(os.path.join(path, ".disabled"))
                entries.append({
                    "id": name,
                    "name": pack.get("name") or name,
                    "desc": pack.get("description") or "",
                    "path": path,
                    "installed": True,
                    "enabled": enabled,
                })
        for pid, pack in catalog.items():
            if pid in seen:
                continue
            entries.append({
                "id": pid,
                "name": pack.get("name") or pid,
                "desc": pack.get("description") or "",
                "path": _template_pack_dir(pid),
                "installed": False,
                "enabled": False,
            })

        if not entries:
            _notify("No template packs available")
            return

        items = []
        for e in entries:
            if not e["installed"]:
                status = "[not installed]"
            elif e["enabled"]:
                status = "[enabled]"
            else:
                status = "[disabled]"
            items.append([status + " " + e["name"], e["desc"]])

        def on_done(idx):
            if idx < 0:
                return
            entry = entries[idx]
            if not entry["installed"]:
                pack = catalog.get(entry["id"]) or {"id": entry["id"]}

                def installed(ok, message):
                    if ok:
                        _notify("[CppAssistant] " + message)
                        self.run()
                    else:
                        sublime.error_message(message)

                _install_pack_async(pack, installed)
                return

            disabled_file = os.path.join(entry["path"], ".disabled")
            if entry["enabled"]:
                try:
                    with open(disabled_file, "w", encoding="utf-8") as f:
                        f.write("disabled")
                except Exception as e:
                    _log_error("disable template pack", e)
                    sublime.error_message("Failed to disable pack: %s" % e)
                    return
                _notify("Template pack disabled: %s"
                                       % entry["name"])
            else:
                try:
                    if os.path.exists(disabled_file):
                        os.remove(disabled_file)
                except Exception as e:
                    _log_error("enable template pack", e)
                    sublime.error_message("Failed to enable pack: %s" % e)
                    return
                _notify("Template pack enabled: %s"
                                       % entry["name"])
            _snippet_cache_reload()
            self.run()  # Refresh status list

        self.window.show_quick_panel(items, on_done)


def _safe_snippet_name(trigger):
    """Turn a user-supplied trigger into a safe snippet file name."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(trigger or ""))
    name = name.strip().strip(".")
    if len(name) > 80:
        name = name[:80].rstrip(". ")
    return name


def _valid_snippet_trigger(trigger):
    """Reject empty and path-like triggers ("../x", "a\\b").

    Path-like input would sanitize into a file name that no longer matches
    the tabTrigger written into the XML; such triggers must fail the
    "Invalid snippet trigger" guard instead of being silently sanitized.
    """
    trigger = str(trigger or "").strip()
    if not trigger or not _safe_snippet_name(trigger):
        return False
    return "/" not in trigger and "\\" not in trigger


def _user_snippets_dir():
    path = os.path.join(sublime.packages_path(), "User",
                        "CppAssistantSnippets")
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def _write_user_snippet(trigger, content, desc, scope=None):
    if not _valid_snippet_trigger(trigger):
        raise ValueError("Invalid snippet trigger")
    name = _safe_snippet_name(trigger)
    path = os.path.join(_user_snippets_dir(), name + ".sublime-snippet")
    ca_template_packs.write_snippet(
        path, trigger, content, desc or trigger,
        scope or "source.c++, source.c")
    return path


def _open_folder(path):
    if os.name == "nt":
        os.startfile(path)
        return
    if sublime.platform() == "osx":
        cmd = ["open", path]
    else:
        cmd = ["xdg-open", path]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception as e:
        _log_error("open folder", e)
        _notify("Could not open folder: %s" % path)


class CaCreateUserSnippetCommand(sublime_plugin.TextCommand):
    """Create a user snippet from the current selection."""

    def run(self, edit):
        view = self.view
        sel = view.sel()
        if not sel or sel[0].empty():
            _notify("Select code to create snippet")
            return
        snippet_content = view.substr(sel[0])
        window = view.window()
        if window is None:
            return

        def on_trigger(trigger):
            trigger = (trigger or "").strip()
            if not trigger:
                return
            if not _valid_snippet_trigger(trigger):
                sublime.error_message("Invalid snippet trigger: %s" % trigger)
                return

            def on_desc(desc):
                self._save_snippet(trigger, snippet_content, desc)

            window.show_input_panel("Snippet description:", "",
                                    on_desc, None, None)

        window.show_input_panel("Snippet trigger:", "", on_trigger, None, None)

    def _save_snippet(self, trigger, content, desc):
        try:
            name = _safe_snippet_name(trigger)
            path = os.path.join(_user_snippets_dir(),
                                name + ".sublime-snippet")
            if os.path.exists(path):
                if not sublime.ok_cancel_dialog(
                        "Snippet '%s' already exists. Overwrite?" % trigger):
                    return
            _write_user_snippet(trigger, content, desc)
            _snippet_cache_reload()
            _notify("User snippet created: %s" % trigger)
        except Exception as e:
            _log_error("create user snippet", e)
            sublime.error_message("Failed to create snippet: %s" % e)


class CaEditUserSnippetsCommand(sublime_plugin.WindowCommand):
    """Open the user snippets folder."""

    def run(self):
        try:
            _open_folder(_user_snippets_dir())
        except Exception as e:
            _log_error("edit user snippets", e)
            sublime.error_message("Failed to open snippets folder: %s" % e)


class CaImportSnippetsCommand(sublime_plugin.WindowCommand):
    """Import snippets from a JSON file.

    Accepted formats::

        [{"trigger": "us", "content": "...", "description": "..."}]

        {"snippets": [{"trigger": "us", "content": "..."}]}
    """

    def run(self):
        if not hasattr(sublime, "open_dialog"):
            sublime.error_message(
                "Import Snippets requires Sublime Text 4 build 4075 or newer")
            return
        sublime.open_dialog(
            self._on_file,
            [("JSON files", ["json"]), ("All files", ["*"])])

    def _on_file(self, paths):
        if not paths:
            return
        if isinstance(paths, (list, tuple)):
            if not paths:
                return
            paths = paths[0]
        self._import(paths)

    def _import(self, file_path):
        if not file_path:
            return
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data = data.get("snippets") or []
            if not isinstance(data, list):
                raise ValueError("JSON root must be a list or contain 'snippets'")
            count = 0
            skipped = 0
            for item in data:
                if not isinstance(item, dict):
                    skipped += 1
                    continue
                trigger = str(item.get("trigger") or "").strip()
                content = item.get("content")
                if not trigger or not content:
                    skipped += 1
                    continue
                desc = str(item.get("description") or trigger)
                scope = item.get("scope") or None
                try:
                    _write_user_snippet(trigger, content, desc, scope)
                    count += 1
                except Exception:
                    skipped += 1
            _snippet_cache_reload()
            message = "Imported %d snippets" % count
            if skipped:
                message += " (%d skipped)" % skipped
            _notify(message)
        except Exception as e:
            _log_error("import snippets", e)
            sublime.error_message("Failed to import snippets: %s" % e)


# ---------------------------------------------------------------------------
# 全角标点：一键修复（注释 / 字符串保持原样）
# ---------------------------------------------------------------------------

class CaFixFullwidthPunctuationCommand(sublime_plugin.TextCommand):
    """把代码区里的全角标点替换为半角。

    只处理注释与字符串之外的区域：``printf("答案：%d", x)`` 里的中文
    标点是用户想要的，不能动。有选区时只改选区。
    """

    def run(self, edit):
        view = self.view
        if not _is_cpp(view):
            _notify(
                "CppAssistant: full-width fix only works in C/C++ buffers")
            return
        selections = view.sel()
        region = selections[0] if selections and not selections[0].empty() \
            else None
        start = region.begin() if region is not None else 0
        end = region.end() if region is not None else view.size()
        text = view.substr(sublime.Region(start, end))
        fixes = ca_fixes.find_fullwidth(text)
        if not fixes:
            _notify(
                "CppAssistant: no full-width punctuation in code")
            return
        message = (u"Replace %d full-width character(s) with half-width?\n\n"
                   u"%s" % (len(fixes), ca_fixes.describe(fixes)))
        if not sublime.ok_cancel_dialog(message, u"Fix"):
            return
        for fix in reversed(fixes):
            point = start + fix.offset
            view.replace(edit, sublime.Region(point, point + 1), fix.new)
        _notify(
            "[CppAssistant] replaced %d full-width character(s)" % len(fixes))


# ---------------------------------------------------------------------------
# 模板 / 片段浏览与管理
# ---------------------------------------------------------------------------

def _all_cpp_snippets():
    """所有参与补全的 C/C++ 片段（用户片段 + 已安装模板包）。"""
    try:
        return ca_user_snippets.get_cpp_snippets(force_reload=True)
    except Exception as e:
        _log_error("snippet catalog", e)
        return []


def _snippet_preview_item(entry, max_lines=20):
    """Quick Panel 条目：标题行 + 前 N 行预览（Sublime 支持多行条目）。"""
    content = entry.get("insert") or u""
    lines = content.splitlines() or [u""]
    desc = entry.get("detail") or entry.get("annotation") or u""
    header = u"%s  ·  %s  ·  %d line(s)" % (
        entry.get("trigger") or u"?", desc, len(lines))
    item = [header]
    for line in lines[:max_lines]:
        item.append(u"    " + line.replace("\t", "    "))
    if len(lines) > max_lines:
        item.append(u"    ... %d more line(s)" % (len(lines) - max_lines))
    return item


class CaBrowseTemplatesCommand(sublime_plugin.WindowCommand):
    """浏览可用模板片段：Quick Panel 内联预览前 20 行，选中即插入。"""

    def run(self):
        entries = _all_cpp_snippets()
        if not entries:
            _notify(
                "CppAssistant: no snippets installed - run "
                "'Install Template Pack' first")
            return
        view = self.window.active_view()
        items = [_snippet_preview_item(e) for e in entries]

        def on_done(idx):
            if idx < 0:
                return
            if view is None or not view.is_valid():
                _notify("CppAssistant: no active view")
                return
            entry = entries[idx]
            view.run_command("insert_snippet",
                             {"contents": entry.get("insert") or u""})
            _notify("[CppAssistant] inserted %s"
                                   % (entry.get("trigger") or u"snippet"))

        self.window.show_quick_panel(items, on_done, sublime.MONOSPACE_FONT)


def _parse_snippet_file(path):
    """读取一个 .sublime-snippet，返回 trigger/content/desc 或 None。"""
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return None
    if root.tag != "snippet":
        return None
    trigger = (root.findtext("tabTrigger") or "").strip()
    content = root.findtext("content") or ""
    desc = (root.findtext("description") or "").strip() or trigger
    scope = (root.findtext("scope") or "").strip()
    if not trigger or not content:
        return None
    return {"trigger": trigger, "content": content, "desc": desc,
            "scope": scope, "path": path}


def _snippet_files():
    """用户片段目录 + 已安装模板包里的片段文件清单。"""
    roots = []
    try:
        roots.append(("user", _user_snippets_dir()))
    except Exception as e:
        _log_error("user snippet dir", e)
    pack_root = _template_root()
    if os.path.isdir(pack_root):
        try:
            for name in sorted(os.listdir(pack_root)):
                path = os.path.join(pack_root, name)
                if os.path.isdir(path):
                    roots.append((name, path))
        except OSError as e:
            _log_error("template pack roots", e)
    out = []
    for origin, directory in roots:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".sublime-snippet"):
                continue
            parsed = _parse_snippet_file(os.path.join(directory, name))
            if parsed is None:
                continue
            parsed["origin"] = origin
            out.append(parsed)
    return out


def _snippet_trash_dir():
    """删除的片段放这里，并改掉扩展名，避免仍被补全扫描到。"""
    path = os.path.join(sublime.packages_path(), "User",
                        "CppAssistantSnippetTrash")
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


class CaManageUserSnippetsCommand(sublime_plugin.WindowCommand):
    """管理片段文件：打开 / 重命名 trigger / 移入回收站。"""

    def run(self):
        entries = _snippet_files()
        if not entries:
            _notify("CppAssistant: no snippet files found")
            return
        items = []
        for entry in entries:
            origin = u"user" if entry["origin"] == "user" else entry["origin"]
            items.append([u"%s  ·  %s" % (entry["trigger"], entry["desc"]),
                          u"%s  (%s)" % (entry["path"], origin)])

        def on_done(idx):
            if idx < 0:
                return
            self._choose_action(entries[idx])

        self.window.show_quick_panel(items, on_done)

    def _choose_action(self, entry):
        actions = [u"Open snippet file", u"Rename trigger",
                   u"Move to trash (recoverable)"]

        def on_done(idx):
            if idx < 0:
                return
            if idx == 0:
                self.window.open_file(entry["path"])
            elif idx == 1:
                self._rename(entry)
            else:
                self._trash(entry)

        self.window.show_quick_panel(actions, on_done)

    def _rename(self, entry):
        def on_done(value):
            trigger = (value or "").strip()
            if not trigger or trigger == entry["trigger"]:
                return
            if not _valid_snippet_trigger(trigger):
                sublime.error_message("Invalid snippet trigger: %s" % trigger)
                return
            name = _safe_snippet_name(trigger) + ".sublime-snippet"
            directory = os.path.dirname(entry["path"])
            target = os.path.join(directory, name)
            # Windows 文件系统大小写不敏感：把 `us` 重命名成 `US` 时，
            # os.path.exists(target) 为真且指向的其实是同一个物理文件，
            # 而 abspath 字符串比较区分大小写会误判为"另一个文件"。
            # 用 normcase 比较规范化后的绝对路径来识别"同一个文件"。
            # 同一物理文件（含仅大小写不同）走原地覆盖，绝不删除。
            src_path = os.path.abspath(entry["path"])
            dst_path = os.path.abspath(target)
            same_file = \
                os.path.normcase(src_path) == os.path.normcase(dst_path)
            overwrite = False
            if os.path.exists(target) and not same_file:
                if not sublime.ok_cancel_dialog(
                        "Snippet '%s' already exists. Overwrite?" % trigger):
                    return
                overwrite = True
            try:
                if overwrite and os.path.exists(target):
                    os.remove(target)
                ca_template_packs.write_snippet(
                    target, trigger, entry["content"], entry["desc"],
                    entry.get("scope") or "source.c++, source.c")
                # 仅当确实换了文件才删旧文件；同一物理文件（大小写重命名）
                # 已被上面的 write_snippet 原地覆盖，再删会把内容抹掉。
                if not same_file:
                    os.remove(entry["path"])
                _snippet_cache_reload()
                _notify("Snippet renamed: %s -> %s"
                                       % (entry["trigger"], trigger))
            except Exception as e:
                _log_error("rename snippet", e)
                sublime.error_message("Failed to rename snippet: %s" % e)

        self.window.show_input_panel("New snippet trigger:",
                                     entry["trigger"], on_done, None, None)

    def _trash(self, entry):
        if not sublime.ok_cancel_dialog(
                "Move snippet '%s' to the recycle folder?" % entry["trigger"]):
            return
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            base = os.path.basename(entry["path"]).replace(
                ".sublime-snippet", "")
            target = os.path.join(
                _snippet_trash_dir(),
                "%s-%s.sublime-snippet.off" % (base, stamp))
            shutil.move(entry["path"], target)
            _snippet_cache_reload()
            _notify(
                "Snippet moved to %s" % os.path.dirname(target))
        except Exception as e:
            _log_error("trash snippet", e)
            sublime.error_message("Failed to move snippet: %s" % e)


# ---------------------------------------------------------------------------
# 设置校验
# ---------------------------------------------------------------------------

def _settings_problems():
    try:
        data = _settings().to_dict()
    except Exception as e:
        _log_error("read settings", e)
        return []
    try:
        return ca_config.validate(data)
    except Exception as e:
        _log_error("settings validation", e)
        return []


def _report_settings_problems():
    problems = _settings_problems()
    if not problems:
        return
    try:
        print("[CppAssistant] invalid settings:\n"
              + ca_config.report_text(problems))
    except Exception as e:
        _log_error('_report_settings_problems', e)
    _notify("[CppAssistant] %s" % ca_config.summary(problems))


class CaValidateSettingsCommand(sublime_plugin.ApplicationCommand):
    """检查设置值；非法值在 Sublime 里会被静默忽略，这里明确报出来。"""

    def run(self):
        problems = _settings_problems()
        if not problems:
            _notify("[CppAssistant] settings look valid")
            return
        report = ca_config.report_text(problems)
        try:
            print("[CppAssistant] invalid settings:\n" + report)
        except Exception as e:
            _log_error('run', e)
        window = sublime.active_window()
        if window is not None:
            try:
                panel = window.create_output_panel("cppassistant_settings")
                panel.run_command("append", {"characters": report + "\n"})
                window.run_command(
                    "show_panel", {"panel": "output.cppassistant_settings"})
            except Exception as e:
                _log_error("settings panel", e)
        _notify(
            "[CppAssistant] %d invalid setting(s) - see the output panel"
            % len(problems))


# ---------------------------------------------------------------------------
# clangd 调用层级（谁调用我 / 我调用谁）
# ---------------------------------------------------------------------------

class CaCallHierarchyCommand(sublime_plugin.TextCommand):
    """clangd 层级浏览基类：调用层级 / 类型层级共用同一套 quick panel 流程。

    子类只需改 ``STATUS_KEY``、``DIRECTIONS``、``PREPARE`` 与
    ``FETCH``，prepare/fetch 的具体请求方法由 ``_prepare`` / ``_fetch``
    决定。
    """

    STATUS_KEY = "ca_calls"
    PREPARE_LABEL = "hierarchy"
    NO_SYMBOL_MESSAGE = (u"no function at the cursor "
                         u"(or clangd is not ready)")
    # (标题, 说明模板, LSP 方法, 结果标题)
    DIRECTIONS = (
        (u"Incoming calls", u"functions that call %s",
         "callHierarchy/incomingCalls", u"incoming calls"),
        (u"Outgoing calls", u"functions called by %s",
         "callHierarchy/outgoingCalls", u"outgoing calls"),
    )

    def _prepare(self, client, fname, text, point):
        return client.prepare_call_hierarchy(fname, text, point, timeout=2.5)

    def _fetch(self, client, method, raw):
        return client.call_hierarchy(method, raw, timeout=3.0)

    def run(self, edit):
        view = self.view
        if not _is_cpp(view):
            _notify(_msg(
                "CppAssistant: only C/C++ files are supported",
                "CppAssistant：仅支持 C/C++ 文件"))
            return
        client, point = _require_clangd_point(view, self.STATUS_KEY)
        if client is None or point is None:
            return
        size = view.size()
        if size > _CLANGD_MAX_CHARS:
            _set_status(view, self.STATUS_KEY,
                            _msg(u"file is too large for clangd", u"文件过大，无法使用 clangd"))
            return
        fname = view.file_name()
        text = view.substr(sublime.Region(0, size))
        change_count = view.change_count()
        _status_transient(
            view, u"preparing %s..." % self.PREPARE_LABEL)

        def worker():
            try:
                items = self._prepare(client, fname, text, point)
            except Exception as e:
                _log_error("prepare " + self.PREPARE_LABEL, e)
                items = None
            sublime.set_timeout(
                lambda: self._choose(view, client, items, change_count), 0)

        threading.Thread(target=worker, daemon=True).start()

    def _choose(self, view, client, items, change_count):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, self.STATUS_KEY,
                                _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            if not items:
                _set_status(view, self.STATUS_KEY, self.NO_SYMBOL_MESSAGE)
                return
            item = items[0]
            label = item.get("name") or u"symbol"
            if item.get("detail"):
                label += u"  " + item["detail"]
            window = view.window()
            if window is None:
                return

            def on_done(idx):
                if idx < 0:
                    return
                direction = self.DIRECTIONS[idx]
                method = direction[2]
                _status_transient(
                    view, u"loading %s..." % direction[0].lower())

                def worker():
                    try:
                        calls = self._fetch(client, method, item["raw"])
                    except Exception as e:
                        _log_error(self.PREPARE_LABEL, e)
                        calls = []
                    sublime.set_timeout(
                        lambda: self._show_results(view, method, calls,
                                                   change_count), 0)

                threading.Thread(target=worker, daemon=True).start()

            window.show_quick_panel(
                [[d[0], d[1] % label] for d in self.DIRECTIONS], on_done)
        except Exception as e:
            _log_error(self.PREPARE_LABEL + " choose", e)

    def _show_results(self, view, method, results, change_count):
        try:
            if not view.is_valid():
                return
            if view.change_count() != change_count:
                _set_status(view, self.STATUS_KEY,
                                _msg(u"cancelled: buffer changed", u"已取消：缓冲区已更改"))
                return
            title = self.PREPARE_LABEL
            for direction in self.DIRECTIONS:
                if direction[2] == method:
                    title = direction[3]
                    break
            items = []
            locs = []
            for result in results:
                peer = self._peer_of(result)
                if not peer:
                    continue
                name = (peer.get("name") or u"?").strip()
                detail = (peer.get("detail") or "").strip()
                uri = peer.get("uri") or ""
                if not uri:
                    continue
                start = self._start_of(result, peer)
                loc = {"uri": uri, "range": {"start": start}}
                locs.append(loc)
                path = ca_clangd.uri_to_path(uri)
                where = os.path.basename(path) or uri
                try:
                    line = int(start.get("line", 0) or 0) + 1
                except Exception:
                    line = 1
                items.append([u"%s %s" % (name, detail),
                              u"%s:%d" % (where, line)])
            if not items:
                _set_status(view, self.STATUS_KEY, u"no %s" % title)
                return

            def on_done(idx):
                if idx >= 0:
                    _jump_to_location(view.window(), locs[idx])

            window = view.window()
            if window is not None:
                window.show_quick_panel(items, on_done)
            _set_status(view, self.STATUS_KEY, u"%d %s" % (len(items), title))
        except Exception as e:
            _log_error(self.PREPARE_LABEL + " results", e)

    def _peer_of(self, result):
        """层级结果里的"对端"条目：调用层级是 from/to，类型层级是裸 item。"""
        if not isinstance(result, dict):
            return None
        if result.get("name") and result.get("uri"):
            return result
        return result.get("from") or result.get("to") or None

    def _start_of(self, result, peer):
        """优先用调用点位置（fromRanges），否则用条目自身的选择区间。"""
        ranges = result.get("fromRanges") or []
        if ranges and isinstance(ranges[0], dict):
            start = ranges[0].get("start")
            if isinstance(start, dict):
                return start
        rng = peer.get("selectionRange") or peer.get("range") or {}
        start = rng.get("start") if isinstance(rng, dict) else None
        return start if isinstance(start, dict) else {}


class CaTypeHierarchyCommand(CaCallHierarchyCommand):
    """clangd 类型层级：基类（supertypes）与派生类（subtypes）。"""

    STATUS_KEY = "ca_types"
    PREPARE_LABEL = "type hierarchy"
    NO_SYMBOL_MESSAGE = (u"no class/struct at the cursor "
                         u"(or clangd is not ready)")
    DIRECTIONS = (
        (u"Supertypes", u"base classes of %s",
         "typeHierarchy/supertypes", u"supertypes"),
        (u"Subtypes", u"derived classes of %s",
         "typeHierarchy/subtypes", u"subtypes"),
    )

    def _prepare(self, client, fname, text, point):
        return client.prepare_type_hierarchy(fname, text, point, timeout=2.5)

    def _fetch(self, client, method, raw):
        return client.type_hierarchy(method, raw, timeout=3.0)


class CaDoctorCommand(sublime_plugin.WindowCommand):
    """环境自检（doctor）：一条命令把"为什么跑不起来 / 命令为什么灰显"的
    常见原因全查一遍，输出到独立只读视图，方便一键采集真机环境信息。

    参考 Algorithm Competition Assistant 的 cph_doctor 思路。只读取状态、
    不修改任何设置或文件。
    """

    OUTPUT_TITLE = "CppAssistant Doctor"

    def run(self):
        report = ca_doctor.collect()
        view = self.window.new_file()
        view.set_name(self.OUTPUT_TITLE)
        view.set_scratch(True)
        view.set_read_only(False)
        view.run_command("ca_doctor_insert", {"text": report})
        view.set_read_only(True)
        view.set_syntax_file("Packages/Text/Plain text.tmLanguage")

    def is_enabled(self):
        return True


class CaDoctorInsertCommand(sublime_plugin.TextCommand):
    """把 doctor 报告写入视图（run_command 编辑入口，UI 线程安全）。"""

    def run(self, edit, text=""):
        self.view.insert(edit, 0, text)
