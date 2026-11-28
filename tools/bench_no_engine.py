# -*- coding: utf-8 -*-
"""No-engine performance benchmark for CppAssistant.

Measures the latency of the builtin pure-Python path
(cppassistant.ca_fast.FastEngine) on synthetic competitive-programming
sources.  The optional clangd engine is never started, so the numbers are
the "no-engine" baseline that later optimizations of the builtin path are
judged against.

Scenarios
    completion_macro_member_ms  cold complete() at ``v.`` where ``v`` is
        declared through ``#define V std::vector<int>`` (macro-typed member
        completion, must still yield ``push_back``)
    completion_local_ms  cold complete() at an empty prefix inside a
        function body (visible-symbol auto popup, must still yield the
        local ``cand``)
    diagnostics_basic_ms  cold basic_checks() + diagnostics() -- the pair
        the instant-check pipeline runs per edit -- on a source seeded with
        a full-width comma and an out-of-bounds array write
    incremental_edit_ms  analyze() on the warm buffer (untimed), one space
        inserted near the bottom, timed complete() on the edited buffer
        (analysis must be incremental with reused tokens)
    large_source_ms  cold analyze() of a ~100 KB source (items = symbols
        parsed, so a fast-but-empty parse cannot read as a win)

Every scenario runs ``--repeat`` times, each on a fresh FastEngine so no
result can be served from a previous run's cache, after one untimed
warmup call.  ``value`` is the median of the timed repeats in
milliseconds; ``items`` is the real candidate / diagnostic / symbol count
of the underlying call, which keeps "faster but returns nothing" from
looking like an improvement.

Usage (from the plugin root):
    python tools/bench_no_engine.py [--repeat N] [--json]

stdout carries exactly one JSON document:
    {"repeat": N, "metrics": [{"name": ..., "value": <ms>, "items": <n>}]}
Notes and guard failures go to stderr.  Exit status is 2 when any guard
fails, 0 otherwise.

Written for Python 3.3 syntax: no f-strings, no pathlib, no statistics.
"""
import argparse
import json
import os
import sys
import time

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

import cppassistant.ca_fast as ca_fast  # noqa: E402


# ---------------------------------------------------------------------------
# synthetic competitive-programming source
# ---------------------------------------------------------------------------

HEADER = """\
#include <bits/stdc++.h>
#include <vector>
#include <map>
using namespace std;

#define MAXN 200005
#define REP(i, a, b) for (int i = (a); i <= (b); ++i)
typedef long long ll;

struct Node {
    int val;
    vector<int> children;
    void touch(int d);
};

class Solver {
public:
    Solver(int n) : n_(n) {}
    int solve(int x);
private:
    int n_;
    vector<vector<int>> adj_;
};

"""

CHUNK = """\
void dfs@K@(int u, int p, vector<vector<int>>& g, vector<int>& dep) {
    dep[u] = dep[p] + 1;
    for (int v : g[u]) {
        if (v == p) continue;
        dfs@K@(v, u, g, dep);
    }
}

int solve_case@K@(int n, vector<int>& a, map<int, int>& cnt) {
    int best = 0;
    vector<int> dp(n + 1, 0);
    REP(i, 0, n - 1) {
        if (a[i] % 2 == 0) {
            dp[i] = dp[i - 1] + 1;
        } else {
            dp[i] = max(dp[i - 1], 2);
        }
        best = max(best, dp[i]);
    }
    for (auto& kv : cnt) {
        best += kv.second % 1000000007;
    }
    return best;
}

"""

# @K@ is replaced per repetition; keeps the chunk free of % escapes.
TAIL_MACRO = "#define V std::vector<int>\n\nint main() {\n    V v;\n    v."
TAIL_LOCAL = "int main() {\n    int best_score = 0;\n    vector<int> cand;\n    "
# \uff0c = full-width comma, seeded for basic_checks; arr[10] for diagnostics.
TAIL_DIAG = ("int main() {\n    int w = 0\uff0cused = 0;\n"
             "    int arr[10];\n    arr[10] = 1;\n    return w + used;\n}\n")
TAIL_INC = "int main() {\n    vector<int> v;\n    v.push_back(1);\n    return 0;\n}\n"
INC_EDIT_BACK = len("    return 0;\n}\n")  # edit lands at the last statement


def make_body(kb):
    out = HEADER
    i = 0
    while len(out) < kb * 1024:
        out += CHUNK.replace("@K@", str(i))
        i += 1
    return out


MACRO_TEXT = make_body(50) + TAIL_MACRO
LOCAL_TEXT = make_body(50) + TAIL_LOCAL
DIAG_TEXT = make_body(50) + TAIL_DIAG
INC_TEXT = make_body(50) + TAIL_INC
LARGE_TEXT = make_body(100)


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n % 2:
        return xs[n // 2]
    return 0.5 * (xs[n // 2 - 1] + xs[n // 2])


# ---------------------------------------------------------------------------
# scenarios: each returns (median_ms, items, ok)
# ---------------------------------------------------------------------------

def run_macro_member(repeat):
    values = []
    items = 0
    has_push_back = False
    warm = ca_fast.FastEngine()
    warm.complete(MACRO_TEXT, len(MACRO_TEXT), cache_key=1, version=0)
    for _ in range(repeat):
        eng = ca_fast.FastEngine()
        t0 = time.perf_counter()
        got = eng.complete(MACRO_TEXT, len(MACRO_TEXT), cache_key=1, version=1)
        values.append((time.perf_counter() - t0) * 1000.0)
        items = len(got)
        for d in got:
            if d.get("trigger") == "push_back":
                has_push_back = True
    return median(values), items, has_push_back


def run_local(repeat):
    values = []
    items = 0
    has_cand = False
    warm = ca_fast.FastEngine()
    warm.complete(LOCAL_TEXT, len(LOCAL_TEXT), cache_key=1, version=0)
    for _ in range(repeat):
        eng = ca_fast.FastEngine()
        t0 = time.perf_counter()
        got = eng.complete(LOCAL_TEXT, len(LOCAL_TEXT), cache_key=1, version=1)
        values.append((time.perf_counter() - t0) * 1000.0)
        items = len(got)
        for d in got:
            if d.get("trigger") == "cand":
                has_cand = True
    return median(values), items, items > 0 and has_cand


def run_diagnostics(repeat):
    values = []
    items = 0
    has_bounds = False
    warm = ca_fast.FastEngine()
    warm.basic_checks(DIAG_TEXT, cache_key=1, version=0)
    warm.diagnostics(DIAG_TEXT, cache_key=2, version=0)
    for _ in range(repeat):
        eng = ca_fast.FastEngine()
        t0 = time.perf_counter()
        probs = eng.basic_checks(DIAG_TEXT, cache_key=1, version=1)
        diags = eng.diagnostics(DIAG_TEXT, cache_key=2, version=1)
        values.append((time.perf_counter() - t0) * 1000.0)
        items = len(probs) + len(diags)
        for d in diags:
            if "Array subscript" in d["en"]:
                has_bounds = True
    return median(values), items, items > 0 and has_bounds


def run_incremental(repeat):
    values = []
    items = 0
    reused = 0
    ok = False
    warm = ca_fast.FastEngine()
    warm.analyze(INC_TEXT, cache_key=1, version=0)
    off = len(INC_TEXT) - INC_EDIT_BACK
    for _ in range(repeat):
        eng = ca_fast.FastEngine()
        eng.analyze(INC_TEXT, cache_key=1, version=0)  # untimed warm-up
        new_text = INC_TEXT[:off] + " " + INC_TEXT[off:]
        t0 = time.perf_counter()
        got = eng.complete(new_text, off + 1, cache_key=1, version=1)
        values.append((time.perf_counter() - t0) * 1000.0)
        items = len(got)
        # Same cache key/version the completion stored: cache hit returns
        # the analysis the edit produced, so the flags describe that run.
        a = eng.analyze(new_text, cache_key=1, version=1)
        reused = a.reused_tokens
        ok = ok or (a.incremental and reused > 0 and items > 0)
    return median(values), items, ok


def run_large_source(repeat):
    values = []
    items = 0
    warm = ca_fast.FastEngine()
    warm.analyze(LARGE_TEXT, cache_key=1, version=0)
    for _ in range(repeat):
        eng = ca_fast.FastEngine()
        t0 = time.perf_counter()
        a = eng.analyze(LARGE_TEXT, cache_key=1, version=1)
        values.append((time.perf_counter() - t0) * 1000.0)
        items = len(a.symbols)
    return median(values), items, items > 0


SCENARIOS = [
    ("completion_macro_member_ms", run_macro_member),
    ("completion_local_ms", run_local),
    ("diagnostics_basic_ms", run_diagnostics),
    ("incremental_edit_ms", run_incremental),
    ("large_source_ms", run_large_source),
]


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="No-engine (builtin pure-Python) performance benchmark "
                    "for CppAssistant; prints one JSON document to stdout.")
    ap.add_argument("--repeat", type=int, default=5,
                    help="timed runs per scenario, median reported "
                         "(default: 5)")
    # JSON is the only output format; the flag exists so callers can pass
    # it explicitly without argparse rejecting it.
    ap.add_argument("--json", action="store_true", default=True,
                    help="write one JSON document to stdout (the default "
                         "and only format)")
    args = ap.parse_args(argv)
    if args.repeat < 1:
        sys.stderr.write("error: --repeat must be >= 1\n")
        return 2

    sys.stderr.write("no-engine benchmark: repeat=%d, clangd never started\n"
                     % args.repeat)
    metrics = []
    all_ok = True
    t_all = time.perf_counter()
    for name, fn in SCENARIOS:
        value, items, ok = fn(args.repeat)
        metrics.append({"name": name, "value": round(value, 3),
                        "items": items})
        sys.stderr.write("%-28s value=%9.3f ms  items=%5d  guard=%s\n"
                         % (name, value, items, "pass" if ok else "FAIL"))
        if not ok:
            all_ok = False
    sys.stderr.write("total wall %.2f s\n" % (time.perf_counter() - t_all))

    json.dump({"repeat": args.repeat, "metrics": metrics}, sys.stdout)
    sys.stdout.write("\n")
    return 0 if all_ok else 2


if __name__ == "__main__":
    sys.exit(main())
