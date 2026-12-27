# -*- coding: utf-8 -*-
"""CppAssistant 内嵌 clangd 语言服务器客户端（最小 LSP 协议实现）。

架构移植自 sublimelsp/LSP-clangd：直接与 clangd 语言服务器通过 stdio 上的
JSON-RPC 通信，把 clangd 的真实语义补全（编译器级准确度）接入插件，
替代纯静态数据库方案。

设计约束：
  - 保持与旧版 ST4 插件宿主（Python 3.3）兼容的语法；Sublime Text
    4215 使用 Python 3.14。不使用 f-string / pathlib / typing。
  - 不依赖 sublime，可独立单元测试。
  - 服务器发现逻辑与 LSP-clangd 一致：优先 PATH 中的 clangd，
    支持常见版本名（clangd / clangd-18 ...）与自定义路径。
  - Windows 下隐藏控制台窗口（STARTF_USESHOWWINDOW + CREATE_NO_WINDOW），
    与 Package Control 审查要求一致。
  - 初始化参数使用 clangd 的 fallbackFlags 注入 -std=（与 LSP-clangd 的
    initialization_options.fallbackFlags 相同机制），补全结果严格遵循
    当前 C++ 标准（CSP-S 推荐 c++14）。

协议实现范围（补全所需最小集 + 代码操作）：
  initialize / initialized / shutdown / exit
  textDocument/didOpen / didChange / didClose
  textDocument/completion            （同步等待 + 异步回调双模式）
  textDocument/hover                 （悬停文档，调用方放工作线程等待）
  textDocument/signatureHelp         （函数签名提示，同上）
  textDocument/codeAction            （快速修复 / 重构建议）
  codeAction/resolve                 （延迟计算的代码操作编辑）
  textDocument/rename                （语义重命名，返回 WorkspaceEdit）
  textDocument/references            （查找引用）
  textDocument/rangeFormatting       （只格式化选区）
  $/cancelRequest
  服务器反向请求（workspace/configuration、client/registerCapability、
  window/workDoneProgress/create）一律回空，避免 clangd 卡住。
"""

import collections
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import urllib.parse

# 旧版 ST4 插件宿主（Python 3.3）没有 subprocess.CREATE_NO_WINDOW，
# 直接用数值以保持兼容。
CREATE_NO_WINDOW = 0x08000000

# clangd 常见二进制名（覆盖 Linux 发行版分版本打包的习惯）
_CLANGD_NAMES = (
    "clangd", "clangd-21", "clangd-20", "clangd-19", "clangd-18",
    "clangd-17", "clangd-16", "clangd-15", "clangd-14", "clangd-13",
    "clangd-12", "clangd-11",
)

# LSP CompletionItemKind -> (英文标注, CppAssistant 内部 kind 键)
# 标注直接显示在补全弹窗右侧；内部 kind 键会被 CppAssistant._KIND_MAP
# 转成 Sublime 的图标 + 类型标签
LSP_KIND_MAP = {
    1: (u"text", "v"),
    2: (u"method", "m"),
    3: (u"function", "f"),
    4: (u"constructor", "m"),
    5: (u"field", "v"),
    6: (u"variable", "v"),
    7: (u"class", "t"),
    8: (u"interface", "t"),
    9: (u"module", "t"),
    10: (u"property", "v"),
    11: (u"unit", "v"),
    12: (u"value", "c"),
    13: (u"enum", "t"),
    14: (u"keyword", "k"),
    15: (u"snippet", "s"),
    16: (u"color", "c"),
    17: (u"file", "u"),
    18: (u"reference", "u"),
    19: (u"enum member", "c"),
    20: (u"constant", "c"),
    21: (u"struct", "t"),
    22: (u"event", "u"),
    23: (u"operator", "u"),
    24: (u"type parameter", "t"),
    25: (u"namespace", "t"),
}


def _hidden_window_kwargs():
    """Windows 下隐藏控制台窗口的 Popen 参数（审查要求）。"""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            kwargs["startupinfo"] = si
        except Exception:
            pass
    return kwargs


def find_clangd(custom_path=None):
    """查找 clangd 可执行文件，返回绝对路径或 None。

    与 LSP-clangd 的 system_binary 逻辑对齐：
      1. 显式自定义路径（存在即用）；
      2. PATH 中依次尝试 clangd 与常见分版本名称。
    """
    if custom_path:
        p = custom_path
        if os.path.isfile(p):
            return p
        w = shutil.which(p)
        if w:
            return w
        return None
    for name in _CLANGD_NAMES:
        w = shutil.which(name)
        if w:
            return w
    return None


def path_to_uri(path):
    """本地路径 -> file:// URI（含中文/空格的百分号编码）。"""
    p = path.replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + urllib.parse.quote(p)


def line_col_utf16(text, offset):
    """把 Sublime 的字符偏移换成 LSP 的 (line, character)。

    LSP 的 character 单位是 UTF-16 码元：非 BMP 字符（如 emoji、部分
    生僻字）占 2 个单位；BMP 内字符（含中文）占 1 个。
    """
    line_start = text.rfind("\n", 0, offset) + 1
    line = text.count("\n", 0, line_start)
    segment = text[line_start:offset]
    if segment.endswith("\r") and offset < len(text) and text[offset] == "\n":
        # A position on the '\n' of a CRLF line: the '\r' belongs to the
        # terminator, not to the line content (offset_from_position agrees).
        segment = segment[:-1]
    col = 0
    for ch in segment:
        col += 2 if ord(ch) > 0xFFFF else 1
    return line, col


def offset_from_position(text, position):
    """把 LSP (line, character) 换成 Python 字符偏移（UTF-16 码元）。

    越界位置钳制到文本末尾；CRLF 的 ``\\r`` 不会被算进位置。
    这是 line_col_utf16 的逆运算，rename / references / rangeFormatting
    的返回位置都要经过它才能安全地映射回 Sublime 的 Region。
    """
    if not isinstance(position, dict):
        return 0
    try:
        line = int(position.get("line", 0) or 0)
        character = int(position.get("character", 0) or 0)
    except Exception:
        return 0
    if line < 0:
        line = 0
    if character < 0:
        character = 0
    pos = 0
    for _ in range(line):
        nl = text.find("\n", pos)
        if nl < 0:
            return len(text)
        pos = nl + 1
    i = pos
    units = 0
    n = len(text)
    while i < n and text[i] != "\n" and units < character:
        width = 2 if ord(text[i]) > 0xFFFF else 1
        if units + width > character:
            break
        units += width
        i += 1
    if i > pos and text[i - 1] == "\r":
        i -= 1
    return i


def range_to_offsets(text, rng):
    """LSP Range -> (start_offset, end_offset)，并保证 start <= end。"""
    if not isinstance(rng, dict):
        return (0, 0)
    start = offset_from_position(text, rng.get("start") or {})
    end = offset_from_position(text, rng.get("end") or {})
    if end < start:
        start, end = end, start
    return (start, end)


def uri_to_path(uri):
    """file:// URI -> 本地路径（Windows 下去掉 /C:/ 的前导斜杠）。"""
    if not uri:
        return ""
    path = uri
    if path.startswith("file://"):
        path = path[7:]
    elif path.startswith("file:"):
        path = path[5:]
    try:
        path = urllib.parse.unquote(path)
    except Exception:
        pass
    if os.name == "nt":
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        path = path.replace("/", "\\")
    return path


def parse_text_edits(result):
    """规范化 textDocument/rangeFormatting 等返回的 TextEdit 列表。"""
    if not isinstance(result, list):
        return []
    out = []
    for edit in result:
        if not isinstance(edit, dict):
            continue
        rng = edit.get("range")
        if not isinstance(rng, dict):
            continue
        out.append({"range": rng,
                    "newText": edit.get("newText") or ""})
    return out


def apply_text_edits(text, edits):
    """把一组 LSP TextEdit 应用到文本，返回新文本。

    编辑按起始偏移从后往前应用，避免前面的编辑把后面的偏移推歪。
    重叠编辑（协议上不应出现）会被跳过，保证结果可预测。
    """
    resolved = []
    for edit in edits or []:
        if not isinstance(edit, dict):
            continue
        start, end = range_to_offsets(text, edit.get("range") or {})
        resolved.append((start, end, edit.get("newText") or ""))
    resolved.sort(key=lambda item: (item[0], item[1]), reverse=True)
    out = text
    last_start = len(text) + 1
    for start, end, new_text in resolved:
        if end > last_start:
            continue
        out = out[:start] + new_text + out[end:]
        last_start = start
    return out


def parse_workspace_edit(edit):
    """解析 WorkspaceEdit，返回 ``{"files": [(uri, edits)], "resource_ops": []}``。

    同时支持 ``changes``（uri -> TextEdit[]）和 ``documentChanges``
    （TextDocumentEdit[]，clangd 重命名时常用）。文件创建/改名/删除等
    资源操作单独返回，由调用方决定是否支持。
    """
    files = []
    resource_ops = []
    if not isinstance(edit, dict):
        return {"files": files, "resource_ops": resource_ops}
    changes = edit.get("changes")
    if isinstance(changes, dict):
        for uri, edits in changes.items():
            parsed = parse_text_edits(edits)
            if uri and parsed:
                files.append((uri, parsed))
    docs = edit.get("documentChanges")
    if isinstance(docs, list):
        for change in docs:
            if not isinstance(change, dict):
                continue
            if change.get("kind"):
                resource_ops.append(change)
                continue
            td = change.get("textDocument") or {}
            uri = td.get("uri") or ""
            parsed = parse_text_edits(change.get("edits"))
            if uri and parsed:
                files.append((uri, parsed))
    # 同一文件可能同时出现在两种字段里：合并后按首次出现顺序返回
    merged = {}
    order = []
    for uri, edits in files:
        if uri not in merged:
            merged[uri] = []
            order.append(uri)
        merged[uri].extend(edits)
    return {"files": [(uri, merged[uri]) for uri in order],
            "resource_ops": resource_ops}


def parse_code_actions(result):
    """解析 textDocument/codeAction 的返回值。

    返回 [{title, kind, preferred, disabled, edit, command, data, action}]。
    ``disabled`` 是 clangd 给出的不可用原因（空串表示可用）。
    """
    if not isinstance(result, list):
        return []
    out = []
    for action in result:
        if not isinstance(action, dict):
            continue
        title = action.get("title") or action.get("label") or ""
        if not title:
            continue
        disabled = action.get("disabled")
        reason = ""
        if isinstance(disabled, dict):
            reason = disabled.get("reason") or ""
        elif isinstance(disabled, str):
            reason = disabled
        out.append({
            "title": title,
            "kind": action.get("kind") or "",
            "preferred": bool(action.get("isPreferred")),
            "disabled": reason,
            "edit": action.get("edit"),
            "command": action.get("command"),
            "data": action.get("data"),
            "action": action,
        })
    return out


def parse_locations(result):
    """解析 references 返回的 Location / LocationLink 列表。"""
    if not isinstance(result, list):
        return []
    out = []
    for loc in result:
        if not isinstance(loc, dict):
            continue
        uri = loc.get("uri") or ""
        rng = loc.get("range")
        if not uri and loc.get("targetUri"):
            uri = loc.get("targetUri")
            rng = loc.get("targetSelectionRange") or loc.get("targetRange")
        if not uri or not isinstance(rng, dict):
            continue
        out.append({"uri": uri, "range": rng})
    return out


def parse_call_hierarchy_items(result):
    """解析 prepareCallHierarchy 结果。

    每项保留原始 dict（后续 incoming/outgoing 请求要原样回传），
    另外拍平出 name/detail/uri/line/character 方便 UI 使用。
    """
    if not isinstance(result, list):
        return []
    out = []
    for item in result:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        uri = item.get("uri") or ""
        if not name or not uri:
            continue
        rng = item.get("selectionRange") or item.get("range") or {}
        start = rng.get("start") if isinstance(rng, dict) else None
        if not isinstance(start, dict):
            start = {}
        try:
            line = int(start.get("line", 0) or 0) + 1
            char = int(start.get("character", 0) or 0) + 1
        except Exception:
            line, char = 1, 1
        out.append({
            "name": name,
            "detail": (item.get("detail") or "").strip(),
            "uri": uri,
            "line": line,
            "character": char,
            "raw": item,
        })
    return out


def parse_publish_diagnostics(params):
    """解析 textDocument/publishDiagnostics 通知。

    LSP 标准字段是顶层的 ``uri``；部分旧客户端把 uri 放在
    ``textDocument`` 里，这里两种形态都兼容。返回 ``(uri, items)``，
    items 为 ``[(line0, col0, severity, message, ctx)]``。
    ctx 来自 relatedInformation（如 "in function X"）；ctx_zh 不在这里
    生成，由 UI 层的 translate_message 补齐（_apply_clangd_diagnostics_ui）。
    """
    if not isinstance(params, dict):
        return ("", [])
    uri = params.get("uri") or ""
    if not uri:
        td = params.get("textDocument") or {}
        uri = td.get("uri") or ""
    items = []
    for diag in params.get("diagnostics") or []:
        if not isinstance(diag, dict):
            continue
        rng = diag.get("range") or {}
        start = rng.get("start") or {}
        try:
            line = int(start.get("line", 0))
            col = int(start.get("character", 0))
        except Exception:
            line, col = 0, 0
        try:
            severity = int(diag.get("severity", 1) or 1)
        except Exception:
            severity = 1
        message = diag.get("message") or ""
        # Extract context from relatedInformation (e.g., "in function X")
        ctx = ""
        for rel in diag.get("relatedInformation") or []:
            if isinstance(rel, dict):
                loc = rel.get("location") or {}
                rel_msg = rel.get("message") or ""
                if rel_msg:
                    ctx = rel_msg
                    break
        if message:
            items.append((line, col, severity, message, ctx))
    return (uri, items)


def _norm_uri(u):
    """规范化 LSP uri 用于集合比较。

    clangd 会把我们的 file:///C%3A/... 规范化为 file:///C:/... 再回发
    （diagnostics 等通知），直接字符串比较永远匹配不上。

    只在 Windows 上忽略大小写：Linux / macOS 的文件名区分大小写，
    统一 lower() 会把 /tmp/Foo.cpp 和 /tmp/foo.cpp 当成同一个文件。
    """
    if not u:
        return ""
    try:
        u = urllib.parse.unquote(u)
    except Exception:
        pass
    u = u.replace("\\", "/")
    if os.name == "nt":
        u = u.lower()
    return u


def _clamp_insert(it):
    """从 CompletionItem 提取插入文本。"""
    te = it.get("textEdit")
    if isinstance(te, dict):
        new = te.get("newText")
        if new:
            fmt = te.get("insertTextFormat", it.get("insertTextFormat", 1))
            return new, bool(fmt == 2)
    insert = it.get("insertText") or it.get("label") or ""
    return insert, bool(it.get("insertTextFormat", 1) == 2)


_INCLUDE_RE_TEXT = u"#include"
_INCLUDE_RE = re.compile(
    r'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"\n]+)[>"]', re.M)


def _extract_includes(it):
    """从 additionalTextEdits 中提取补全附带的 #include 插入指令。

    clangd 的 header-insertion（默认 iws）把 `#include <vector>` 作为
    additionalTextEdits 附在补全项上，由客户端在补全被接受时应用。
    这里只提取 include 型编辑（其余类型的附加编辑忽略），返回头文件
    名列表，如 ["vector", "utility"]。

    一个 additionalTextEdit 里可能同时包含多行 include（clangd 合并
    编辑时会出现），所以逐行扫描而不是只取第一个尖括号。
    """
    edits = it.get("additionalTextEdits")
    if not isinstance(edits, list):
        return []
    out = []
    for e in edits:
        if not isinstance(e, dict):
            continue
        new = e.get("newText") or ""
        if _INCLUDE_RE_TEXT not in new:
            continue
        for m in _INCLUDE_RE.finditer(new):
            hdr = m.group(1).strip()
            if hdr and hdr not in out:
                out.append(hdr)
    return out


# clangd header-insertion 装饰符：label 前的圆点（会插 include 时添加）。
# 不同版本 clangd 用不同符号：U+2022（•）/ U+25E6（◦）
_HEADER_DECORATORS = (u"\u2022", u"\u25e6")


def _short_label(label):
    """把 clangd 的完整签名 label 裁成短名（对齐 LSP-clangd 的显示）。

    "std::vector<typename Tp, typename Alloc>" -> "std::vector"
    "push_back(const value_type &x)"           -> "push_back"
    "operator<"（无参数列表、非 name<...> 形式）-> 原样保留
    完整签名由调用方放进详情面板显示。
    """
    # 运算符名字里本身就可能带 < / >（operator<、operator<<、
    # operator<=>），不能按模板参数裁剪，否则会变成 "operator"。
    if label.startswith("operator"):
        return label
    i = label.find("(")
    if i > 0:
        return label[:i].rstrip()
    if label.endswith(">") and "<" in label:
        return label[:label.index("<")].rstrip()
    return label


def parse_completion_result(result):
    """解析 textDocument/completion 的返回值为统一条目字典列表。

    返回 [{trigger, insert, annotation, kind, detail, snippet,
           includes}, ...]，保持 clangd 自己的相关性排序（服务端已按
    sortText 排好）。includes 为补全被接受时应插入的头文件（可为空）。
    """
    if result is None:
        return []
    items = result
    if isinstance(result, dict):
        items = result.get("items") or []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        label = it.get("label") or ""
        # 剥掉 header-insertion 装饰符（•/◦/空格：是否插 include 以
        # additionalTextEdits 为准，装饰符只会污染触发词）
        if label:
            label = label.lstrip()
            if label and label[0] in _HEADER_DECORATORS:
                label = label[1:].lstrip()
        if not label:
            continue
        # 短名触发词（LSP-clangd 同款显示）：剥函数参数列表与模板参数，
        # 完整签名保留进详情，弹窗不再被超长签名刷屏
        short = _short_label(label)
        insert, is_snippet = _clamp_insert(it)
        kd_code = it.get("kind", 0) or 0
        ann, kind_key = LSP_KIND_MAP.get(kd_code, (u"symbol", "u"))
        detail = it.get("detail") or ""
        if isinstance(detail, dict):
            detail = detail.get("value") or ""
        if short != label:
            detail = (label + ("\n" + detail if detail else "")) if detail \
                else label
        out.append({
            "trigger": short,
            "insert": insert,
            "annotation": ann,
            "kind": kind_key,
            "detail": detail,
            "snippet": is_snippet,
            "includes": _extract_includes(it),
        })
    return out


def parse_hover(result):
    """解析 textDocument/hover 的返回值为 (语言, 纯文本) 或 None。

    contents 兼容三种形态：MarkupContent{language,value}、
    [{language,value}...] 列表、纯字符串。
    """
    if not isinstance(result, dict):
        return None
    contents = result.get("contents")
    if contents is None:
        return None
    parts = []
    lang = ""
    if isinstance(contents, dict):
        lang = contents.get("language") or ""
        v = contents.get("value")
        if isinstance(v, str) and v.strip():
            parts.append(v)
    elif isinstance(contents, list):
        for c in contents:
            if isinstance(c, dict):
                lang = lang or (c.get("language") or "")
                v = c.get("value") or ""
            else:
                v = str(c)
            if v.strip():
                parts.append(v)
    elif isinstance(contents, str):
        if contents.strip():
            parts.append(contents)
    if not parts:
        return None
    return (lang, "\n\n".join(parts))


def parse_signature_help(result):
    """解析 textDocument/signatureHelp 的返回值。

    返回 {"active": 标签, "param": 当前参数序号, "lines": [(文本, 是否激活)],
          "doc": 文档或 None} 或 None。
    lines 里 (文本, True) 表示当前激活的重载签名。
    """
    if not isinstance(result, dict):
        return None
    sigs = result.get("signatures")
    if not isinstance(sigs, list) or not sigs:
        return None
    act = result.get("activeSignature") or 0
    if not isinstance(act, int) or act < 0 or act >= len(sigs):
        act = 0
    ap = result.get("activeParameter") or 0
    if not isinstance(ap, int) or ap < 0:
        ap = 0
    lines = []
    doc = None
    active_label = None
    for i, sig in enumerate(sigs):
        if not isinstance(sig, dict):
            continue
        label = sig.get("label") or ""
        if not label:
            continue
        if i == act:
            active_label = label
        lines.append((label, i == act))
        if i == act:
            d = sig.get("documentation")
            if isinstance(d, dict):
                doc = d.get("value") or None
            elif isinstance(d, str):
                doc = d or None
    if not lines:
        return None
    if active_label is None:
        active_label = lines[0][0]
    return {"active": active_label,
            "param": ap, "lines": lines, "doc": doc}


class ClangdClient(object):
    """与单个 clangd 进程通信的最小 LSP 客户端。

    线程模型：
      - 读线程：解析 Content-Length 分帧的 JSON-RPC，响应唤醒等待者，
        服务器反向请求回空，通知（publishDiagnostics 等）忽略。
      - 写操作：统一持锁，防止多线程交错写帧。
      - 同步补全：on_query_completions 所在线程等待 Event，带超时。
    """

    # Upper bound for _doc_version_counters before closed URIs are pruned.
    _MAX_VERSION_COUNTERS = 4096

    def __init__(self, binary, args, root_dir, fallback_flags=None,
                 on_notify=None, on_apply_edit=None, on_exit=None):
        self.binary = binary
        self.args = list(args or [])
        self.root_dir = root_dir
        self.fallback_flags = list(fallback_flags or [])
        self.on_notify = on_notify  # fn(method, params)，读线程调用，谨慎使用
        # fn(params, respond)：服务端 workspace/applyEdit 请求。respond
        # 接受 (applied, reason)，由插件在 UI 线程应用编辑后调用。
        self.on_apply_edit = on_apply_edit
        # fn(client)：读线程在进程退出时回调，宿主据此自动重启并重放 didOpen。
        self.on_exit = on_exit
        self._exit_fired = False
        self._stderr_lines = collections.deque(maxlen=200)
        self._stderr_thread = None
        self._stdout_thread = None
        self.proc = None
        self._wlock = threading.Lock()
        # Outgoing frames are written by one dedicated thread.  Callers
        # (UI thread, reader thread answering server requests, workers)
        # only enqueue: blocking on a full stdin pipe while holding a lock
        # is the classic LSP deadlock (server waits for our response, we
        # wait for the server to read).
        self._outq = queue.Queue()
        self._writer_thread = None
        # Document-sync state (_doc_versions/_doc_texts/_doc_version_counters)
        # is touched from the UI thread (completion) and worker threads
        # (hover/format/rename).  One lock serialises the whole
        # check-text/assign-version/send sequence, so clangd can never see
        # two didOpen frames for one URI, two different texts under the same
        # version, or an older text after a newer one.
        self._doc_lock = threading.Lock()
        self._pending = {}      # id -> {"event": Event, "resp": dict|None}
        self._pending_lock = threading.Lock()
        self._idgen = [0]
        self._id_lock = threading.Lock()
        self._reader_thread = None
        self._doc_versions = {}  # uri -> 当前打开文档的版本
        # 关闭再打开同一 URI 时也保持单调递增，避免旧会话的异步诊断
        # 与新会话重置到 version=1 后发生版本号碰撞。
        self._doc_version_counters = {}  # uri -> 最近分配的版本（跨 close 保留）
        self._doc_texts = {}     # uri -> 最近一次同步的全文
        # uri -> 已同步该文件的活动视图引用数（close_document 归零才 didClose）
        self._doc_refs = {}
        # 已收到 publishDiagnostics 的 uri 集合：首次诊断到达 ≈ 该文件的
        # preamble 构建完成（大标准 + bits/stdc++.h 冷启动可达 10s+，
        # 在此之前 clangd 补全返回空，客户端应先走本地兜底）
        self._preamble_ready = set()
        # uri 规范化映射缓存（clangd 回发的是规范化 uri）
        self._uri_norm = {}
        # clangd 诊断存储：norm_uri -> [(line0, col0, severity, message)]
        # 供诊断引擎模式（lint_engine=clangd）渲染 LSP 式代码审查
        self._diagnostics = {}
        # 原始诊断（含 code/range），供 textDocument/codeAction 的
        # context.diagnostics 使用；clangd 靠它筛选 quickfix。
        # norm_uri -> (version, [diagnostic dict])
        self._diagnostics_raw = {}
        self._ready = threading.Event()
        self._dead = threading.Event()
        self._send_init_id = [None]

    # ---- 生命周期 ----

    def start(self):
        """启动 clangd 并发送 initialize（握手在后台线程完成）。"""
        cmd = [self.binary] + self.args
        cwd = self.root_dir if (self.root_dir and
                                os.path.isdir(self.root_dir)) else None
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            **_hidden_window_kwargs())
        st = threading.Thread(target=self._stderr_loop)
        st.daemon = True
        self._stderr_thread = st
        st.start()
        t = threading.Thread(target=self._reader_loop)
        t.daemon = True
        self._reader_thread = t
        self._stdout_thread = t
        t.start()
        w = threading.Thread(target=self._writer_loop)
        w.daemon = True
        self._writer_thread = w
        w.start()
        params = {
            "processId": os.getpid(),
            "rootUri": (path_to_uri(self.root_dir)
                        if self.root_dir else None),
            "rootPath": self.root_dir or None,
            "capabilities": {
                "textDocument": {
                    "synchronization": {
                        "dynamicRegistration": False,
                        "didSave": False,
                        "willSave": False,
                    },
                    "completion": {
                        "dynamicRegistration": False,
                        "completionItem": {
                            "snippetSupport": True,
                            "documentationFormat": ["plaintext"],
                        },
                        "contextSupport": False,
                    },
                    "signatureHelp": {"dynamicRegistration": False},
                    "hover": {"dynamicRegistration": False,
                              "contentFormat": ["plaintext"]},
                    "codeAction": {
                        "dynamicRegistration": False,
                        "codeActionLiteralSupport": {
                            "codeActionKind": {
                                "valueSet": [
                                    "", "quickfix", "refactor",
                                    "refactor.extract", "refactor.inline",
                                    "refactor.rewrite", "source",
                                    "source.organizeImports",
                                ],
                            },
                        },
                        "isPreferredSupport": True,
                        "disabledSupport": True,
                        "dataSupport": True,
                        "resolveSupport": {"properties": ["edit"]},
                    },
                    "rename": {"dynamicRegistration": False,
                               "prepareSupport": False},
                    "references": {"dynamicRegistration": False},
                    "rangeFormatting": {"dynamicRegistration": False},
                },
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {"documentChanges": True},
                    "configuration": True,
                    "didChangeConfiguration": {"dynamicRegistration": False},
                },
            },
            "initializationOptions": {
                # 与 LSP-clangd 相同的机制：无 compile_commands.json 时
                # clangd 用 fallbackFlags 兜底编译参数（调用方负责把
                # -std=... 放在列表首位）
                "fallbackFlags": list(self.fallback_flags),
                "clangdFileStatus": False,
            },
        }
        self._send_request("initialize", params, cb=self._on_initialized)

        def _initialize_watchdog():
            # A clangd that stays alive but never answers initialize would
            # otherwise be reused by the host forever (is_alive() is true,
            # is_ready() is false, every request just times out).
            if self._ready.wait(30.0):
                return
            self._dead.set()
            try:
                self.proc.terminate()
            except Exception:
                pass

        watchdog = threading.Thread(target=_initialize_watchdog)
        watchdog.daemon = True
        watchdog.start()

    def _on_initialized(self, resp):
        if resp is None:
            # initialize was rejected (JSON-RPC error): do not pretend to
            # be ready, or every later request burns its full timeout.
            self._dead.set()
            return
        self._ready.set()
        self.notify("initialized", {})

    def is_alive(self):
        if self.proc is None or self._dead.is_set():
            return False
        return self.proc.poll() is None

    def is_ready(self):
        return self._ready.is_set() and self.is_alive()

    def shutdown(self):
        """礼貌关闭：shutdown -> exit -> terminate -> kill -> 回收。

        有界等待：调用方可能在 UI 线程（切换引擎/设置变化），所以最多
        阻塞约 1 秒；读线程在进程退出后自行结束，能 join 就 join。
        """
        try:
            self.request("shutdown", None, timeout=0.3)
        except Exception:
            pass
        try:
            self.notify("exit", None)
        except Exception:
            pass
        proc = self.proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            for stream in (getattr(proc, "stdin", None),
                           getattr(proc, "stdout", None)):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        self._dead.set()
        # Stop the writer thread (after the process is gone, a blocked
        # write has already failed and the loop exits).
        try:
            self._outq.put(None)
        except Exception:
            pass
        self._exit_fired = True  # 宿主主动关闭：不触发自动重启
        for stream in (getattr(proc, "stderr", None) if proc else None,):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        for thread in (self._writer_thread, self._reader_thread,
                       self._stderr_thread):
            if thread is None or thread is threading.current_thread():
                continue
            try:
                thread.join(timeout=0.5)
            except Exception:
                pass

    # ---- 底层收发 ----

    def _write_frame(self, obj):
        """Queue one JSON-RPC frame for the writer thread.

        Returns False when the client is already dead.  Serialization
        errors still raise in the caller (so a pending entry can be cleaned
        up), but the pipe write itself never runs on the caller's thread.
        """
        if self.proc is None or self._dead.is_set():
            return False
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        frame = (u"Content-Length: %d\r\n\r\n"
                 % len(data)).encode("ascii") + data
        self._outq.put(frame)
        return True

    def _writer_loop(self):
        """Write queued frames to clangd's stdin, one at a time."""
        while True:
            frame = self._outq.get()
            if frame is None:
                break
            with self._wlock:
                try:
                    self.proc.stdin.write(frame)
                    self.proc.stdin.flush()
                except Exception:
                    self._dead.set()
                    # Wake every pending request now: the frame(s) we were
                    # writing (and anything still queued) will never reach
                    # the server, so waiting callers must not burn their
                    # full timeout on a response that can never arrive.
                    self._wake_all_pending()
                    break

    def notify(self, method, params):
        if self.proc is None or self._dead.is_set():
            return
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            # JSON-RPC 2.0: params, when present, must be structured;
            # `"params": null` (e.g. for exit) is invalid.
            msg["params"] = params
        self._write_frame(msg)

    def _send_request(self, method, params, cb=None):
        """发送请求并返回 pending entry（含 "id"）。

        entry 在写帧**之前**创建并登记，返回的是它的直接引用：响应可能在
        本调用返回之前就被读线程处理（读线程会把它从 _pending 弹出），
        调用方随后再从 _pending.get(rid) 取会拿到 None，把已到达的响应
        整个丢掉——必须用这里给出的引用。
        cb 在读线程被调用（参数为响应 dict 或 None=进程退出）。
        """
        with self._id_lock:
            # ``self._idgen[0] += 1`` is a load/add/store sequence: two
            # threads (completion on the UI thread, hover on a worker)
            # could read the same value and register two requests under
            # one id, misrouting responses and dropping both.
            self._idgen[0] += 1
            rid = self._idgen[0]
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        entry = {"event": threading.Event(), "cb": cb, "method": method,
                 "id": rid}
        with self._pending_lock:
            if self._dead.is_set():
                # The process died between the caller's check and here:
                # wake the entry immediately instead of burning a timeout.
                entry["event"].set()
                return entry
            self._pending[rid] = entry
        try:
            if not self._write_frame(msg):
                self._pending.pop(rid, None)
                entry["event"].set()
        except Exception:
            # json.dumps failed (non-serializable params): do not leak the
            # pending entry or burn the id.
            self._pending.pop(rid, None)
            raise
        return entry

    def request_full(self, method, params, timeout=1.0):
        """同步请求，返回完整响应 dict（含 error），超时/进程退出返回 None。"""
        if self.proc is None or self._dead.is_set():
            return None
        entry = self._send_request(method, params, cb=None)
        rid = entry["id"]
        got = entry["event"].wait(timeout)
        resp = entry.get("resp")
        if not got:
            # 超时：通知服务端取消，并清理本轮 entry，避免 _pending 泄漏。
            if self._pending.pop(rid, None) is not None:
                try:
                    self.notify("$/cancelRequest", {"id": rid})
                except Exception:
                    pass
        else:
            self._pending.pop(rid, None)
        return resp if isinstance(resp, dict) else None

    def request(self, method, params, timeout=1.0):
        """同步请求；超时、进程已死或服务端报错返回 None。"""
        resp = self.request_full(method, params, timeout=timeout)
        if resp is None or "error" in resp:
            return None
        return resp.get("result")

    def cancel_pending(self, method):
        """只取消指定方法的未完成请求。

        补全请求会随打字不断重发，需要取消上一轮；但 hover /
        signatureHelp 与补全并发在跑，一刀切取消会把它们的结果
        一起丢掉（弹窗永远出不来）。

        快照在 ``_pending_lock`` 内取：读线程会在别的线程并发 pop
        ``_pending``，无锁遍历 list(dict.keys()) 有抛 RuntimeError 的风险。
        """
        with self._pending_lock:
            rids = [rid for rid, entry in self._pending.items()
                    if entry is not None and entry.get("method") == method]
        for rid in rids:
            self.notify("$/cancelRequest", {"id": rid})

    def _reader_loop(self):
        stdout = self.proc.stdout if self.proc is not None else None
        t = threading.Thread(target=self._consume_stdout, args=(stdout,))
        t.daemon = True
        self._stdout_thread = t
        t.start()
        # 等 stdout 消费线程结束再上报退出，保证其已把尾部响应/通知派发完。
        t.join()
        self._on_exit()

    def _consume_stdout(self, stdout):
        if stdout is None:
            return
        headers = {}
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                sline = line.strip()
                if not sline:
                    # Always reset: a stray blank line must not merge stale
                    # headers into the next message.
                    length = headers.get("content-length")
                    headers = {}
                    if length is None:
                        continue
                    try:
                        n = int(length)
                    except Exception:
                        continue
                    body = self._read_exact(stdout, n)
                    if body is not None:
                        # One malformed message must never kill the reader
                        # thread (that would silently mark the whole client
                        # dead and lose the warm preamble).
                        try:
                            self._dispatch(body)
                        except Exception:
                            pass
                    continue
                k, _, v = sline.partition(b":")
                try:
                    headers[k.decode("latin1").strip().lower()] = \
                        v.decode("latin1").strip()
                except Exception:
                    headers = {}
        except Exception:
            pass

    # ---- stderr 环形缓冲 ----

    def _stderr_loop(self):
        proc = self.proc
        stream = getattr(proc, "stderr", None) if proc is not None else None
        if stream is None:
            return
        while True:
            try:
                line = stream.readline()
            except Exception:
                break
            if not line:
                break
            try:
                text = line.decode("utf-8", "replace").rstrip("\r\n")
            except Exception:
                text = str(line)
            if text:
                self._stderr_lines.append(text)
        try:
            stream.close()
        except Exception:
            pass

    def _start_stderr_reader(self):
        """为已挂上的 ``proc.stderr`` 启动后台读取线程（测试可单独调用）。"""
        t = threading.Thread(target=self._stderr_loop)
        t.daemon = True
        self._stderr_thread = t
        t.start()
        return t

    def stderr_tail(self, n=50):
        """stderr 环形缓冲末尾最多 ``n`` 行（崩溃原因排查用）。"""
        if n is None or n <= 0:
            return []
        try:
            lines = list(self._stderr_lines)
        except Exception:
            return []
        return lines[-n:]

    _MAX_MESSAGE_BYTES = 64 * 1024 * 1024

    @classmethod
    def _read_exact(cls, f, n):
        # A bogus Content-Length must not block the reader forever or
        # allocate unbounded memory.
        if n < 0 or n > cls._MAX_MESSAGE_BYTES:
            return None
        buf = bytearray()
        while len(buf) < n:
            chunk = f.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _wake_all_pending(self):
        """Wake every pending request with no response (client is dead).

        Must be called whenever the client becomes dead *after* requests
        are already registered in ``_pending``: each waiter's ``event`` is
        set so ``request_full``/``completion`` return immediately instead
        of burning their full timeout on a response that can never arrive.
        """
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for entry in pending:
            try:
                ev = entry.get("event")
                if ev is not None:
                    ev.set()
            except Exception:
                pass

    def _on_exit(self):
        self._dead.set()
        self._ready.set()  # 让等待者立刻醒来并拿到 None
        self._wake_all_pending()
        # on_exit 只回调一次；回调异常绝不能影响死状态与等待者唤醒。
        if self._exit_fired:
            return
        self._exit_fired = True
        cb = self.on_exit
        if cb is not None:
            try:
                cb(self)
            except Exception:
                pass

    def _respond(self, rid, result):
        """回复服务器反向请求（workspace/configuration / applyEdit 等）。"""
        self._write_frame({"jsonrpc": "2.0", "id": rid, "result": result})

    def _dispatch(self, body):
        try:
            msg = json.loads(body.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        rid = msg.get("id")
        method = msg.get("method")
        if rid is not None and method is not None:
            # 服务器反向请求。workspace/configuration 必须回数组，否则
            # 部分 clangd 版本会报错或卡住初始化；workspace/applyEdit
            # 用于重构类代码操作，必须回 {"applied": bool} 对象。
            params = msg.get("params") or {}
            if method == "workspace/configuration":
                result = [{} for _ in (params.get("items") or [])]
                self._respond(rid, result)
            elif method == "workspace/applyEdit":
                if self.on_apply_edit is None:
                    self._respond(
                        rid, {"applied": False,
                              "failureReason": "unsupported"})
                else:
                    state = {"responded": False}

                    def respond(applied, reason=None, _state=state):
                        # Two responses for one server request would violate
                        # the protocol; the UI callback and an exception path
                        # can otherwise both call this closure.
                        if _state["responded"]:
                            return
                        _state["responded"] = True
                        result = {"applied": bool(applied)}
                        if reason:
                            result["failureReason"] = reason
                        self._respond(rid, result)
                    try:
                        self.on_apply_edit(params, respond)
                    except Exception:
                        self._respond(
                            rid, {"applied": False,
                                  "failureReason": "applyEdit failed"})
            else:
                self._respond(rid, None)
            return
        if rid is not None:
            entry = self._pending.pop(rid, None)
            if entry is not None:
                entry["resp"] = msg
                # 回调已挂时由读线程独占送达（同步等待者醒来后看到
                # async=True 会让路）；否则 set event 唤醒同步等待者。
                entry["async"] = entry.get("cb") is not None
                entry["event"].set()
                if entry["async"]:
                    try:
                        entry["cb"](msg.get("result"))
                    except Exception:
                        pass
            return
        # 通知
        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri, items = parse_publish_diagnostics(params)
            if uri:
                nu = _norm_uri(uri)
                incoming_version = params.get("version")
                current_version = None
                # Atomic C-level snapshot: the UI/worker threads mutate the
                # dict, but the reader thread must never block on a lock the
                # UI thread can hold while writing to clangd's stdin.
                for doc_uri, doc_version in list(self._doc_versions.items()):
                    if _norm_uri(doc_uri) == nu:
                        current_version = doc_version
                        break
                # Diagnostics for a closed document must not repopulate
                # the cache after didClose. URI normalization above allows
                # clangd's canonicalized file URI to match the active buffer.
                if current_version is None:
                    return
                previous = self._diagnostics_raw.get(nu)
                previous_version = previous[0] if previous else None
                # LSP notifications can be queued while clangd is parsing. An
                # older publishDiagnostics may arrive after didChange for a
                # newer buffer revision and resurrect an error the user fixed.
                # Reject versions older than either the open document or the
                # last diagnostics snapshot. Some servers omit version; keep
                # accepting those for compatibility while the document is open.
                if incoming_version is not None:
                    # LSP document versions are integers. Do not silently
                    # treat malformed version metadata as an unversioned
                    # notification, since that would bypass stale-result
                    # protection.
                    if (isinstance(incoming_version, bool) or
                            not isinstance(incoming_version, int)):
                        return
                    # Diagnostics must describe the exact open revision.
                    # A future version is invalid too: accepting it can
                    # poison the cache and reject subsequent valid updates.
                    if incoming_version != current_version:
                        return
                    if (previous_version is not None and
                            incoming_version < previous_version):
                        return
                self._preamble_ready.add(nu)
                self._diagnostics[nu] = items
                raw = [d for d in (params.get("diagnostics") or [])
                       if isinstance(d, dict)]
                self._diagnostics_raw[nu] = (incoming_version, raw)
        if method and self.on_notify is not None:
            try:
                self.on_notify(method, msg.get("params"))
            except Exception:
                pass

    # ---- 文档同步 ----

    def _version_for(self, uri, bump):
        cur = self._doc_version_counters.get(
            uri, self._doc_versions.get(uri, 0))
        nxt = cur + 1 if bump else cur
        self._doc_version_counters[uri] = nxt
        self._doc_versions[uri] = nxt
        return nxt

    def sync_document(self, path, text):
        """Send didOpen/didChange for ``path`` with the latest text.

        The whole check/assign/send sequence runs under ``_doc_lock`` so
        concurrent callers cannot interleave two didOpen frames, reuse one
        version for different texts, or send an older text after a newer
        one.  Returns True when a frame was sent.
        """
        uri = path_to_uri(path)
        with self._doc_lock:
            if uri not in self._doc_versions:
                self.open_document(path, text)
                return True
            return self.change_document(path, text)

    def open_document(self, path, text):
        uri = path_to_uri(path)
        self._doc_texts[uri] = text
        self._doc_refs[uri] = self._doc_refs.get(uri, 0) + 1
        self.notify("textDocument/didOpen", {
            "textDocument": {
                "uri": uri,
                "languageId": "cpp",
                "version": self._version_for(uri, True),
                "text": text,
            }})
        return True

    def change_document(self, path, text):
        uri = path_to_uri(path)
        # 文本没变就不发 didChange：避免每次 hover / codeAction 都把
        # 版本号推高，导致 publishDiagnostics 的 version 对不上，从而
        # 丢失 codeAction 的 diagnostics context。
        if self._doc_texts.get(uri) == text:
            return False
        self._doc_texts[uri] = text
        self.notify("textDocument/didChange", {
            "textDocument": {"uri": uri,
                             "version": self._version_for(uri, True)},
            "contentChanges": [{"text": text}],  # 全量同步（客户端声明）
        })
        return True

    def close_document(self, path):
        uri = path_to_uri(path)
        with self._doc_lock:
            # 同一文件可能同时开在多个视图里（分屏/同一文件的两个 tab）。
            # 只有最后一个视图关闭时才发 didClose 并清诊断，否则关闭其一
            # 会导致另一份诊断永久丢失。
            refs = (self._doc_refs.get(uri) or 1) - 1
            if refs > 0:
                self._doc_refs[uri] = refs
                return
            self._doc_refs.pop(uri, None)
            self.notify("textDocument/didClose",
                        {"textDocument": {"uri": uri}})
            nu = _norm_uri(uri)
            self._doc_versions.pop(uri, None)
            self._doc_texts.pop(uri, None)
            self._diagnostics_raw.pop(nu, None)
            # 同时清掉旧诊断与 preamble 标记：重开同一文件时若在新诊断到达前
            # 就被渲染，不应拿到上一会话的陈旧诊断（XC-new-13）。
            self._diagnostics.pop(nu, None)
            self._preamble_ready.discard(nu)
            # The monotonic counters exist to reject late diagnostics from a
            # previous session, but they would otherwise grow forever (one
            # entry per file ever opened).  Prune closed URIs when large.
            if len(self._doc_version_counters) > self._MAX_VERSION_COUNTERS:
                for old in [u for u in self._doc_version_counters
                            if u not in self._doc_versions]:
                    self._doc_version_counters.pop(old, None)

    def has_document(self, path):
        return path_to_uri(path) in self._doc_versions

    def is_preamble_ready(self, path):
        """该文件的 preamble 是否构建完成（首次诊断通知到达即视为就绪）。

        就绪前 clangd 的补全请求返回空结果；调用方应先用本地数据库
        兜底，避免白等与服务器空转。
        """
        return _norm_uri(path_to_uri(path)) in self._preamble_ready

    def diagnostics_for(self, path):
        """该文件最新的 clangd 诊断列表（[(line0, col0, severity, msg)]）。

        无该文件诊断时返回 None；空列表表示 clangd 认为"无诊断"。
        """
        nu = _norm_uri(path_to_uri(path))
        # close_document may pop the entry between a membership check and
        # the lookup (it runs on another thread), so use one atomic get.
        items = self._diagnostics.get(nu)
        if items is None:
            return None
        return list(items)

    def diagnostics_context_for(self, path):
        """返回可用于 codeAction context 的原始诊断。

        只在该诊断版本与当前文档版本一致时返回，避免把旧位置传给
        clangd 导致 quickfix 落在错误位置。无诊断时返回空列表。
        """
        uri = path_to_uri(path)
        nu = _norm_uri(uri)
        entry = self._diagnostics_raw.get(nu)
        if not entry:
            return []
        version, raw = entry
        current = self._doc_versions.get(uri)
        if version is not None and current is not None and version != current:
            return []
        return list(raw)

    # ---- 补全 ----

    def completion(self, path, text, offset, timeout=0.06,
                   on_arrival=None):
        """请求补全。

        - 给了 on_arrival：结果统一在读线程经 on_arrival(items) 送达，
          本方法返回 None（即使 clangd 在 timeout 内就答复了）。
        - on_arrival=None：timeout>0 时同步等待，命中返回条目列表，
          超时返回 None；timeout<=0 立刻返回 None。
        - 请求前先把当前全文同步给 clangd，保证位置与最新文本一致。
        """
        if not self.is_ready():
            return None
        uri = path_to_uri(path)
        self.sync_document(path, text)
        line, col = line_col_utf16(text, offset)
        self.cancel_pending("textDocument/completion")
        # entry 是 _send_request 给出的直接引用：响应可能在写帧后立刻被
        # 读线程处理（entry 随之离开 _pending），事后 get(rid) 会拿到
        # None 而把已到达的响应丢掉。
        # 回调必须在建 entry / 写帧之前就位：写帧释放 GIL 的窗口里读线程
        # 可能已 dispatch 响应，事后补挂 cb 时 _dispatch 早已看到 cb=None
        # 而走同步路径，on_arrival 永不触发、结果丢失（半修复）。
        entry = self._send_request("textDocument/completion", {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
            "context": {"triggerKind": 1},
        }, cb=self._wrap_arrival(on_arrival) if on_arrival else None)
        rid = entry["id"]
        # cb 随 entry 一同创建：读线程 dispatch 看到 async=True 后独占
        # 送达回调（_wrap_arrival 收 result 再 parse，与 cb(msg["result"])
        # 一致），同步等待者醒来后也因 async=True 让路返回 None，不会
        # 重复消费或漏送结果。
        if timeout and timeout > 0:
            got = entry["event"].wait(timeout)
            if got:
                resp = entry.get("resp")
                self._pending.pop(rid, None)
                if entry.get("async"):
                    return None
                if not isinstance(resp, dict):
                    return None
                return parse_completion_result(resp.get("result"))
        return None

    def _wrap_arrival(self, on_arrival):
        def cb(result):
            try:
                on_arrival(parse_completion_result(result))
            except Exception:
                pass
        return cb

    # ---- 悬停文档 / 签名提示 ----

    def _sync_and_position(self, path, text, offset):
        """把当前全文同步给 clangd 并换算 LSP (line, character) 位置。

        hover / signatureHelp 等单发请求共用；返回 (uri, line, col)
        或 None（服务器未就绪）。
        """
        if not self.is_ready():
            return None
        uri = path_to_uri(path)
        self.sync_document(path, text)
        line, col = line_col_utf16(text, offset)
        return (uri, line, col)

    def hover(self, path, text, offset, timeout=0.4):
        """请求悬停文档；返回 (语言, 文本) 或 None。"""
        pos = self._sync_and_position(path, text, offset)
        if pos is None:
            return None
        uri, line, col = pos
        result = self.request("textDocument/hover", {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
        }, timeout=timeout)
        return parse_hover(result)

    def signature_help(self, path, text, offset, timeout=0.4):
        """请求函数签名提示；返回 parse_signature_help 的结构或 None。"""
        pos = self._sync_and_position(path, text, offset)
        if pos is None:
            return None
        uri, line, col = pos
        result = self.request("textDocument/signatureHelp", {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
        }, timeout=timeout)
        return parse_signature_help(result)

    # ---- 代码操作 / 重命名 / 查找引用 / 范围格式化 ----

    def code_actions(self, path, text, start, end, timeout=2.0,
                     diagnostics=None):
        """请求 textDocument/codeAction；返回 parse_code_actions 的列表。

        服务器未就绪或超时返回 None（与"没有可用操作"的空列表区分）。
        """
        pos = self._sync_and_position(path, text, start)
        if pos is None:
            return None
        uri, line, col = pos
        end_line, end_col = line_col_utf16(text, end)
        if diagnostics is None:
            diagnostics = self.diagnostics_context_for(path)
        resp = self.request_full("textDocument/codeAction", {
            "textDocument": {"uri": uri},
            "range": {
                "start": {"line": line, "character": col},
                "end": {"line": end_line, "character": end_col},
            },
            "context": {"diagnostics": diagnostics or []},
        }, timeout=timeout)
        if resp is None or "error" in resp:
            # Timeout / server error stays distinguishable from "no code
            # actions here" (parse_code_actions(None) would return []).
            return None
        return parse_code_actions(resp.get("result"))

    def resolve_code_action(self, action, timeout=2.0):
        """请求 codeAction/resolve，返回补全后的原始 CodeAction dict。"""
        if not self.is_ready() or not isinstance(action, dict):
            return None
        result = self.request("codeAction/resolve", action, timeout=timeout)
        return result if isinstance(result, dict) else None

    def execute_command(self, command, arguments=None, timeout=10.0):
        """执行 workspace/executeCommand。

        clangd 的 ``clangd.applyTweak`` 通过服务端反向请求
        workspace/applyEdit 落地，插件需提供 on_apply_edit 回调。
        返回 ``(结果或 None, 错误消息或 None)``。
        """
        if not self.is_ready():
            return (None, "clangd is not ready")
        if isinstance(arguments, list):
            arg_list = arguments
        elif arguments:
            arg_list = [arguments]
        else:
            arg_list = []
        resp = self.request_full("workspace/executeCommand", {
            "command": command,
            "arguments": arg_list,
        }, timeout=timeout)
        if resp is None:
            return (None, "clangd did not respond")
        err = resp.get("error")
        if isinstance(err, dict):
            return (None, err.get("message") or "command failed")
        return (resp.get("result"), None)

    def rename(self, path, text, offset, new_name, timeout=2.0):
        """请求 textDocument/rename。

        返回 ``(WorkspaceEdit 或 None, 错误消息或 None)``；错误消息来自
        clangd 的 JSON-RPC error（例如该符号不允许重命名）。
        """
        pos = self._sync_and_position(path, text, offset)
        if pos is None:
            return (None, "clangd is not ready")
        uri, line, col = pos
        resp = self.request_full("textDocument/rename", {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
            "newName": new_name,
        }, timeout=timeout)
        if resp is None:
            return (None, "clangd did not respond")
        err = resp.get("error")
        if isinstance(err, dict):
            return (None, err.get("message") or "rename failed")
        result = resp.get("result")
        if not isinstance(result, dict):
            return (None, "clangd returned no edits")
        return (result, None)

    def references(self, path, text, offset, include_declaration=True,
                   timeout=2.0):
        """请求 textDocument/references；返回 parse_locations 的列表。"""
        pos = self._sync_and_position(path, text, offset)
        if pos is None:
            return None
        uri, line, col = pos
        resp = self.request_full("textDocument/references", {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
            "context": {"includeDeclaration": bool(include_declaration)},
        }, timeout=timeout)
        if resp is None:
            return None
        return parse_locations(resp.get("result"))

    def range_formatting(self, path, text, start, end, timeout=2.0):
        """请求 textDocument/rangeFormatting；返回 TextEdit 列表或 None。"""
        pos = self._sync_and_position(path, text, start)
        if pos is None:
            return None
        uri, line, col = pos
        end_line, end_col = line_col_utf16(text, end)
        resp = self.request_full("textDocument/rangeFormatting", {
            "textDocument": {"uri": uri},
            "range": {
                "start": {"line": line, "character": col},
                "end": {"line": end_line, "character": end_col},
            },
            "options": {"tabSize": 4, "insertSpaces": True},
        }, timeout=timeout)
        if resp is None:
            return None
        return parse_text_edits(resp.get("result"))

    # ---- 调用层级 / 类型层级（LSP 3.16）----

    def _prepare_hierarchy(self, method, path, text, offset, timeout):
        pos = self._sync_and_position(path, text, offset)
        if pos is None:
            return None
        uri, line, col = pos
        result = self.request(method, {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": col},
        }, timeout=timeout)
        return parse_call_hierarchy_items(result)

    def prepare_call_hierarchy(self, path, text, offset, timeout=2.5):
        """请求 textDocument/prepareCallHierarchy。

        返回 ``parse_call_hierarchy_items`` 的列表（空列表 = 光标处不是
        可调用符号）；服务器未就绪时返回 ``None``。
        """
        return self._prepare_hierarchy(
            "textDocument/prepareCallHierarchy", path, text, offset,
            timeout)

    def call_hierarchy(self, method, item, timeout=2.5):
        """请求 callHierarchy/incomingCalls 或 outgoingCalls。"""
        return self._item_request(method, item, timeout)

    def prepare_type_hierarchy(self, path, text, offset, timeout=2.5):
        """请求 textDocument/prepareTypeHierarchy（类/结构体继承链）。"""
        return self._prepare_hierarchy(
            "textDocument/prepareTypeHierarchy", path, text, offset,
            timeout)

    def type_hierarchy(self, method, item, timeout=2.5):
        """请求 typeHierarchy/supertypes 或 subtypes。"""
        return self._item_request(method, item, timeout)

    def _item_request(self, method, item, timeout):
        """把 prepare 返回的原始 item 再发一次（层级请求共用）。"""
        if not self.is_ready():
            return []
        result = self.request(method, {"item": item}, timeout=timeout)
        if not isinstance(result, list):
            return []
        return [r for r in result if isinstance(r, dict)]
