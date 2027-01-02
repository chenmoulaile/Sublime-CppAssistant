# -*- coding: utf-8 -*-
"""WP4 clangd client robustness tests.

Covers the stderr ring buffer, locked pending snapshots, request
cancellation on timeout, exit callbacks, and document ref counting.
"""

import subprocess
import sys
import threading
import types
import unittest

from cppassistant_core import ca_clangd


class _FakePipe(object):
    """In-memory read-only pipe used in place of proc.stderr."""

    def __init__(self, lines):
        self._data = b"".join(line for line in lines)
        self._pos = 0
        self.closed = False

    def readline(self):
        if self._pos >= len(self._data):
            return b""
        idx = self._data.find(b"\n", self._pos)
        if idx < 0:
            idx = len(self._data)
        else:
            idx += 1
        chunk = self._data[self._pos:idx]
        self._pos = idx
        return chunk

    def close(self):
        self.closed = True


class _FakeProc(object):
    def __init__(self, lines=None):
        self.stderr = _FakePipe(lines or [])
        self.stdin = None
        self.stdout = None

    def poll(self):
        return None


class StderrTailTests(unittest.TestCase):
    def _client_with_stderr(self, lines):
        c = ca_clangd.ClangdClient("clangd", [], None)
        c.proc = _FakeProc(lines)
        c._start_stderr_reader()
        c._stderr_thread.join(5.0)
        return c

    def test_stderr_tail_returns_last_n_lines_of_ring_buffer(self):
        c = self._client_with_stderr(
            [b"line %d\n" % i for i in range(1, 260)])
        tail = c.stderr_tail(5)
        self.assertEqual(tail, [u"line 255", u"line 256", u"line 257",
                                u"line 258", u"line 259"])

    def test_stderr_tail_default_and_short_buffer(self):
        c = self._client_with_stderr([b"one\n", b"two\n"])
        self.assertEqual(c.stderr_tail(), [u"one", u"two"])
        self.assertEqual(c.stderr_tail(100), [u"one", u"two"])
        self.assertEqual(c.stderr_tail(0), [])

    def test_stderr_ring_buffer_is_bounded(self):
        c = self._client_with_stderr(
            [b"x %d\n" % i for i in range(500)])
        self.assertEqual(len(c.stderr_tail(1000)), 200)
        self.assertEqual(c.stderr_tail(1), [u"x 499"])


class CancelPendingTests(unittest.TestCase):
    def test_cancel_pending_snapshots_under_lock_concurrently(self):
        c = ca_clangd.ClangdClient("clangd", [], None)
        c.proc = _FakeProc()
        c._dead.clear()
        # Populate many pending entries of the target method.
        for i in range(200):
            c._pending[i] = {"event": threading.Event(),
                             "method": "textDocument/completion",
                             "id": i}
        errors = []

        def popper():
            try:
                for i in range(200):
                    c._pending.pop(i, None)
            except Exception as e:
                errors.append(e)

        def canceller():
            try:
                for _ in range(50):
                    c.cancel_pending("textDocument/completion")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=popper),
                   threading.Thread(target=canceller)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5.0)
        self.assertEqual(errors, [])

    def test_cancel_pending_only_targets_matching_method(self):
        c = ca_clangd.ClangdClient("clangd", [], None)
        c.proc = _FakeProc()
        c._dead.clear()
        sent = []
        c.notify = lambda method, params: sent.append((method, params))
        c._pending[1] = {"event": threading.Event(),
                         "method": "textDocument/completion", "id": 1}
        c._pending[2] = {"event": threading.Event(),
                         "method": "textDocument/hover", "id": 2}
        c.cancel_pending("textDocument/completion")
        self.assertEqual(sent, [("$/cancelRequest", {"id": 1})])
        self.assertIn(2, c._pending)


class CloseDocumentRefCountTests(unittest.TestCase):
    def test_did_close_only_when_last_view_closes(self):
        c = ca_clangd.ClangdClient("clangd", [], None)
        c.proc = _FakeProc()
        c._dead.clear()
        sent = []
        c.notify = lambda method, params: sent.append(method)
        c.open_document("a.cpp", "int a;")
        c.open_document("a.cpp", "int a;")
        c.close_document("a.cpp")
        self.assertNotIn("textDocument/didClose", sent)
        self.assertTrue(c._doc_versions)
        c.close_document("a.cpp")
        self.assertIn("textDocument/didClose", sent)
        self.assertEqual(c._doc_versions, {})


class RequestCancelOnTimeoutTests(unittest.TestCase):
    def test_request_full_timeout_sends_cancel_and_clears_entry(self):
        c = ca_clangd.ClangdClient("clangd", [], None)
        c.proc = _FakeProc()
        c._dead.clear()
        c._pending.clear()
        sent = []
        c._write_frame = lambda obj: sent.append(obj) or True
        resp = c.request_full("textDocument/hover", {}, timeout=0.01)
        self.assertIsNone(resp)
        self.assertEqual(c._pending, {})
        cancels = [m for m in sent if m.get("method") == "$/cancelRequest"]
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0]["params"], {"id": 1})


class OnExitCallbackTests(unittest.TestCase):
    def test_on_exit_called_once_even_if_dead_twice(self):
        calls = []
        c = ca_clangd.ClangdClient("clangd", [], None,
                                   on_exit=lambda cl: calls.append(cl))
        c._on_exit()
        c._on_exit()
        self.assertEqual(calls, [c])

    def test_on_exit_exception_does_not_block_wakeup(self):
        def boom(cl):
            raise RuntimeError("host bug")
        c = ca_clangd.ClangdClient("clangd", [], None, on_exit=boom)
        c._on_exit()
        self.assertTrue(c._dead.is_set())
        self.assertTrue(c._ready.is_set())


if __name__ == "__main__":
    unittest.main()
