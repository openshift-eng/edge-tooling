"""Git operations via subprocess.

All git commands run against the MicroShift repository. On first use,
the repo is cloned into _output/microshift (relative to the edge-tooling
repo root). Subsequent calls fetch updates instead of re-cloning.
"""

import base64
import contextlib
import fcntl
import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)

MICROSHIFT_REMOTE = "https://github.com/openshift/microshift.git"
_microshift_dir = None
_gh_username = None


def _get_edge_tooling_root():
    """Return the edge-tooling repository root directory."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def ensure_microshift_repo():
    """Ensure a local clone of the MicroShift repository exists.

    Clones into _output/microshift on first call, fetches on subsequent
    calls. The path is cached for the lifetime of the process.

    Returns:
        str: Absolute path to the MicroShift repo clone.
    """
    global _microshift_dir
    if _microshift_dir and os.path.isdir(_microshift_dir):
        return _microshift_dir

    output_dir = os.path.join(_get_edge_tooling_root(), "_output", "microshift")

    # Serialize clone initialization and fetching: concurrent workers
    # (or processes) checking/creating the same clone would race — two
    # clones into one directory corrupt it.
    with clone_mutation_lock():
        if os.path.isdir(os.path.join(output_dir, ".git")):
            logger.info("Updating MicroShift repo at %s...", output_dir)
            subprocess.run(
                ["git", "fetch", "--all", "--tags", "--prune"],
                cwd=output_dir, capture_output=True, text=True,
            )
        else:
            logger.info("Cloning MicroShift repo to %s...", output_dir)
            os.makedirs(os.path.dirname(output_dir), exist_ok=True)
            subprocess.run(
                ["git", "clone", "--filter=blob:none", MICROSHIFT_REMOTE, output_dir],
                capture_output=True, text=True, check=True,
            )

    _microshift_dir = output_dir
    return _microshift_dir


def get_gh_username():
    """Get the authenticated GitHub user's login name.

    Returns:
        str: GitHub username.

    Raises:
        RuntimeError: If gh CLI is not authenticated, or authenticated as
            a GitHub App installation (bots have no user identity).
    """
    global _gh_username
    if _gh_username:
        return _gh_username

    result = subprocess.run(
        ["gh", "api", "user", "-q", ".login"],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(
            "Could not determine GitHub username. "
            "Ensure 'gh' is authenticated: gh auth login"
        )
    _gh_username = result.stdout.strip()
    return _gh_username


def gh_identity():
    """Classify the gh CLI authentication.

    Returns:
        ("user", login) for a user token, ("bot", None) for a GitHub App
        installation token, or ("unknown", reason) when the lookup
        failed for any other reason (network error, bad credentials,
        gh missing).

    A failed lookup is never treated as a bot: only the integration
    identity error positively identifies an App installation, and
    misclassifying a transient failure would push directly to the
    upstream repository.
    """
    try:
        result = subprocess.run(
            ["gh", "api", "user", "-q", ".login"],
            capture_output=True, text=True,
        )
    except OSError as exc:
        return "unknown", f"could not launch gh: {exc}"
    if result.returncode == 0 and result.stdout.strip():
        return "user", result.stdout.strip()
    detail = (result.stderr.strip() or result.stdout.strip()
              or f"exit {result.returncode}")
    if "not accessible by integration" in detail.lower():
        return "bot", None
    return "unknown", detail


@contextlib.contextmanager
def clone_mutation_lock():
    """Serialize branch mutations in the shared MicroShift clone.

    Concurrent workers (threads in one executor run, or separate
    processes) share a single clone; interleaved checkout/commit/push
    sequences would commit and push one version's branch onto another's.
    The flock is released automatically if the holder dies.
    """
    lock_path = os.path.join(_get_edge_tooling_root(), "_output",
                             "microshift-clone.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        fh.close()


def ensure_fork_remote():
    """Ensure the user's GitHub fork is configured as a git remote.

    Uses the authenticated GitHub user's login to add a remote
    pointing to their fork of MicroShift (github.com/{user}/microshift).

    Returns:
        str: Remote name (the GitHub username).
    """
    username = get_gh_username()
    repo_dir = ensure_microshift_repo()

    result = subprocess.run(
        ["git", "remote", "get-url", username],
        cwd=repo_dir, capture_output=True, text=True,
    )
    fork_url = f"https://github.com/{username}/microshift.git"
    if result.returncode == 0:
        if result.stdout.strip() == fork_url:
            return username
        logger.info("Updating fork remote '%s' URL...", username)
        subprocess.run(
            ["git", "remote", "set-url", username, fork_url],
            cwd=repo_dir, capture_output=True, text=True, check=True,
        )
        return username

    logger.info("Adding fork remote '%s'...", username)
    subprocess.run(
        ["git", "remote", "add", username, fork_url],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    return username


def get_repo_root():
    """Return the MicroShift repository root directory.

    Returns:
        str: Absolute path to the MicroShift repo clone.
    """
    return ensure_microshift_repo()


def _sanitize(text, token):
    """Strip an embedded credential from git output before it is logged."""
    return text.replace(token, "***") if token else text


def pr_head_arg(username, branch):
    """The ``gh pr create --head`` value: a user fork, or a same-repo branch."""
    return f"{username}:{branch}" if username else branch


def _bot_push_env(token):
    """Git environment authenticating a bot push via an HTTP header.

    The token is passed through git's environment-based configuration
    (``GIT_CONFIG_*``, git >= 2.31) as an ``http.extraheader`` basic
    credential — the documented GitHub App mechanism. It therefore never
    appears in process arguments, in the repository's ``.git/config``,
    or in exception text, and the push target stays a clean,
    credential-free URL.
    """
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    # Strip inherited tracing variables: GIT_CURL_VERBOSE would print
    # the AUTHORIZATION header, and GIT_TRACE* can log credential-
    # bearing values. GIT_TRACE_REDACT is belt-and-braces in case a
    # trace is re-enabled some other way.
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("GIT_TRACE") and k != "GIT_CURL_VERBOSE"
    }
    env.update(
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="http.extraheader",
        GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}",
        GIT_TRACE_REDACT="1",
    )
    return env


def push_branch(branch):
    """Push a release-testing branch and return the gh ``--head`` value.

    Humans push to their fork (``username:branch``). Bots — GitHub App
    installation tokens — have no ``gh api user`` identity and cannot
    own forks, so the branch is pushed directly to openshift/microshift,
    authenticated via the environment (see ``_bot_push_env``); the PR
    then uses the same-repo branch, the same approach as the MicroShift
    auto-rebase automation.

    Returns:
        str: the ``--head`` argument for ``gh pr create``.

    Raises:
        RuntimeError: On push failure or missing authentication.
    """
    repo_dir = ensure_microshift_repo()
    identity, detail = gh_identity()

    if identity == "user":
        username = detail
        remote = ensure_fork_remote()
        result = subprocess.run(
            ["git", "push", remote, branch],
            cwd=repo_dir, capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"git push to fork failed: {result.stderr.strip()}")
        return f"{username}:{branch}"

    if identity != "bot":
        # A transient gh failure is not a bot identity: refuse to push
        # rather than push directly to the upstream repository.
        raise RuntimeError(
            f"Cannot determine the GitHub identity ({detail}); refusing "
            "to push a release-testing branch")

    token = (os.environ.get("GH_TOKEN")
             or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        raise RuntimeError(
            "Not authenticated as a user and GH_TOKEN/GITHUB_TOKEN is not "
            "set; cannot push a release-testing branch")

    result = subprocess.run(
        ["git", "push", MICROSHIFT_REMOTE, branch],
        cwd=repo_dir, capture_output=True, text=True,
        env=_bot_push_env(token),
    )
    if result.returncode != 0:
        # Redact both credential forms: the raw token and the base64
        # value embedded in the Authorization header.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        msg = result.stderr.replace(token, "***").replace(basic, "***")
        raise RuntimeError("git push to the repository failed: " + msg)
    return branch


def list_release_branches():
    """List active release-X.Y branches from the remote.

    Returns:
        list[str]: Minor versions sorted descending, e.g., ["5.1", "5.0", "4.22", ...].
    """
    repo = ensure_microshift_repo()
    result = subprocess.run(
        ["git", "branch", "-r", "--list", "origin/release-[45].*"],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0:
        logger.warning("git branch -r failed: %s", result.stderr.strip())
        return []

    # Match only X.Y branches (not feature branches like 4.21-common-versions-update).
    # Filter to 4.14+ — MicroShift GA'd at 4.14, older branches have no MicroShift builds.
    pattern = re.compile(r"origin/release-([45]\.\d+)$")
    versions = []
    for line in result.stdout.strip().split("\n"):
        match = pattern.search(line.strip())
        if match:
            v = match.group(1)
            parts = v.split(".")
            if parts[0] == "4" and int(parts[1]) < 14:
                continue
            versions.append(v)

    versions.sort(key=lambda v: [int(x) for x in v.split(".")], reverse=True)
    return versions


def get_release_date(version):
    """Get the release date for a version from git tags.

    Tags follow the format: X.Y.Z-YYYYMMDDHHMMSS.p0

    Args:
        version: Version string, e.g., "4.21.7".

    Returns:
        str or None: Date in YYYY-MM-DD format, or None if not found.
    """
    repo = ensure_microshift_repo()
    result = subprocess.run(
        ["git", "tag", "-l", f"{version}-*"],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None

    # Take the latest tag for this version
    tags = result.stdout.strip().split("\n")
    tags.sort(reverse=True)
    tag = tags[0]

    # Extract date from tag: 4.21.7-202603230928.p0 → 2026-03-23
    match = re.search(rf"{re.escape(version)}-(\d{{4}})(\d{{2}})(\d{{2}})", tag)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def fetch_branch(branch):
    """Run 'git fetch origin <branch>'.

    Args:
        branch: Branch name, e.g., "release-4.21".

    Returns:
        bool: True on success, False on failure.
    """
    repo = ensure_microshift_repo()
    result = subprocess.run(
        ["git", "fetch", "origin", branch],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0:
        logger.warning("git fetch origin %s failed: %s", branch, result.stderr.strip())
        return False
    return True


def find_version_tag(version):
    """Find the git tag for a given version.

    Tags follow the format: X.Y.Z-YYYYMMDDHHMMSS.p0

    Args:
        version: Version string, e.g., "4.18.36".

    Returns:
        str or None: The latest tag for the version, or None if not found.
    """
    repo = ensure_microshift_repo()
    result = subprocess.run(
        ["git", "tag", "-l", f"{version}-*"],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None

    tags = result.stdout.strip().split("\n")
    tags.sort(reverse=True)
    return tags[0]


def find_nearest_version_tag(minor_version, max_z):
    """Find the nearest available version tag, searching from max_z down.

    When the exact tag for a version doesn't exist (e.g., ART hasn't pushed
    it yet), this tries previous z-stream versions until it finds one.

    Args:
        minor_version: e.g., "4.21".
        max_z: Starting z-stream number to search from, e.g., 11.

    Returns:
        tuple[str, str] or tuple[None, None]: (version, tag) if found.
    """
    for z in range(max_z, -1, -1):
        version = f"{minor_version}.{z}"
        tag = find_version_tag(version)
        if tag:
            return version, tag
    return None, None


def build_revision_range(branch, since_version=None, since_commit=None):
    """Build a git revision range for log/diff commands.

    Resolves the best available range base: version tag first, then
    since_commit hash, then the full branch.

    Args:
        branch: Branch name, e.g., "release-4.21".
        since_version: Version string to look up a tag for, or None.
        since_commit: Git commit hash fallback when no tag exists.

    Returns:
        str: Revision range, e.g., "tag..origin/branch" or "origin/branch".
    """
    tag = find_version_tag(since_version) if since_version else None
    if tag:
        return f"{tag}..origin/{branch}"
    if since_commit:
        return f"{since_commit}..origin/{branch}"
    logger.warning("No tag or commit baseline for %s — using full branch history", branch)
    return f"origin/{branch}"


def verify_commit_exists(commit_hash):
    """Check if a commit hash exists in the local MicroShift clone.

    Args:
        commit_hash: Short or full git commit hash.

    Returns:
        bool: True if the commit exists.
    """
    repo = ensure_microshift_repo()
    result = subprocess.run(
        ["git", "cat-file", "-t", commit_hash],
        cwd=repo, capture_output=True, text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "commit"


def commits_since(branch, since_version, since_commit=None):
    """Get commits on origin/<branch> since a version tag or commit.

    Uses a tag-based range (tag..origin/branch) to count only commits
    after the specified version, rather than a time-based --since filter.
    Falls back to since_commit if provided and no tag is found.

    Args:
        branch: Branch name, e.g., "release-4.21".
        since_version: Version string, e.g., "4.18.36", or None to get
            all commits on the branch.
        since_commit: Git commit hash to use as range base when the
            version tag is unavailable.

    Returns:
        list[dict]: Each dict has keys: sha, subject, date.
    """
    revision = build_revision_range(branch, since_version, since_commit)

    repo = ensure_microshift_repo()
    result = subprocess.run(
        [
            "git", "log", revision,
            "--format=%H%x00%s%x00%ai",
        ],
        cwd=repo, capture_output=True, text=True,
    )
    if result.returncode != 0:
        logger.warning("git log origin/%s failed: %s", branch, result.stderr.strip())
        return []

    commits = []
    for line in result.stdout.strip().split("\n"):
        if not line:
            continue
        parts = line.split("\x00", 2)
        if len(parts) == 3:
            commits.append({
                "sha": parts[0][:12],
                "subject": parts[1],
                "date": parts[2].split(" ")[0],
            })

    return commits
