#!/usr/bin/env python3
"""test_check_tests.py — positive and negative tests for the criteria checker.

Every case here was a real finding during PR #355's review cycles: the
checker was verified against each one manually before the fix, and these
tests keep the fixes from regressing. Run with: python3 test_check_tests.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

CHECKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_tests.py")


def run_checker(*args):
    """Run the checker, return (exit_code, stdout)."""
    r = subprocess.run([sys.executable, CHECKER, *args],
                       capture_output=True, text=True)
    return r.returncode, r.stdout


class CheckerCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = self.dir.name

    def write(self, name, content):
        p = os.path.join(self.path, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        return p


class RobotExtraction(CheckerCase):
    def test_tags_before_documentation(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Tags First\n"
                       "    [Tags]    restart\n"
                       "    [Documentation]    Verify that continuation lines survive.\n"
                       "    ...    Why line. Fulfills OCPSTRAT-2899 AC #1\n"
                       "    Log    x\n")
        _, out = run_checker(p)
        self.assertIn("pass  [C1]", out)

    def test_comment_line_is_not_a_test_name(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "# section one\n"
                       "Verify Real Test\n"
                       "    [Documentation]    Verify that comments are skipped.\n"
                       "    Log    x\n")
        _, out = run_checker(p)
        self.assertEqual(out.count("[C1]"), 1)

    def test_empty_documentation_after_tags(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Empty Doc Routing\n"
                       "    [Tags]    restart\n"
                       "    [Documentation]\n"
                       "    Log    keyword\n"
                       "    ...    body continuation is not documentation\n")
        _, out = run_checker(p)
        self.assertNotIn("body continuation is not documentation", out)

    def test_multi_ac_marker(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Both ACs\n"
                       "    [Documentation]    Verify that both count. Fulfills OCPSTRAT-2899 AC #1 and AC #2\n"
                       "    Log    x\n")
        _, out = run_checker("--ticket", "OCPSTRAT-2899", "--ticket-acs", "3", p)
        self.assertIn("AC #3", out)  # only #3 flagged as a gap

    def test_case_insensitive_marker(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Case\n"
                       "    [Documentation]    Verify that case folds. fulfills ocpstrat-2899 ac #1\n"
                       "    Log    x\n")
        _, out = run_checker("--ticket", "OCPSTRAT-2899", "--ticket-acs", "1", p)
        self.assertNotIn("no test claims it", out)  # covered, no gap

    def test_self_marker_in_title_and_doc_is_not_a_duplicate(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Renewal AC1\n"
                       "    [Documentation]    Verify that renewal works. Fulfills OCPSTRAT-2899 AC #1\n"
                       "    Log    x\n")
        _, out = run_checker(p)
        self.assertNotIn("duplicate suspect", out)


class GinkgoExtraction(CheckerCase):
    def test_labels_with_trailing_comma(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("should recover", Label("ocpedge-3272", "ac-1",), func() {})\n')
        _, out = run_checker("--ticket", "OCPEDGE-3272", "--ticket-acs", "1", p)
        self.assertNotIn("no test claims it", out)

    def test_raw_string_title(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It(`should recover from raw string`, func() {})\n')
        _, out = run_checker(p)
        self.assertIn("should recover from raw string", out)

    def test_unicode_title_survives(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("should handle café in titles", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("café", out)
        self.assertNotIn("Ã©", out)

    def test_commented_out_spec_excluded(self):
        p = self.write("t.go", 'package x\n'
                        '// g.It("should not count", Label("ocpedge-1", "ac-1"), func() {})\n'
                        'var _ = g.It("should count", func() {})\n')
        _, out = run_checker(p)
        self.assertEqual(out.count("[C1]"), 1)

    def test_url_slashes_survive_comment_stripping(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("should GET https://example.test succeeds", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("https://example.test", out)

    def test_title_containing_func_paren(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("should parse func() calls", Label("ocpedge-3272", "ac-2"), func() {})\n')
        _, out = run_checker(p)
        self.assertIn("should parse func() calls", out)
        self.assertIn("OCPEDGE-3272 AC #2", out)

    def test_same_title_twice_keeps_own_labels(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("should recover", Label("ocpedge-1", "ac-1"), func() {})\n'
                        'var _ = g.It("should recover", Label("ocpedge-2", "ac-2"), func() {})\n')
        _, out = run_checker(p)
        self.assertIn("OCPEDGE-1 AC #1", out)
        self.assertIn("OCPEDGE-2 AC #2", out)

    def test_preceding_comment_markers(self):
        p = self.write("t.go", 'package x\n'
                        '// OCPEDGE-3272 AC 1\n'
                        'var _ = g.It("should inherit from comment", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("OCPEDGE-3272 AC #1", out)

    def test_adjacent_spec_does_not_inherit(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("first spec", func() {})\n'
                        'var _ = g.It("second spec", func() {})\n')
        _, out = run_checker(p)
        self.assertEqual(out.count("no traceability marker"), 2)

    def test_describe_table_entries_counted(self):
        p = self.write("t.go", 'package x\n'
                        'var _ = g.Entry("should handle table entry", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("should handle table entry", out)

    def test_legacy_test_id_recognized(self):
        # Zero Label() occurrences in origin or openshift-tests-private as
        # of 2026-12-10 (Kasturi-style repo check); this is the real,
        # dominant convention in openshift-tests-private (55% of tests)
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("Author:dpunia-ConnectedOnly-Medium-10969-Create clusterip service", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("test-id #10969", out)
        self.assertNotIn("no traceability marker", out)

    def test_ported_test_with_no_marker_still_a_gap(self):
        # test-porter strips the legacy ID when porting to origin and
        # substitutes nothing — a post-port test with no marker is a real
        # C2 gap, not a false negative to suppress
        p = self.write("t.go", 'package x\n'
                        'var _ = g.It("[OTP] ported test with no marker", func() {})\n')
        _, out = run_checker(p)
        self.assertIn("no traceability marker", out)


class ShellExtraction(CheckerCase):
    def test_single_quoted_names(self):
        p = self.write("s.sh", "#!/bin/bash\n# Verify that quoting works.\npass 'recovery works'\n")
        _, out = run_checker(p)
        self.assertIn("recovery works", out)

    def test_commented_check_excluded(self):
        p = self.write("s.sh", "#!/bin/bash\n# Verify that comments skip.\n"
                        "# pass 'not a check'\npass 'real check'\n")
        _, out = run_checker(p)
        self.assertNotIn("not a check", out)
        self.assertIn("real check", out)

    def test_pass_fail_same_name_one_check(self):
        p = self.write("s.sh", "#!/bin/bash\n# Verify that branches fold.\n"
                        'if true; then pass "recovery"; else fail "recovery"; fi\n')
        _, out = run_checker(p)
        self.assertIn("1 tests checked", out)  # one logical check, not two

    def test_phantom_manifest_entry_fails(self):
        p = self.write("s.sh", "#!/bin/bash\n# Verify that phantoms fail.\npass 'real'\n")
        self.write("s.trace.json", json.dumps(
            {"checks": {"real": {"ticket": "T-1", "ac": 1},
                        "phantom": {"ticket": "T-1", "ac": 2}}}))
        rc, out = run_checker(p)
        self.assertEqual(rc, 1)
        self.assertIn("does not exist in the script", out)

    def test_fractional_ac_rejected(self):
        p = self.write("s.sh", "#!/bin/bash\n# Verify that fractions fail.\npass 'check'\n")
        self.write("s.trace.json", json.dumps(
            {"checks": {"check": {"ticket": "T-1", "ac": 1.5}}}))
        rc, out = run_checker(p)
        self.assertEqual(rc, 1)
        self.assertIn("not an integer", out)


class CliBehaviour(CheckerCase):
    def test_nonexistent_path_fails(self):
        rc, out = run_checker(os.path.join(self.path, "nope.robot"))
        self.assertEqual(rc, 1)
        self.assertIn("does not exist", out)

    def test_empty_directory_fails(self):
        rc, out = run_checker(self.path)
        self.assertEqual(rc, 1)
        self.assertIn("no test files could be checked", out)

    def test_overlapping_paths_yield_once(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Once\n"
                       "    [Documentation]    Verify that dedup works. Fulfills T-1 AC #1\n"
                       "    Log    x\n")
        _, out = run_checker(p, self.path)
        self.assertIn("1 tests checked", out)  # the file is not counted twice

    def test_duplicate_pair_members_only(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Unrelated Shares\n"
                       "    [Documentation]    Verify unrelated. Fulfills OCPT-100 AC #1\n"
                       "    Log    x\n\n"
                       "Verify Renewal Updates Certificates\n"
                       "    [Documentation]    Verify renewal certificates. Fulfills OCPT-100 AC #1\n"
                       "    Log    x\n\n"
                       "Verify Renewal Updates Certificate Material\n"
                       "    [Documentation]    Verify renewal material. Fulfills OCPT-100 AC #1\n"
                       "    Log    x\n")
        rc, out = run_checker(p)
        self.assertIn("duplicate suspect", out)
        self.assertIn("confirm intentional", out)  # the unrelated one warns

    def test_ci_window_declared(self):
        p = self.write("t.robot", "*** Test Cases ***\n"
                       "Verify Window\n"
                       "    [Documentation]    Verify that windows print.\n"
                       "    Log    x\n")
        _, out = run_checker("--ci-window", "30", p)
        self.assertIn("CI scenario window declared: 30 minutes", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
