# CppAssistant 长期维护入口（MAINTENANCE）

本文件是唯一的长期维护规范。旧 `REVIEW.md` 是一次性审查报告，只作为历史基线引用，不作为日常入口，也不被本文复制替代。本入口只做审查与验证，不改变产品行为。

## 1. 运行命令

入口只有一个：`tools/review.py`。纯 Python 标准库、Python 3.3 语法（由测试强制）、任意工作目录可运行（路径从 `__file__` 推导）。以下命令中的 `.../` 表示 `D:/CppAssisant/Sublime-CppAssistant`。

| 场景 | 命令 |
| --- | --- |
| 默认完整门禁（必跑） | `python .../tools/review.py` |
| 只跑语法门 | `python .../tools/review.py --no-tests` |
| 只跑测试 | `python .../tools/review.py --tests-only` |
| 可选静态检查 flake8 | `python .../tools/review.py --flake8` |
| 可选静态检查 mypy | `python .../tools/review.py --mypy` |
| 任意 `python -m TOOL` 检查 | `python .../tools/review.py --check TOOL` |
| 列出被检查文件 | `python .../tools/review.py --list` |
| 检查其他目录（如备份副本） | `python .../tools/review.py --root PATH` |
| 无引擎性能基准（5 场景，中位数+真实条目数，guard 失败退出码 2） | `python .../tools/bench_no_engine.py [--repeat N]` |
| 无引擎基准 JSON 输出（stdout 仅 JSON；说明在 stderr） | `python .../tools/bench_no_engine.py --json` |

默认（无参数）按顺序执行两道必跑检查：

1. **语法门**：插件根目录下全部 `*.py`（当前 32 个文件，排除 `__pycache__`、`_fake_packages` 与隐藏目录）逐个用 `tokenize.open` 读取后做 `compile()` + `ast.parse()` 内存检查。不 import、不执行任何代码，宿主模块（`sublime`）缺失不影响本步。
2. **完整 unittest**：子进程在插件根目录执行 `python -m unittest discover -s tests`（与历史基线同布局），解释器与调用者相同，输出原样透传。

退出码：

| 码 | 含义 |
| --- | --- |
| 0 | 所有请求的检查通过 |
| 1 | 语法门失败 |
| 2 | unittest 失败（子进程原始退出码见输出，归一为 2） |
| 3 | 显式请求的可选静态检查不可运行或有发现 |
| 4 | 环境问题（根目录/`tests` 目录不存在、参数冲突） |

## 2. 通过标准

- **门禁通过 = 默认运行退出码 0。** 任一必跑检查失败即维护未完成。
- 语法门：全部 `.py` 无 compile/AST 异常（本次实测 `python tools/review.py --no-tests` → `syntax gate: OK (32 file(s))`，退出码 0）。
- unittest：`discover` 全量运行，failures=0 且 errors=0。允许跳过（skips）：libclang、g++ 等可选依赖缺失时对应测试自行跳过（`tests/test_template_compile.py` 无编译器时静默跳过，报告须注明"未运行"及原因）。历史基线记录于 `REVIEW.md:642`：`python -m unittest discover -s tests` → 210 通过 / 16 跳过；`tests/test_review_tool.py`（11 例）加入后总数增加，测试总数突变必须能解释。
- **flake8 / mypy 是可选静态检查**：默认运行不包含它们，只有命令行显式请求才执行。
  - 未安装 → 输出 `NOT RUN (module ... is not installed)`，退出码 3。**缺模块绝不等于通过**。
  - 有发现 → 退出码 3；干净 → 该项通过。
  - 本机（MSYS2 Python 3.12.12，`D:/MSYS2/mingw64/bin/python.exe`）实测 flake8 与 mypy 均未安装（`python -m flake8 --version` / `python -m mypy --version` 报 `No module named ...`），属预期状态，勿据此伪造"已通过静态检查"。
  - mypy 直接对插件源运行会因 `sublime`/`sublime_plugin` 无 stub 而大量报错，属预期；它是建议性检查，配好 stub 前其结论不作为发布门槛。
- 本入口是**手动门禁**：改完代码就跑一次；不依赖、不创建任何定时任务或钩子。

## 3. 备份规则

- `Sublime-CppAssistant/` 本身是 git 仓库（当前分支 `fix/macro-container-completion-20261128`）。改动任何已有文件前先 `git add -A && git commit -m "chore(<工作包id>): checkpoint before changes"`；不 amend，不用 `git reset --hard` / `git checkout --`。
- 非 git 目录（如工作区根 `D:\CppAssisant`）：修改前在同目录复制 `<原文件名>.bak-<YYYYMMDD>`。
- 备份/`.bak` 副本也要能过语法门：`python .../tools/review.py --root <备份目录> --no-tests`。
- 不删除用户数据；`D:\Zcode` 为禁改区；部署到 Sublime 用户包目录 `D:\Sublime_Text\Data\Packages\User` 前先备份目标侧文件。

## 4. 长期审查清单（每次维护逐项过；报告写明实际命令与原文输出，没跑的写"未运行"）

1. **诊断漏报/误报**
   - 双层管线仍成立：即时基础检查（`run_basic_check`）+ 完整检查（`run_lint`），触发与防抖在 `CaEventListener._maybe_lint`（`CppAssistant.py:1535` 起）。
   - 过滤不吞真错误：`diagnostic_filters` / `suppress_unused_warnings` 的归一与展开（`CppAssistant.py:1859` `_diag_filter_codes`、`:1864` `_diag_filter_flags` → `cppassistant_core/ca_filters.py`）。
   - clangd 模式不静默清零：client ready 但文档未同步（未保存/超大文件）必须置 `compiler_stale` 并回退 `run_lint`，不得表现为"零诊断=干净"。
   - transient 成员表达式抑制只作用于光标停留处，不吞其它诊断。
   - 验证：`tests/test_lint_pipeline.py` + 全量套件。
2. **宏与类型别名**
   - 宏结构与别名识别在 `cppassistant_core/ca_types.py`（`Macro`、`_MACRO_RE`、`_UNDEF_RE`），补全集成在 `ca_engine.py` / `ca_fast.py`。
   - 检查点：对象宏作为类型别名展开、函数宏实例化与嵌套模板参数（`Vec<int>` 尖括号形式与 `VEC(int)` 调用形式都支持）、别名链/环终止、宏名本身仍是候选、非类型宏不产生容器成员。
   - `#undef` 语义：`ca_types.parse_macros` 按行序处理 undef（undef 后再 define 取新值）；`ca_fast._parse_pp` 的 undef 分支删宏与对应 `macro` 符号；`ca_engine` 侧宏条目按定义位置过滤（光标后定义的宏不可见）。已知限制：`#if 0` 禁用分支内的 `#define`/代码不做条件求值，禁用块内诊断可能假阳性（词法级最小实现，按现状记录，不作为缺陷修复目标）。
   - 验证：`tests/test_macro_completion.py` + `tests/test_fast_engine.py`（undef/位置/调用形式用例）+ 全量套件。
3. **补全缓存**
   - clangd 异步缓存键必须含 `(buffer_id, change_count, offset, cxx_standard, clangd_style)`（`CppAssistant.py:1369` 附近）——改 C++ 标准或补全风格后旧键不得命中。
   - 设置签名 `_clangd_settings_sig`（`CppAssistant.py:515`）变化必须重启 clangd 并清 `async_cache` / `hover_cache`（`_stop_clangd_client`）。
   - 视图关闭清理：`on_close` 按 `buffer_id` 清 `async_cache`、`pending_includes`，并清 `_LINT_CACHE` 等视图态（`CppAssistant.py:1621` 起）。
   - 内置引擎缓存：`ca_fast` / `ca_engine` 必须拿到 `buffer_id`/`change_count` 作缓存键。
   - 验证：`tests/test_macro_completion.py:152`、`:172`（增量元数据与缓存失效）+ 全量套件。
4. **Sublime 命令集成**
   - 每个 `run_command("ca_*")` 调用点都有真实 Command 类且类名符合 CamelCase+`Command` 约定（`tests/test_command_integrity.py` 静态兜底，源自 XC1 回归）。
   - `CppAssistant.sublime-commands` / `Main.sublime-menu` / `Default.sublime-keymap` 引用的命令真实存在；新增命令三处同步。
   - 菜单汉化 overlay（`cppassistant_core/ca_menu_language.py`）生成的命令 id 与实际命令一致；验证 `tests/test_menu_language.py`。
   - 模块导入冒烟：`tests/test_plugin_smoke.py`（sublime stub 下整个 `CppAssistant.py` 可导入、命令已注册）。
5. **模板编译与回归**
   - `templates/**/*.sublime-snippet` 的 C++ 体逐个 `g++ -fsyntax-only`（`tests/test_template_compile.py`；无编译器时跳过，报告注明"未运行"）。
   - geometry 包整包联合编译（依赖 `Point`/`eps`/`PI`）；固定本轮修复的运行时小程序（kmp/mincostflow/aho-corasick/manacher）带 `-D_GLIBCXX_DEBUG` + 超时。
   - `templates/index.json` 与 snippet 文件一致（`tests/test_resources.py`）。
   - 新增模板必须：XML 合法 + 进 `index.json` + 编译通过。
6. **宿主语法兼容（Python 3.3）**
   - 插件声明兼容旧 ST4 宿主（Python 3.3，见 `CppAssistant.py:17-18`）。重大改动后用 3.8+ 解释器对插件源跑语法级检查：`ast.parse(..., feature_version=(3, 3))`（拒 async/annotations/walrus/match），f-string 需另用 token 扫描（`feature_version` 看不见它）——现成实现见 `tests/test_review_tool.py::HostGrammarTests`。
   - `tools/review.py` 自身的 3.3 语法由该 meta-test 常驻强制。
7. **回归闭环**
   - 每次维护收尾跑 `python .../tools/review.py`，退出码 0 才算完成；测试总数对照第 2 节基线，突变必须解释。

## 5. 工具自身的维护

- `tools/review.py` 的回归测试在 `tests/test_review_tool.py`，随全量套件一起被发现执行；它只验证门禁机制，绝不递归运行完整套件。
- 改动 `review.py` 时必须保持：纯标准库、Python 3.3 语法、任意 cwd 可运行、退出码语义不变、缺可选模块时诚实报 `NOT RUN`。
