# -*- coding: utf-8 -*-
"""设置项校验。

Sublime 对 ``.sublime-settings`` 只做 JSON 解析，非法值（``"c++2x"``、
``lint_timeout: 0``、``"lint_engine": "gcc"``）会被静默忽略，用户只会
觉得"设置没生效"。这里把常见的坑集中检查一遍，插件加载时和
``CppAssistant: Validate Settings`` 命令都会调用。

校验规则（类型、区间、可选值）不再在本文件硬编码，全部来自
``cppassistant_core/ca_settings_schema.SCHEMA`` —— 设置文件的声明、代码默认值与
校验规则因此只有一个事实来源。

纯函数实现，不依赖 sublime，方便单元测试。
"""

try:
    from . import ca_settings_schema
except ImportError:  # 非包内导入（独立脚本 / 工具）
    import ca_settings_schema  # type: ignore[no-redef]

# 兼容别名：历史代码可能直接引用这些名字，值统一取自 schema 的 choices。
CXX_STANDARDS = ca_settings_schema.choices("cxx_standard") or ()
LINT_ENGINES = ca_settings_schema.choices("lint_engine") or ()
DISPLAY_LANGUAGES = ca_settings_schema.choices("display_language") or ()
MENU_LANGUAGES = ca_settings_schema.choices("menu_language") or ()


def validate(data):
    """校验设置字典，返回问题列表 ``[{key, value, en, zh}]``。

    与 ``ca_settings_schema.validate`` 同签名；校验逻辑在 schema 一侧。
    """
    return ca_settings_schema.validate(data)


def summary(problems, limit=3):
    """一行摘要，用于状态栏。"""
    if not problems:
        return u""
    head = str(problems[0].get("en") or u"")
    if len(problems) > 1:
        head += u" (+%d more)" % (len(problems) - 1)
    return head


def report_text(problems):
    """控制台/输出面板用的多行文本。"""
    lines = []
    for p in problems:
        lines.append(u"%s = %r\n    en: %s\n    zh: %s"
                     % (p.get("key"), p.get("value"), p.get("en"),
                        p.get("zh")))
    return u"\n".join(lines)
