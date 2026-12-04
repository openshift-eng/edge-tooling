"""Unit tests for lib.jira_client module."""

import sys
import os
import unittest
from unittest.mock import patch, MagicMock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.jira_client import (  # noqa: E402
    enrich_ocpbugs, search_cve_tickets, find_microshift_component_cves,
)


def _mock_issue(key, summary, status, resolution="", labels=None):
    """Build a Jira issue dict matching the REST API shape."""
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "status": {"name": status},
            "resolution": {"name": resolution} if resolution else None,
            "labels": labels or [],
            "issuetype": {"name": "Bug"},
            "priority": {"name": "Major"},
        },
    }


class TestEnrichOcpbugs(unittest.TestCase):

    @patch.dict(os.environ, {"JIRA_API_TOKEN": "", "JIRA_USERNAME": ""})
    def test_no_auth_returns_none(self):
        result = enrich_ocpbugs(["OCPBUGS-1"])
        self.assertIsNone(result)

    def test_empty_keys_returns_empty(self):
        result = enrich_ocpbugs([])
        self.assertEqual(result, {})

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_release_required_label(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-100", "etcd restart bug", "Closed",
                        resolution="Done", labels=["release-required"]),
        ]
        result = enrich_ocpbugs(["OCPBUGS-100"])
        self.assertEqual(result["OCPBUGS-100"]["release_action"], "release_required")
        self.assertEqual(result["OCPBUGS-100"]["status"], "Closed")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_release_not_required_label(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-200", "minor cleanup", "Closed",
                        resolution="Done", labels=["release-not-required"]),
        ]
        result = enrich_ocpbugs(["OCPBUGS-200"])
        self.assertEqual(result["OCPBUGS-200"]["release_action"],
                         "release_not_required")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_unlabeled_verified_infers_release_required(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-300", "unlabeled bug", "Verified"),
        ]
        result = enrich_ocpbugs(["OCPBUGS-300"])
        self.assertEqual(result["OCPBUGS-300"]["release_action"],
                         "release_required")
        self.assertEqual(result["OCPBUGS-300"]["release_action_source"],
                         "status")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_unlabeled_unresolved_needs_review(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-301", "still open", "ON_QA"),
        ]
        result = enrich_ocpbugs(["OCPBUGS-301"])
        self.assertEqual(result["OCPBUGS-301"]["release_action"],
                         "needs_review")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_unlabeled_closed_without_fix_needs_review(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-302", "not actually broken", "Closed",
                        resolution="Not a Bug"),
        ]
        result = enrich_ocpbugs(["OCPBUGS-302"])
        self.assertEqual(result["OCPBUGS-302"]["release_action"],
                         "needs_review")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_label_overrides_status_inference(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-303", "verified but not worth shipping",
                        "Verified", labels=["release-not-required"]),
        ]
        result = enrich_ocpbugs(["OCPBUGS-303"])
        self.assertEqual(result["OCPBUGS-303"]["release_action"],
                         "release_not_required")
        self.assertEqual(result["OCPBUGS-303"]["release_action_source"],
                         "label")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_jira_search_fails_returns_none(self, mock_search):
        mock_search.return_value = None
        result = enrich_ocpbugs(["OCPBUGS-1"])
        self.assertIsNone(result)


class TestSearchCveTickets(unittest.TestCase):

    @patch.dict(os.environ, {"JIRA_API_TOKEN": "", "JIRA_USERNAME": ""})
    def test_no_auth_returns_none(self):
        result = search_cve_tickets(["CVE-2026-1111"])
        self.assertIsNone(result)

    def test_empty_ids_returns_empty(self):
        result = search_cve_tickets([])
        self.assertEqual(result, {})

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_finds_microshift_tracker(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-500",
                        "CVE-2026-9999 openshift4/microshift-bootc-rhel9: ...",
                        "Closed", resolution="Done",
                        labels=["pscomponent:microshift-bootc", "CVE-2026-9999"]),
        ]
        result = search_cve_tickets(["CVE-2026-9999"], minor="4.22")
        self.assertIsNotNone(result["CVE-2026-9999"])
        self.assertEqual(result["CVE-2026-9999"]["key"], "OCPBUGS-500")
        self.assertEqual(result["CVE-2026-9999"]["resolution"], "Done")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_no_microshift_component_returns_none(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-600",
                        "CVE-2026-9999 openshift4/ose-console-rhel9: ...",
                        "Closed", resolution="Done",
                        labels=["pscomponent:ose-console"]),
        ]
        result = search_cve_tickets(["CVE-2026-9999"])
        self.assertIsNone(result["CVE-2026-9999"])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_no_results_returns_none_per_cve(self, mock_search):
        mock_search.return_value = []
        result = search_cve_tickets(["CVE-2026-1111"])
        self.assertIsNone(result["CVE-2026-1111"])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_search_failure_returns_error_dict(self, mock_search):
        mock_search.return_value = None
        result = search_cve_tickets(["CVE-2026-1111"])
        self.assertIn("error", result["CVE-2026-1111"])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_cve_not_in_summary_skipped(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-700",
                        "CVE-2026-OTHER some unrelated bug",
                        "Closed", resolution="Done",
                        labels=["pscomponent:microshift", "CVE-2026-9999"]),
        ]
        result = search_cve_tickets(["CVE-2026-9999"])
        self.assertIsNone(result["CVE-2026-9999"])


class TestFindMicroshiftComponentCves(unittest.TestCase):

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_status_derived_actions_record_source(self, mock_search):
        for status, resolution, expected in (
                ("Verified", "", "needs_review"),
                ("Closed", "Done", "release_required"),
                ("MODIFIED", "Done", "release_required"),
                ("MODIFIED", "", "needs_review")):
            with self.subTest(status=status, resolution=resolution):
                mock_search.return_value = [
                    _mock_issue("OCPBUGS-800",
                                "CVE-2026-1111 microshift: vuln", status,
                                resolution=resolution,
                                labels=["SecurityTracking",
                                        "pscomponent:microshift",
                                        "CVE-2026-1111"]),
                ]
                result = find_microshift_component_cves("4.22")
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["release_action"], expected)
                self.assertEqual(result[0].get("release_action_source"),
                                 "status")

    @patch.dict(os.environ, {"JIRA_API_TOKEN": "", "JIRA_USERNAME": ""})
    def test_no_auth_returns_none(self):
        result = find_microshift_component_cves("4.22")
        self.assertIsNone(result)

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_filters_non_microshift_pscomponent(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-800",
                        "CVE-2026-1111 openshift4/ose-console: vuln",
                        "Verified",
                        labels=["SecurityTracking", "pscomponent:ose-console",
                                "CVE-2026-1111"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_skips_not_a_bug_resolution(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-810",
                        "CVE-2026-2222 openshift4/microshift: vuln",
                        "Closed", resolution="Not a Bug",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-2222"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_skips_done_errata_resolution(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-820",
                        "CVE-2026-3333 openshift4/microshift: vuln",
                        "Closed", resolution="Done-Errata",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-3333"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_skips_in_progress_status(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-830",
                        "CVE-2026-4444 openshift4/microshift: vuln",
                        "In Progress",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-4444"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_verified_without_resolution_returns_needs_review(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-840",
                        "CVE-2026-5555 openshift4/microshift: vuln",
                        "Verified",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-5555"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["key"], "OCPBUGS-840")
        self.assertEqual(result[0]["release_action"], "needs_review")
        self.assertEqual(result[0]["cve_id"], "CVE-2026-5555")
        self.assertEqual(result[0]["source"], "component-cve")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_done_resolution_returns_release_required(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-850",
                        "CVE-2026-6666 openshift4/microshift: vuln",
                        "Closed", resolution="Done",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-6666"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["release_action"], "release_required")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_release_not_required_label_overrides_verified(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-860",
                        "CVE-2026-7777 openshift4/microshift: vuln",
                        "Verified",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "release-not-required",
                                "CVE-2026-7777"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["release_action"], "release_not_required")
        self.assertEqual(result[0]["release_action_source"], "label")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_release_required_label_overrides_early_status(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-870",
                        "CVE-2026-8888 openshift4/microshift: vuln",
                        "In Progress",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "release-required",
                                "CVE-2026-8888"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["release_action"], "release_required")
        self.assertEqual(result[0]["release_action_source"], "label")

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_verified_non_fix_resolution_returns_needs_review(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-880",
                        "CVE-2026-9999 openshift4/microshift: vuln",
                        "Verified", resolution="Won't Fix",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-9999"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["release_action"], "needs_review")
        self.assertEqual(result[0]["release_action_source"], "status")
        mock_search.return_value = [
            _mock_issue("OCPBUGS-860",
                        "CVE-2026-OTHER openshift4/microshift: wrong bug",
                        "Verified",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-7777"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_no_cve_label_skipped(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-870",
                        "CVE-2026-8888 openshift4/microshift: vuln",
                        "Verified",
                        labels=["SecurityTracking",
                                "pscomponent:microshift"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(result, [])

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_dedup_by_key(self, mock_search):
        issue = _mock_issue("OCPBUGS-880",
                            "CVE-2026-9999 openshift4/microshift: vuln",
                            "Verified",
                            labels=["SecurityTracking",
                                    "pscomponent:microshift",
                                    "CVE-2026-9999"])
        mock_search.return_value = [issue, issue]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_jira_search_fails_returns_none(self, mock_search):
        mock_search.return_value = None
        result = find_microshift_component_cves("4.22")
        self.assertIsNone(result)

    @patch("lib.jira_client._jira_search")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_unknown_status_returns_needs_review(self, mock_search):
        mock_search.return_value = [
            _mock_issue("OCPBUGS-890",
                        "CVE-2026-1010 openshift4/microshift: vuln",
                        "MODIFIED",
                        labels=["SecurityTracking",
                                "pscomponent:microshift",
                                "CVE-2026-1010"]),
        ]
        result = find_microshift_component_cves("4.22")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["release_action"], "needs_review")


class TestJiraSearch(unittest.TestCase):

    @staticmethod
    def _page(issues, is_last, token=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        body = {"issues": issues, "isLast": is_last}
        if token:
            body["nextPageToken"] = token
        resp.json.return_value = body
        return resp

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_single_page(self, mock_post):
        from lib.jira_client import _jira_search
        issues = [_mock_issue("OCPBUGS-1", "bug", "New")]
        mock_post.return_value = self._page(issues, is_last=True)
        result = _jira_search("project = OCPBUGS")
        self.assertEqual(result, issues)
        self.assertEqual(mock_post.call_count, 1)

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_follows_next_page_token_until_is_last(self, mock_post):
        from lib.jira_client import _jira_search
        page1 = [_mock_issue("OCPBUGS-1", "bug", "New")]
        page2 = [_mock_issue("OCPBUGS-2", "bug", "New")]
        mock_post.side_effect = [
            self._page(page1, is_last=False, token="cursor-1"),
            self._page(page2, is_last=True),
        ]
        result = _jira_search("project = OCPBUGS")
        self.assertEqual(result, page1 + page2)
        # The second request must carry the cursor.
        self.assertEqual(
            mock_post.call_args_list[1].kwargs["json"]["nextPageToken"],
            "cursor-1")

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_later_page_failure_returns_none(self, mock_post):
        from lib.jira_client import _jira_search
        failing = MagicMock()
        failing.status_code = 500
        failing.raise_for_status.side_effect = requests.HTTPError("500")
        mock_post.side_effect = [
            self._page([_mock_issue("OCPBUGS-1", "bug", "New")],
                       is_last=False, token="cursor-1"),
            failing,
        ]
        with self.assertLogs("lib.jira_client", level="WARNING"):
            result = _jira_search("project = OCPBUGS")
        self.assertIsNone(result)

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_missing_token_with_is_last_false_returns_none(self, mock_post):
        from lib.jira_client import _jira_search
        mock_post.return_value = self._page(
            [_mock_issue("OCPBUGS-1", "bug", "New")], is_last=False)
        with self.assertLogs("lib.jira_client", level="WARNING"):
            result = _jira_search("project = OCPBUGS")
        self.assertIsNone(result)

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_malformed_page_returns_none(self, mock_post):
        from lib.jira_client import _jira_search
        for body in (
            {"issues": "not-a-list"},          # issues not a list
            {"isLast": True},                  # issues field missing
            ["not", "an", "object"],           # page not an object
        ):
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            resp.json.return_value = body
            mock_post.return_value = resp
            with self.assertLogs("lib.jira_client", level="WARNING"):
                self.assertIsNone(_jira_search("project = OCPBUGS"))

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_explicit_empty_final_page_is_complete(self, mock_post):
        from lib.jira_client import _jira_search
        mock_post.return_value = self._page([], is_last=True)
        self.assertEqual(_jira_search("project = OCPBUGS"), [])

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_page_cap_returns_none(self, mock_post):
        from lib.jira_client import _jira_search
        # isLast never arrives: every page offers another cursor.
        page = self._page([_mock_issue("OCPBUGS-1", "bug", "New")],
                          is_last=False, token="cursor")
        mock_post.return_value = page
        with self.assertLogs("lib.jira_client", level="WARNING"):
            result = _jira_search("project = OCPBUGS", max_pages=3)
        self.assertIsNone(result)
        self.assertEqual(mock_post.call_count, 3)

    @patch("lib.jira_client.requests.post")
    @patch.dict(os.environ, {"JIRA_API_TOKEN": "tok", "JIRA_USERNAME": "user"})
    def test_auth_failure_returns_none(self, mock_post):
        from lib.jira_client import _jira_search
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_post.return_value = mock_resp
        result = _jira_search("project = OCPBUGS")
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
