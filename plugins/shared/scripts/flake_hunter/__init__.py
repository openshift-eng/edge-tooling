"""Read-only scanner for presubmit failures on merged pull requests."""

DEFAULT_DAYS = 7
SCHEMA_VERSION = 6
SNAPSHOT_VERSION = 1
# A job whose failures repeat on the same tested commit within one PR.
FAILURE_THRESHOLD = 2

BUCKET = "test-platform-results-public"
GCS_API = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o"
GCS_BASE = f"https://storage.googleapis.com/{BUCKET}"
PROW_VIEW = f"https://prow.ci.openshift.org/view/gs/{BUCKET}"
REPOSITORIES = {
    "microshift": "openshift/microshift",
    "lvm-operator": "openshift/lvm-operator",
}
