# -*- coding: utf-8 -*-
"""Process-wide mutable plugin state (WP5).

One ``State`` instance (``STATE``) owns every module-level mutable container
that used to be a free global in ``CppAssistant.py``.  The host keeps
same-named module aliases pointing at ``STATE`` fields, so existing code and
tests that read ``_lint_state`` / ``_clangd_state`` keep referring to the
same object.

Thread ownership is documented per field:
  - UI-only     : touched only on the UI thread (render / timers).
  - worker-only : written by worker threads, read by UI on set_timeout.
  - shared      : guarded by a lock or container-level atomic ops.
"""

import collections
import copy


_CLANGD_TEMPLATE = {
    "client": None,
    "root": None,
    "sig": None,
    "last_fail": 0.0,
    "no_server": False,
    "no_server_since": 0.0,
    "async_cache": {},
    "refreshed": None,
    "pending_includes": {},
    "pending_paren_fix": {},
    "hover_cache": {},
    "hover_inflight": set(),
    "sig_inflight": set(),
    "restart_count": 0,
    "last_restart": 0.0,
    "restart_pending": False,
    "manual_stop": False,
    "open_docs": {},
    "stats": {"clangd": 0, "builtin": 0, "libclang": 0},
}
_SEMANTIC_TEMPLATE = {"ready": False, "sig": None, "error": "",
                      "checked": 0.0, "engine": None}
_COMPILER_TEMPLATE = {"configured": None, "path": None, "done": False,
                      "checked": 0.0}
_CDB_TEMPLATE = {"mtime": None, "db": {}}
_INCLUDE_DIRS_TEMPLATE = {"key": None, "dirs": [], "done": False}

class State(object):
    """Singleton container for all mutable plugin state."""

    def __init__(self):
        # --- lint / diagnostics (UI + worker) ---
        self.lint_state = {}            # view_id -> {"compiler":[], "clangd":[], "basic":[]}
        self.LINT_CACHE = {}            # view_id -> (ckey, diags, status)
        self.lint_gen = {}              # view_id -> generation int
        self.basic_gen = {}             # view_id -> generation int
        self.lint_procs = {}            # view_id -> subprocess.Popen
        self.diag_store = {}            # view_id -> [str] panel lines
        self.diag_items = {}            # view_id -> [Diagnostic]
        self.phantom_sets = {}          # view_id -> PhantomSet
        self.lint_timers = {}           # view_id -> threading.Timer
        self.basic_timers = {}          # view_id -> threading.Timer
        self.clangd_sync_timers = {}    # view_id -> threading.Timer
        self.status_timers = {}         # view_id -> threading.Timer
        self.sig_timers = {}            # view_id -> threading.Timer
        self.last_completion_source = {}  # buffer_id -> source str
        self.RENDER_FP = {}             # view_id -> {key: fingerprint}
        self.CLANGD_PUSH_AT = {}        # view_id -> time.time()
        self.STATUS_TRANSIENT = {}      # view_id -> transient status
        self.log_counts = collections.Counter()  # where -> int (rate limit)

        # --- clangd client (shared) ---
        self.clangd_state = copy.deepcopy(_CLANGD_TEMPLATE)

        # --- caches (shared) ---
        self.semantic_state = copy.deepcopy(_SEMANTIC_TEMPLATE)
        self.libclang_completion_cache = {}   # (buffer_id, cc, offset) -> [items]
        self.compiler_cache = copy.deepcopy(_COMPILER_TEMPLATE)
        self.CDB_CACHE = copy.deepcopy(_CDB_TEMPLATE)
        self.PCH_READY = set()
        self.PCH_BUILDING = set()
        self.include_dirs_cache = copy.deepcopy(_INCLUDE_DIRS_TEMPLATE)
        self.compiler_version_cache = {}

    def clear(self):
        """重置全部容器的内容（plugin_unloaded）。

        注意：对 ``clangd_state`` / ``semantic_state`` / ``compiler_cache`` /
        ``CDB_CACHE`` / ``include_dirs_cache`` 这类**带固定键结构的状态字典**，
        必须重置回初始键值，而不是清空成 ``{}`` —— CppAssistant 以模块别名
        指向同一 dict 对象，并直接读 ``_clangd_state["client"]``、
        ``_clangd_state["stats"]``，若清成空字典会在下次 plugin_loaded 时
        抛 KeyError。这里用 deepcopy 保持 dict 对象身份不变（别名仍有效），
        同时把键值恢复到初始模板。
        """
        templates = {
            "clangd_state": _CLANGD_TEMPLATE,
            "semantic_state": _SEMANTIC_TEMPLATE,
            "compiler_cache": _COMPILER_TEMPLATE,
            "CDB_CACHE": _CDB_TEMPLATE,
            "include_dirs_cache": _INCLUDE_DIRS_TEMPLATE,
        }
        for name in ("lint_state", "LINT_CACHE", "lint_gen", "basic_gen",
                     "lint_procs", "diag_store", "diag_items", "phantom_sets",
                     "lint_timers", "basic_timers", "clangd_sync_timers",
                     "status_timers", "sig_timers", "last_completion_source",
                     "RENDER_FP", "CLANGD_PUSH_AT", "STATUS_TRANSIENT",
                     "log_counts", "libclang_completion_cache",
                     "compiler_version_cache"):
            getattr(self, name).clear()
        for name, tpl in templates.items():
            value = getattr(self, name)
            value.clear()
            value.update(copy.deepcopy(tpl))
        self.PCH_READY.clear()
        self.PCH_BUILDING.clear()




STATE = State()
