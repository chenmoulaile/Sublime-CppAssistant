# -*- coding: utf-8 -*-
"""CppAssistant 环境自检（doctor）。

一条命令把"为什么跑不起来 / 命令为什么灰显"的常见原因全查一遍，输出到
独立视图，方便一键采集真机环境信息。参考 Algorithm Competition
Assistant 的 cph_doctor 思路：每项检查独立、异常隔离、可读文本报告。

诊断项围绕"插件能否正常加载并注册命令"展开：
- Python 解释器 / ST 版本（plugin_host 3.3 已弃用，现役 3.14）
- 主插件是以 "<包名>.<模块>" 还是裸顶层模块加载（决定相对导入是否可用）
- 子模块是否全部导入成功
- 关键命令类是否真的可用
- 菜单汉化覆盖包是否生成（display_language=zh 时应生成）
- clangd / 编译器是否可用
- 已知的 Python 3.14 兼容性陷阱（json.loads 两参数形式等）
- 是否被 Package Control 忽略/禁用

本模块只做"读取 + 汇总"，不修改任何设置或文件。所有检查异常隔离：单项失败
只影响自身那一行，绝不会让整份报告生成不出来。
"""

import json
import os
import re
import shutil
import sys

try:
    import sublime
except ImportError:  # 允许在 Sublime 之外（单测）导入本模块
    sublime = None

try:
    import sublime_plugin
except ImportError:  # 单测环境无 sublime_plugin，降级为 None
    sublime_plugin = None

#: 逐项检查返回 (状态, 说明)。状态：OK / WARN / FAIL / INFO。
CHECKS = []


def check(name):
    """注册一个诊断项的装饰器。函数返回 (status, detail)。"""
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


def _safe(fn):
    """跑一个诊断项，把它抛的任何异常转成 FAIL 行，绝不向上传播。"""
    try:
        result = fn()
    except Exception as e:  # 诊断本身绝不能崩
        return ("FAIL", u"%s: %s" % (type(e).__name__, e))
    if (not isinstance(result, tuple)) or len(result) != 2:
        return ("INFO", u"%r" % (result,))
    return result


# --------------------------------------------------------------------------
# 工具：读设置（诊断里只读，绝不写）
# --------------------------------------------------------------------------

def _read_setting(key, default=None):
    """优先走 sublime 设置 API；不可用时直接读 User 设置文件。"""
    if sublime is not None and hasattr(sublime, "load_settings"):
        try:
            return sublime.load_settings(
                "CppAssistant.sublime-settings").get(key, default)
        except Exception:
            pass
    if sublime is not None and hasattr(sublime, "packages_path"):
        path = os.path.join(sublime.packages_path(), "User",
                            "CppAssistant.sublime-settings")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh).get(key, default)
        except Exception:
            return default
    return default


def _main_module():
    """返回主插件模块对象，找不到返回 None。"""
    return sys.modules.get("CppAssistant.CppAssistant")


# --------------------------------------------------------------------------
# 各诊断项
# --------------------------------------------------------------------------

@check(u"Python 解释器")
def _chk_python():
    ver = sys.version.split()[0]
    if sublime is not None and hasattr(sublime, "version"):
        host = u"ST %s" % sublime.version()
    else:
        host = u"ST 版本未知（非 Sublime 环境）"
    plat = (sublime.platform() if sublime is not None
            and hasattr(sublime, "platform") else os.name)
    return ("INFO", u"%s, Python %s, %s" % (host, ver, plat))


@check(u"插件版本")
def _chk_version():
    """报告当前实际加载的代码版本，并交叉核对 messages.json 最高版本键
    （Package Control 认定的包版本）。两者不一致说明跑的是开发版/松散包，
    Package Control 不会提示更新——这正是"本机看不到插件更新"的原因。"""
    main = _main_module()
    code_ver = getattr(main, "PLUGIN_VERSION", None) if main is not None else None
    pc_ver = None
    try:
        raw = None
        if sublime is not None and hasattr(sublime, "load_resource"):
            raw = sublime.load_resource("Packages/CppAssistant/messages.json")
        if raw:
            data = json.loads(raw)
            vers = [k for k in data
                    if k != "install" and re.match(r"^\d+(\.\d+)*$", k)]
            if vers:
                pc_ver = max(
                    vers, key=lambda v: tuple(int(x) for x in v.split(".")))
    except Exception:
        pc_ver = None
    if code_ver is None:
        return ("WARN", u"主模块无 PLUGIN_VERSION 常量（版本未知）")
    if pc_ver and pc_ver != code_ver:
        return ("INFO", u"代码版本 %s；messages.json 最高版本 %s —— 不一致，"
                       u"通常是开发版/松散包，Package Control 不会提示更新"
                       % (code_ver, pc_ver))
    if pc_ver:
        return ("INFO", u"当前版本 %s（与 messages.json 一致）" % code_ver)
    return ("INFO", u"当前版本 %s（未读到 messages.json）" % code_ver)


@check(u"主插件加载方式")
def _chk_main_module():
    """相对导入 `from .cppassistant_core import ...` 只有在主插件作为
    "<包名>.<模块>" 加载时才可用。若被当成裸顶层模块，这里会 FAIL。"""
    main = _main_module()
    if main is None:
        return ("FAIL", u"未找到 CppAssistant.CppAssistant 模块，插件没加载成功")
    name = getattr(main, "__name__", None)
    pkg = getattr(main, "__package__", None)
    if name == "CppAssistant.CppAssistant" and pkg == "CppAssistant":
        f = (getattr(main, "__file__", u"") or u"").replace(u"\\", u"/")
        if not f.endswith("CppAssistant.py"):
            return ("FAIL", u"模块 CppAssistant.CppAssistant 被解析到了 %s —— "
                            u"子包目录名与主文件 CppAssistant.py 撞名（Windows/"
                            u"macOS 大小写不敏感），所有命令都不会注册（菜单灰显）。"
                            u"请把子包目录改名（如 cppassistant_core）。" % f)
        return ("OK", u'作为 "CppAssistant.CppAssistant" 加载，相对导入可用')
    return ("FAIL", u'模块名=%r 包名=%r —— 未以 "<包名>.<模块>" 形式加载，'
                    u"相对导入会失败，命令无法注册" % (name, pkg))


@check(u"包根初始化器 (__init__)")
def _chk_root_init():
    """控制台里若只 reload 了 CppAssistant.CppAssistant 而没有
    CppAssistant.__init__，说明包根初始化器没跑（对比 ACA 会 reload
    __init__ + 各子模块）。"""
    init = (sys.modules.get("CppAssistant.__init__")
            or sys.modules.get("CppAssistant"))
    if init is None:
        return ("FAIL", u"包根 CppAssistant 未出现在 sys.modules")
    path = getattr(init, "__file__", None)
    if not path:
        return ("WARN", u"包根是命名空间包（zip 里缺 __init__.py）—— "
                        u"Sublime 可能跳过了包初始化")
    return ("INFO", u"包根已加载: %s" % os.path.basename(path))


@check(u"子模块导入")
def _chk_submodules():
    # 扫描子包目录而不是硬编码清单：新增/删除子模块时检查项自动跟随。
    names = []
    try:
        import CppAssistant.cppassistant_core as _sub
        sub_dir = os.path.dirname(getattr(_sub, "__file__", ""))
        if sub_dir and os.path.isdir(sub_dir):
            names = sorted(fn[:-3] for fn in os.listdir(sub_dir)
                           if fn.endswith(".py") and fn != "__init__.py")
    except Exception:
        names = []
    if not names:
        return ("WARN", u"无法枚举子包目录，跳过子模块检查")
    missing = [n for n in names
               if "CppAssistant.cppassistant_core.%s" % n not in sys.modules]
    if not missing:
        return ("OK", u"%d 个子模块全部已导入" % len(names))
    return ("FAIL", u"未导入: %s" % ", ".join(missing))


@check(u"命令可用性")
def _chk_commands():
    """命令灰显的直接原因：命令类存在但没被 sublime_plugin 注册进运行时
    注册表。这里同时查两层：(1) 类是否在主模块中定义；(2) 命令是否已进入
    sublime_plugin 的注册表（能被 Sublime 找到才不会灰显）。"""
    main = _main_module()
    if main is None:
        return ("FAIL", u"主模块未加载，无法检查命令")
    required = {
        "CaValidateSettingsCommand": "ca_validate_settings",
        "CaTogglePhantomsCommand": "ca_toggle_phantoms",
        "CaShowEngineStatusCommand": "ca_show_engine_status",
        "CaFormatDocumentCommand": "ca_format_document",
        "CaGotoDefinitionCommand": "ca_goto_definition",
        "CaSetCompletionEngineCommand": "ca_set_completion_engine",
    }
    missing = [c for c in required if not hasattr(main, c)]
    if missing:
        return ("FAIL", u"缺少命令类: %s" % ", ".join(missing))
    # 第二层：查 sublime_plugin 运行时注册表（不同 ST 版本内部结构不同，
    # 能查到就给结论，查不到就退回到"类已定义"这一层）。
    registry_names = _registered_command_names()
    if registry_names is None:
        # 拿不到运行时注册表时不能报 OK：这正是「命令灰显」最关键的判据，
        # 报 INFO 如实说明「只验证了类存在、未验证已注册」。
        return ("INFO", u"%d 个关键命令类已定义；运行时注册表此环境不可查，未验证是否已注册"
                        % len(required))
    not_registered = [cmd for cmd in required.values()
                      if cmd not in registry_names]
    if not not_registered:
        return ("OK", u"%d 个关键命令均已注册进运行时（不会灰显）"
                      % len(required))
    return ("FAIL", u"命令类已定义但未注册进运行时（这就是灰显的原因）: %s"
                    % ", ".join(sorted(not_registered)))


def _registered_command_names():
    """尽力从 sublime_plugin 内部拿到已注册命令名集合；拿不到返回 None。

    Sublime 的命令注册表内部字段名随版本变化，这里多试几种常见结构，
    全部失败就返回 None（诊断降级，不报错）。
    """
    if sublime_plugin is None:
        return None
    candidates = []
    for attr in ("_command_registry", "CommandRegistry", "_registry"):
        obj = getattr(sublime_plugin, attr, None)
        if obj is not None:
            candidates.append(obj)
    # 常见形态：sublime_plugin.commands 是 {name: class} 或 {kind: {name: cls}}
    for container in candidates:
        names = set()
        try:
            items = container.items() if hasattr(container, "items") else []
            for key, value in items:
                if isinstance(value, dict):
                    names |= set(value.keys())
                else:
                    names.add(key)
        except Exception:
            continue
        if names:
            return names
    return None


@check(u"菜单汉化覆盖包")
def _chk_overlay():
    """display_language=zh 时插件会生成 CppAssistantLocalization 覆盖包；
    它不存在说明 apply_menu_language 没成功跑完（plugin_loaded 链断了）。"""
    if sublime is None or not hasattr(sublime, "packages_path"):
        return ("INFO", u"非 Sublime 环境，跳过")
    try:
        from . import ca_menu_language
        root = ca_menu_language.overlay_root()
    except Exception as e:
        return ("FAIL", u"无法定位覆盖包: %s" % e)
    if root and os.path.isdir(root):
        return ("OK", u"覆盖包已生成: %s" % root)
    lang = _read_setting("display_language")
    if lang == "zh":
        return ("WARN", u"设置 display_language=zh 但覆盖包未生成 —— "
                        u"plugin_loaded 的菜单初始化链未跑完")
    return ("INFO", u"覆盖包未生成（display_language=%r，非 zh 时属正常）"
                    % (lang,))


@check(u"clangd 引擎")
def _chk_clangd():
    if sublime is None:
        return ("INFO", u"非 Sublime 环境，跳过")
    try:
        from . import ca_clangd
        binary = ca_clangd.find_clangd(_read_setting("clangd_binary") or None)
    except Exception as e:
        return ("FAIL", u"探测 clangd 出错: %s" % e)
    if binary:
        return ("OK", u"clangd: %s" % binary)
    return ("WARN", u"未找到 clangd,语义补全回退内置数据库（零配置可用）")


@check(u"编译器")
def _chk_compiler():
    main = _main_module()
    if (main is not None and hasattr(main, "find_compiler")
            and sublime is not None):
        try:
            path = main.find_compiler()
        except Exception as e:
            return ("WARN", u"find_compiler 出错: %s" % e)
        if path:
            return ("OK", u"编译器: %s" % path)
        return ("WARN", u"未找到 g++/clang++,编译器诊断不可用（内置检查仍可用）")
    w = shutil.which("g++") or shutil.which("clang++")
    return ("INFO", u"%s" % (w or u"PATH 中无 g++/clang++"))




@check(u"clangd 可运行性")
def _chk_clangd_run():
    """clangd 在 PATH 上不等于能跑：真正拉起 --version 探一次。"""
    try:
        from . import ca_clangd
        binary = ca_clangd.find_clangd(_read_setting("clangd_binary") or None)
    except Exception as e:
        return ("WARN", u"探测 clangd 出错: %s" % e)
    if not binary:
        return ("INFO", u"未找到 clangd，跳过")
    try:
        import subprocess
        p = subprocess.Popen([binary, "--version"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        try:
            out, _ = p.communicate(timeout=8)
        except Exception:
            p.kill()
            p.communicate()
            return ("WARN", u"clangd --version 超时")
        lines = (out or b"").decode("utf-8", "replace").splitlines()
        first = lines[0].strip() if lines else u""
        if p.returncode == 0:
            return ("OK", u"%s" % first)
        return ("WARN", u"clangd --version 退出码 %d: %s"
                        % (p.returncode, first[:120]))
    except Exception as e:
        return ("WARN", u"clangd 启动失败: %s" % e)


@check(u"compile_commands.json")
def _chk_cdb():
    """clangd 的编译数据库是否可读（没有也能用 fallbackFlags）。"""
    roots = []
    wd = str(_read_setting("clangd_working_dir", "") or "")
    if wd:
        roots.append(wd)
    if sublime is not None:
        try:
            win = sublime.active_window() if hasattr(sublime, "active_window") else None
            view = win.active_view() if win is not None else None
            fname = view.file_name() if view is not None else None
            if fname:
                roots.append(os.path.dirname(fname))
        except Exception:
            pass
    try:
        roots.append(os.getcwd())
    except Exception:
        pass
    found = None
    for root in roots:
        p = os.path.join(root, "compile_commands.json")
        if os.path.isfile(p):
            found = p
            break
    if not found:
        return ("INFO", u"未找到 compile_commands.json（clangd 用 fallbackFlags，属正常）")
    try:
        with open(found, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            return ("WARN", u"%s 不是 JSON 数组" % found)
        return ("OK", u"%s（%d 条）" % (found, len(data)))
    except Exception as e:
        return ("WARN", u"%s 解析失败: %s" % (found, e))


@check(u"用户设置文件")
def _chk_user_settings():
    """用户覆盖设置文件是否仍是合法 JSON（写坏会被 Sublime 整体忽略）。"""
    if sublime is None or not hasattr(sublime, "packages_path"):
        return ("INFO", u"非 Sublime 环境，跳过")
    path = os.path.join(sublime.packages_path(), "User",
                        "CppAssistant.sublime-settings")
    if not os.path.isfile(path):
        return ("OK", u"无用户覆盖设置（使用默认值）")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except Exception as e:
        return ("WARN", u"读取失败: %s" % e)
    data = _loads_lenient(raw)
    if data is None:
        return ("WARN", u"JSON 无法解析（括号/逗号错误？Sublime 会忽略整个文件）")
    return ("OK", u"可解析（%d 项）" % len(data))


@check(u"PCH 缓存目录")
def _chk_pch_dir():
    """bits/stdc++.h 预编译头缓存目录是否可写（不可写只是失去加速）。"""
    try:
        import tempfile
        root = os.path.join(tempfile.gettempdir(), "CppAssistantPCH")
        target = root if os.path.isdir(root) else tempfile.gettempdir()
        if os.access(target, os.W_OK):
            return ("OK", u"%s 可写" % target)
        return ("WARN", u"%s 不可写，PCH 加速不可用" % target)
    except Exception as e:
        return ("WARN", u"检查失败: %s" % e)


@check(u"clang-format")
def _chk_clang_format():
    """clang-format 是否可用（没有时用内置回退格式化器）。"""
    custom = str(_read_setting("clang_format_path", "") or "")
    if custom and not os.path.isfile(custom):
        return ("WARN", u"clang_format_path 指定了不存在的路径: %s" % custom)
    path = custom if (custom and os.path.isfile(custom)) else (shutil.which("clang-format") or "")
    if path:
        return ("OK", u"clang-format: %s" % path)
    return ("INFO", u"未找到 clang-format（使用内置回退格式化器）")


@check(u"Python 3.14 兼容性")
def _chk_py314():
    """扫描已知会在 3.14 直接抛异常的用法。json.loads(content, "utf-8")
    这种两参数形式在 3.14 必然 TypeError（ChineseLocalizations 就踩了这个坑）。"""
    bad = []
    targets = []
    main = _main_module()
    if main is not None and getattr(main, "__file__", None):
        targets.append(main.__file__)
    try:
        import CppAssistant.cppassistant_core as _sub
        sub_dir = os.path.dirname(getattr(_sub, "__file__", ""))
        if sub_dir and os.path.isdir(sub_dir):
            for fn in sorted(os.listdir(sub_dir)):
                if fn.endswith(".py"):
                    targets.append(os.path.join(sub_dir, fn))
    except Exception:
        pass
    pat = re.compile(r'json\.loads\s*\([^)]*,')
    for path in targets:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    if pat.search(_strip_noncode(line)):
                        bad.append(u"%s:%d" % (os.path.basename(path), lineno))
        except Exception:
            continue
    if bad:
        return ("FAIL", u"发现 json.loads 两参数用法（3.14 会 TypeError）: %s"
                        % ", ".join(bad))
    return ("OK", u"未发现已知的 3.14 破坏性用法（json.loads 两参数等）")


def _strip_noncode(line):
    """去掉一行里的注释和字符串字面量，避免把 docstring/注释里的示例文本
    误判成真实代码（否则 doctor 会把自己的说明文字当成问题报出来）。"""
    out = []
    i = 0
    n = len(line)
    quote = None
    while i < n:
        ch = line[i]
        if quote is None:
            if ch == "#":  # 行注释：后面全忽略
                break
            if ch in ("'", '"'):
                # 三引号（docstring/多行字符串）按单引号处理，跳到配对
                if line[i:i + 3] in ('"""', "'''"):
                    quote = line[i:i + 3]
                    i += 3
                    continue
                quote = ch
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            if line[i:i + len(quote)] == quote:
                quote = None
                i += len(quote)
                out.append(u'""')  # 用空串占位，保持 token 边界
                continue
            i += 1
    return u"".join(out)


@check(u"Package Control 忽略/禁用")
def _chk_pkgcontrol():
    """若本插件被加进 auto_upgrade_ignore / 禁用列表，升级与加载都会受影响。"""
    if sublime is None or not hasattr(sublime, "packages_path"):
        return ("INFO", u"非 Sublime 环境,跳过")
    pc = os.path.join(sublime.packages_path(), "User",
                      "Package Control.sublime-settings")
    if not os.path.isfile(pc):
        return ("INFO", u"未找到 Package Control 设置")
    try:
        with open(pc, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except Exception as e:
        return ("WARN", u"无法读取 Package Control 设置: %s" % e)
    data = _loads_lenient(raw)
    if data is None:
        return ("WARN", u"Package Control 设置无法解析（可能含 // 注释或尾逗号）")
    ignored = data.get("auto_upgrade_ignore") or []
    disabled = (data.get("disabled_packages")
                or data.get("uninstalled_packages") or [])
    if "CppAssistant" in ignored or "CppAssistant" in disabled:
        return ("WARN", u"CppAssistant 在忽略/禁用列表里: ignore=%r disabled=%r"
                        u"（会阻止自动升级，需手动安装测试包）"
                        % (ignored, disabled))
    return ("OK", u"未被忽略/禁用")


def _loads_lenient(text):
    """解析可能含 // 注释 / 尾逗号的 JSON（Sublime 自己容忍这些，严格
    json.loads 不容忍）。解析失败返回 None，绝不抛异常。"""
    for candidate in (text, _strip_json_comments(text)):
        for stripped in (candidate, _strip_trailing_commas(candidate)):
            try:
                return json.loads(stripped)
            except Exception:
                continue
    return None


def _strip_json_comments(text):
    """粗略去掉 // 行注释与 /* */ 块注释（仅在字符串外）。"""
    out = []
    i = 0
    n = len(text)
    in_str = False
    quote = ""
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                in_str = False
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = True
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return u"".join(out)


def _strip_trailing_commas(text):
    """去掉 ] / } 前的尾逗号（宽松 JSON 常见写法）。"""
    return re.sub(r",(\s*[\]}])", r"\1", text)


# --------------------------------------------------------------------------
# 报告生成
# --------------------------------------------------------------------------

_FIX_HINTS = {
    "FAIL": u"把本报告贴到 issue 里；上方详情给出了失败的具体原因。",
    "WARN": u"通常是环境缺项（未安装或不在 PATH）；如不影响当前用法可忽略。",
}
_HINT_BY_NAME = {
    u"clangd 引擎": u"安装 clangd 并加入 PATH，或在设置里填 clangd_binary 的完整路径；不需要语义引擎时保持 completion_engine=builtin。",
    u"编译器": u"安装 g++ / clang++ 并加入 PATH，或在设置里填 compiler_path；也可用 lint_engine=clangd。",
    u"菜单汉化覆盖包": u"运行命令 CppAssistant: Toggle Menu Language 或切换一次 display_language，触发菜单覆盖包重建。",
    u"Package Control 忽略/禁用": u"在 Preferences.sublime-settings 的 ignored_packages 与 Package Control 的 auto_upgrade_ignore 中移除 CppAssistant，否则命令会被禁用/灰显。",
    u"命令可用性": u"确认 Preferences.sublime-settings 的 ignored_packages 不含 CppAssistant，并重启 Sublime。",
    u"clangd 可运行性": u"确认 clangd 可执行且架构匹配；可用设置 clangd_binary 指定完整路径。",
    u"compile_commands.json": u"修正该 JSON 的语法错误，或删掉它让 clangd 改用 fallbackFlags。",
    u"用户设置文件": u"修正 Packages/User/CppAssistant.sublime-settings 的 JSON 语法（可用 CppAssistant: Validate Settings 定位）。",
    u"PCH 缓存目录": u"检查系统临时目录的权限或磁盘空间。",
    u"clang-format": u"安装 clang-format 或设置 clang_format_path；不装也能用内置格式化。",
}

_STATUS_ORDER = {"FAIL": 0, "WARN": 1, "OK": 2, "INFO": 3}
_STATUS_TAG = {"FAIL": u"[失败]", "WARN": u"[警告]",
               "OK": u"[正常]", "INFO": u"[信息]"}


def collect():
    """跑全部诊断项，返回可读的多行报告文本（可直接写入视图）。"""
    results = []
    for name, fn in CHECKS:
        status, detail = _safe(fn)
        results.append((name, status, detail))
    # FAIL/WARN 优先，方便一眼看到根因
    results.sort(key=lambda r: _STATUS_ORDER.get(r[1], 9))

    n_fail = sum(1 for r in results if r[1] == "FAIL")
    n_warn = sum(1 for r in results if r[1] == "WARN")

    lines = []
    lines.append(u"CppAssistant 环境自检 (doctor)")
    lines.append(u"================================")
    lines.append(u"")
    lines.append(u"摘要：%d 项检查，%d 失败，%d 警告"
                 % (len(results), n_fail, n_warn))
    if n_fail == 0 and n_warn == 0:
        lines.append(u"未发现明显问题。")
    lines.append(u"")
    for name, status, detail in results:
        lines.append(u"%s %s" % (_STATUS_TAG.get(status, u"[?]"), name))
        text = detail if isinstance(detail, str) else u"%s" % (detail,)
        for dl in text.splitlines():
            lines.append(u"    %s" % dl)
        hint = _FIX_HINTS.get(status, u"") if status in ("FAIL", "WARN") else u""
        specific = _HINT_BY_NAME.get(name)
        if status in ("FAIL", "WARN") and specific:
            lines.append(u"    建议：%s" % specific)
        elif hint:
            lines.append(u"    建议：%s" % hint)
        lines.append(u"")
    lines.append(u"--------------------------------")
    return u"\n".join(lines)
