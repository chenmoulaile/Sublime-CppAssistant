# -*- coding: utf-8 -*-
"""WP2 美术设计系统的守护测试。"""
import re
import unittest

from cppassistant_core import ca_ui


class ScopeTests(unittest.TestCase):
    def test_provisional_and_confirmed_scopes_differ(self):
        self.assertNotEqual(ca_ui.SCOPE_ERROR, ca_ui.SCOPE_ERROR_PROVISIONAL)
        self.assertNotEqual(ca_ui.SCOPE_WARNING,
                            ca_ui.SCOPE_WARNING_PROVISIONAL)

    def test_scopes_live_in_own_namespace(self):
        for scope in (ca_ui.SCOPE_ERROR, ca_ui.SCOPE_ERROR_PROVISIONAL,
                      ca_ui.SCOPE_WARNING, ca_ui.SCOPE_WARNING_PROVISIONAL):
            self.assertTrue(scope.startswith("region.cppassistant."), scope)
        self.assertEqual(ca_ui.SCOPE_STALE_SUFFIX, ".stale")

    def test_scope_for_picks_provisional_and_stale(self):
        self.assertEqual(ca_ui.scope_for(True, False), ca_ui.SCOPE_ERROR)
        self.assertEqual(ca_ui.scope_for(True, True),
                         ca_ui.SCOPE_ERROR_PROVISIONAL)
        self.assertEqual(ca_ui.scope_for(False, False), ca_ui.SCOPE_WARNING)
        self.assertEqual(ca_ui.scope_for(False, True),
                         ca_ui.SCOPE_WARNING_PROVISIONAL)
        self.assertEqual(ca_ui.scope_for(True, True, True),
                         ca_ui.SCOPE_ERROR_PROVISIONAL + ".stale")


class StatusTests(unittest.TestCase):
    def test_status_is_single_key(self):
        self.assertEqual(ca_ui.STATUS_KEY, "cppassistant")
        self.assertEqual(ca_ui.STATUS_TTL_MS, 4000)

    def test_segments_are_joined_with_separator(self):
        text = ca_ui.status_segments(engine="clangd", counts=(2, 1),
                                     hint="f(int)")
        self.assertIn(u"\u2502", text)
        self.assertIn("[clangd]", text)
        self.assertIn(u"\u2716 2", text)
        self.assertIn(u"\u26a0 1", text)
        self.assertIn("f(int)", text)

    def test_segments_skip_empty_parts(self):
        self.assertEqual(ca_ui.status_segments(), ca_ui.STATUS_KEY)
        text = ca_ui.status_segments(counts=(0, 0))
        self.assertNotIn(u"\u2716", text)
        self.assertNotIn(u"\u26a0", text)


class FormatTests(unittest.TestCase):
    def _diag(self):
        return {"file": "a.cpp", "line": 3, "col": 7, "sev_en": "error",
                "code": "-Wunused", "msg": "unused variable 'x'",
                "zh": "\u672a\u4f7f\u7528\u53d8\u91cf x"}

    def test_format_diag_is_stable(self):
        text = ca_ui.format_diag(self._diag(), "en")
        self.assertIn("a.cpp:3:7", text)
        self.assertIn("error", text)
        self.assertIn("[-Wunused]", text)
        self.assertIn("unused variable", text)

    def test_format_diag_without_location(self):
        text = ca_ui.format_diag(self._diag(), "en", with_location=False)
        self.assertNotIn("a.cpp:3:7", text)
        self.assertIn("error", text)

    def test_format_diag_uses_zh_when_asked(self):
        text = ca_ui.format_diag(self._diag(), "zh")
        self.assertIn(u"\u672a\u4f7f\u7528\u53d8\u91cf", text)

    def test_format_note_uses_note_word(self):
        text = ca_ui.format_note({"line": 4, "col": 2, "msg": "see above"},
                                 "en")
        self.assertIn("note", text)
        self.assertIn("4:2", text)
        self.assertIn("see above", text)

    def test_format_diag_tolerates_missing_fields(self):
        self.assertTrue(ca_ui.format_diag({}, "en"))
        self.assertTrue(ca_ui.format_diag(None, "en"))


class PopupTests(unittest.TestCase):
    def test_popup_css_has_no_duplicate_id_and_has_fallbacks(self):
        self.assertNotIn('id="ca-diag"', ca_ui.POPUP_CSS)
        self.assertIn("var(--", ca_ui.POPUP_CSS)
        self.assertIn(", #", ca_ui.POPUP_CSS)

    def test_every_css_var_has_a_fallback_colour(self):
        for expr in re.findall(r"var\([^)]*\)", ca_ui.POPUP_CSS):
            self.assertIn(", #", expr, expr)

    def test_popup_html_escapes_everything(self):
        html = ca_ui.popup_html("<b>t</b>", 'a & b "c"', notes=["<i>"])
        self.assertIn("&lt;b&gt;", html)
        self.assertIn("&amp;", html)
        self.assertIn("&quot;", html)
        self.assertIn("&lt;i&gt;", html)
        self.assertIn(ca_ui.POPUP_CSS, html)

    def test_phantom_html_has_no_body_id_and_is_class_based(self):
        html = ca_ui.phantom_html("error", "std::vector<int> & x")
        self.assertNotIn('id="ca-diag"', html)
        self.assertIn("ca-phantom", html)
        self.assertIn("&lt;int&gt;", html)
        self.assertIn("&amp;", html)


class EscapeTests(unittest.TestCase):
    def test_html_escape_handles_quotes(self):
        self.assertEqual(ca_ui.html_escape('a"b\'c'),
                         "a&quot;b&#39;c")
        self.assertEqual(ca_ui.html_escape(None), u"")


class InlineHtmlTests(unittest.TestCase):
    def test_inline_error_html(self):
        html = ca_ui.inline_phantom_html("error", "expected '; '")
        self.assertIn('class="ca-inline ca-error"', html)
        self.assertIn("expected", html)

    def test_inline_warning_html(self):
        html = ca_ui.inline_phantom_html("warning", "unused")
        self.assertIn('class="ca-inline ca-warning"', html)
        self.assertNotIn('class="ca-inline ca-error"', html)

if __name__ == "__main__":
    unittest.main()
