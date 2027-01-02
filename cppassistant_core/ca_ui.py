# -*- coding: utf-8 -*-
"""CppAssistant 美术设计系统（WP2）。

诊断视觉、状态栏分段、popup / phantom 样式与诊断文本格式的**单一来源**。
任何其它模块都不得再自己拼 HTML、状态栏文案或诊断文本。

纯标准库、Python 3.3 语法（禁 f-string / 变量注解 / async / walrus）。
"""

# ---------------------------------------------------------------------------
# 诊断 scope（自有命名空间 region.cppassistant.*）
# ---------------------------------------------------------------------------

SCOPE_ERROR = "region.cppassistant.error"
SCOPE_ERROR_PROVISIONAL = "region.cppassistant.error.provisional"
SCOPE_WARNING = "region.cppassistant.warning"
SCOPE_WARNING_PROVISIONAL = "region.cppassistant.warning.provisional"
SCOPE_STALE_SUFFIX = ".stale"


def scope_for(is_error, provisional=False, stale=False):
    """返回一条诊断应使用的 scope。

    provisional=True 表示「即时猜测级」（tier == "basic"），必须与编译器
    确认级在视觉上区分开；stale=True 追加 SCOPE_STALE_SUFFIX。
    """
    if is_error:
        base = SCOPE_ERROR_PROVISIONAL if provisional else SCOPE_ERROR
    else:
        base = (SCOPE_WARNING_PROVISIONAL if provisional
                else SCOPE_WARNING)
    if stale:
        base += SCOPE_STALE_SUFFIX
    return base


# ---------------------------------------------------------------------------
# 状态栏
# ---------------------------------------------------------------------------

STATUS_KEY = "cppassistant"   # 唯一状态栏 key
STATUS_TTL_MS = 4000          # 中间态（formatting... 等）自动擦除

_SEP = u"\u2502"              # │
_ICON_ERROR = u"\u2716"       # ✖
_ICON_WARN = u"\u26a0"        # ⚠


def status_segments(engine=None, counts=None, hint=None, note=None):
    """把状态栏拼成统一分段文本。

    返回形如：
        cppassistant │ [clangd] │ ✖ 2  ⚠ 1 │ void solve(int) · 参数 2/2

    engine: 补全/诊断引擎名（clangd / builtin / compiler ...）
    counts: (错误数, 警告数)，为 0 的级别不占位
    note:   状态说明（lint 超时、无编译器、干净等）
    hint:   光标处的签名提示
    """
    parts = [STATUS_KEY]
    if engine:
        parts.append(u"[%s]" % engine)
    if counts:
        try:
            err, warn = counts
        except (TypeError, ValueError):
            err, warn = 0, 0
        seg = []
        if err:
            seg.append(u"%s %d" % (_ICON_ERROR, err))
        if warn:
            seg.append(u"%s %d" % (_ICON_WARN, warn))
        if seg:
            parts.append(u"  ".join(seg))
    if note:
        parts.append(note)
    if hint:
        parts.append(hint)
    return (u" %s " % _SEP).join(parts)


# ---------------------------------------------------------------------------
# popup / phantom 样式（单一 CSS 来源：class 而非 id，var() 带兜底色）
# ---------------------------------------------------------------------------

POPUP_CSS = (
    "<style>"
    "body { margin: 0; padding: 0.35rem 0.5rem; }"
    "pre { margin: 0; font-family: Consolas, monospace;"
    " white-space: pre-wrap; }"
    "div.ca-title { font-weight: bold; padding-bottom: 0.15rem; }"
    "div.ca-note { opacity: 0.75; padding-top: 0.15rem; }"
    "div.sig-active { font-family: Consolas, monospace;"
    " padding: 0.1rem 0; font-weight: bold; }"
    "div.sig-other { font-family: Consolas, monospace; opacity: 0.6; }"
    "div.sig-doc { margin-top: 0.3rem; white-space: pre-wrap;"
    " opacity: 0.85; }"
    "div.ca-phantom { font-size: 0.85rem; padding: 0 0.4rem; }"
    "div.ca-inline { display: inline; font-size: 0.85rem; padding-left: 1.4rem; }"
    "div.ca-error { color: var(--redish, #d02020); }"
    "div.ca-warning { color: var(--yellowish, #b58900); }"
    "</style>"
)


def html_escape(s):
    """HTML 转义：& < > 以及单双引号（属性值里也会用到）。"""
    if s is None:
        return u""
    if not isinstance(s, type(u"")):
        s = u"%s" % (s,)
    return (s.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;")
            .replace("'", "&#39;"))


def popup_html(title, body, notes=None, body_is_html=False):
    """构造 popup HTML（样式只来自 POPUP_CSS）。

    title / body / notes 默认全部转义；body_is_html=True 时 body 视为
    调用方已转义好的 HTML 片段（signature popup 用）。
    """
    parts = [POPUP_CSS]
    if title:
        parts.append(u'<div class="ca-title">%s</div>' % html_escape(title))
    if body:
        if body_is_html:
            parts.append(body)
        else:
            parts.append(u"<pre>%s</pre>" % html_escape(body))
    for note in (notes or []):
        parts.append(u'<div class="ca-note">%s</div>' % html_escape(note))
    return u"".join(parts)


def phantom_html(severity, text):
    """单条内联 phantom 的 HTML（不再重复 <body id=...>）。"""
    sev = "error" if severity in ("error", "fatal error", True) else "warning"
    icon = _ICON_ERROR if sev == "error" else _ICON_WARN
    body = html_escape(text).replace("\n", "<br>")
    return (POPUP_CSS + u'<div class="ca-phantom ca-%s">%s %s</div>'
            % (sev, icon, body))


def inline_phantom_html(severity, text):
    """行末内联消息（LAYOUT_INLINE phantom）：像 Sublime 构建输出那样贴在行尾。

    颜色复用 ca-error / ca-warning（带 var(--x, #fallback) 兜底），不新增配色。
    """
    sev = "error" if severity in ("error", "fatal error", True) else "warning"
    icon = _ICON_ERROR if sev == "error" else _ICON_WARN
    body = html_escape(text).replace("\n", " ")
    return (POPUP_CSS + u'<div class="ca-inline ca-%s">%s %s</div>'
            % (sev, icon, body))


# ---------------------------------------------------------------------------
# 诊断文本（面板 / 剪贴板 / popup 共用）
# ---------------------------------------------------------------------------

_SEV_WORD = {
    "en": {True: u"error", False: u"warning"},
    "zh": {True: u"\u9519\u8bef", False: u"\u8b66\u544a"},
    "both": {True: u"error / \u9519\u8bef", False: u"warning / \u8b66\u544a"},
}


def _pick(msg, zh, lang):
    """按显示语言取诊断正文。"""
    if lang == "zh":
        return zh or msg or u""
    if lang == "both":
        if zh and msg and zh != msg:
            return u"%s (%s)" % (msg, zh)
        return msg or zh or u""
    return msg or zh or u""


def _compose(d, lang, with_location, word):
    """format_diag / format_note 的公共实现。"""
    if not isinstance(d, dict):
        d = {}
    parts = []
    if with_location:
        fname = d.get("file") or u""
        try:
            line = int(d.get("line"))
        except (TypeError, ValueError):
            line = 0
        try:
            col = int(d.get("col"))
        except (TypeError, ValueError):
            col = 0
        if fname:
            parts.append(u"%s:%d:%d" % (fname, line, col))
        else:
            parts.append(u"%d:%d" % (line, col))
    if word:
        parts.append(word)
    code = d.get("code")
    if code:
        parts.append(u"[%s]" % code)
    text = _pick(d.get("msg"), d.get("zh"), lang)
    parts.append(text.replace("\n", u" "))
    # 上下文（ctx / ctx_zh）不能丢：旧诊断面板会打印它，统一格式后作为
    # 尾段保留，保证信息量不因格式统一而减少。
    ctx = _pick(d.get("ctx"), d.get("ctx_zh"), lang)
    if ctx:
        parts.append(u"(%s)" % ctx.replace("\n", u" "))
    return u"  ".join([p for p in parts if p])


def format_diag(d, lang, with_location=True):
    """统一诊断文本：<file>:<line>:<col>  <severity>  [-Wxxx]  <message>。

    d 是诊断 dict（ca_engine / clangd 产出）；缺字段时尽量降级而不是抛错。
    """
    if not isinstance(d, dict):
        d = {}
    sev_en = d.get("sev_en") or d.get("sev") or "error"
    is_err = sev_en in ("error", "fatal error")
    words = _SEV_WORD.get(lang) or _SEV_WORD["en"]
    return _compose(d, lang, with_location, words[bool(is_err)])


def format_note(d, lang, with_location=True):
    """诊断附注（note）文本：位置 + note + 正文。"""
    return _compose(d, lang, with_location, u"note")
