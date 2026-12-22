#!/usr/bin/bash

set -euo pipefail

GH_TOKEN_VER="${GH_TOKEN_VER:-2.0.8}"
GH_TOKEN_SHA="${GH_TOKEN_SHA:-867d9ebf7dd18e67e2599f0f890f3f41b8673e88c4394a32a05476024c41ea0f}"
GH_TOKEN_RETRY_COUNT="${GH_TOKEN_RETRY_COUNT:-3}"
GCLOUD_VERSION="${GCLOUD_VERSION:-567.0.0}"
GCLOUD_SHA256="${GCLOUD_SHA256:-bd5afc0d249609cb40d45f665209190fdd38b9937954291b8f9ae54206c75d83}"
GCLOUD_RETRY_COUNT="${GCLOUD_RETRY_COUNT:-3}"
MARKDOWNLINT_VERSION="${MARKDOWNLINT_VERSION:-0.40.0}"
VALE_VERSION="${VALE_VERSION:-3.29.0}"
VALE_SHA256="${VALE_SHA256:-00356ae1bacd1160aa415664f3ed0d34ce9ef5319c61d31123a97366ea1a2f64}"
VALE_RETRY_COUNT="${VALE_RETRY_COUNT:-3}"
VALE_REDHAT_STYLES_COMMIT="${VALE_REDHAT_STYLES_COMMIT:-7ca85eb26dac3179a656cd4182ac010bd828f81a}"
VALE_REDHAT_STYLES_SHA256="${VALE_REDHAT_STYLES_SHA256:-40fc62277a74414559155f1cb12f40e446831a3c9d3fecd6b0d001bfd6c60cef}"
MARKDOWNLINT_CLI2_VERSION="${MARKDOWNLINT_CLI2_VERSION:-0.24.2}"
# Formatters pinned too: an unpinned formatter release can require a newer markdownlint-cli2
# and break the install (ERESOLVE). Keep in sync with scripts/lint-markdown.sh.
MARKDOWNLINT_FORMATTER_JSON_VERSION="${MARKDOWNLINT_FORMATTER_JSON_VERSION:-0.0.10}"
MARKDOWNLINT_FORMATTER_PRETTY_VERSION="${MARKDOWNLINT_FORMATTER_PRETTY_VERSION:-0.0.10}"
MARKDOWNLINT_FORMATTER_JUNIT_VERSION="${MARKDOWNLINT_FORMATTER_JUNIT_VERSION:-0.0.15}"
OPENCODE_VERSION="${OPENCODE_VERSION:-2.4.3}"
OPENCODE_SHA256="${OPENCODE_SHA256:-802cd5f4e1a974380b3cb2fa6c2f087374fd1f0ec971891ab694d45389ba7ae0}"
OPENCODE_RETRY_COUNT="${OPENCODE_RETRY_COUNT:-3}"

retry_command() {
  local max_attempts="$1"
  shift
  local attempt=1

  until "$@"; do
    if [ "${attempt}" -ge "${max_attempts}" ]; then
      echo "Command failed after ${attempt} attempts: $*" >&2
      return 1
    fi
    echo "Attempt ${attempt}/${max_attempts} failed, retrying..." >&2
    sleep $((attempt * 2))
    attempt=$((attempt + 1))
  done
}

install_gh_token() {
  retry_command "${GH_TOKEN_RETRY_COUNT}" \
    curl -sSL --connect-timeout 10 --max-time 120 --fail \
      "https://github.com/Link-/gh-token/releases/download/v${GH_TOKEN_VER}/linux-amd64" \
      -o /usr/local/bin/gh-token

  echo "${GH_TOKEN_SHA}  /usr/local/bin/gh-token" | sha256sum -c -
  chmod +x /usr/local/bin/gh-token
}

install_google_cloud_cli() {
  local gcloud_tarball="google-cloud-cli-${GCLOUD_VERSION}-linux-x86_64.tar.gz"
  local gcloud_url="https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/${gcloud_tarball}"
  local gcloud_archive="/tmp/${gcloud_tarball}"

  retry_command "${GCLOUD_RETRY_COUNT}" \
    curl -sSL --connect-timeout 10 --max-time 300 --fail \
      "${gcloud_url}" \
      -o "${gcloud_archive}"

  echo "${GCLOUD_SHA256}  ${gcloud_archive}" | sha256sum -c -
  rm -rf /opt/google-cloud-sdk
  tar -xzf "${gcloud_archive}" -C /opt
  /opt/google-cloud-sdk/install.sh --quiet --path-update false
  for bin in gcloud gcloud-crc32c gsutil; do
    if [ ! -f "/usr/local/bin/${bin}" ]; then
      ln -sf "/opt/google-cloud-sdk/bin/${bin}" "/usr/local/bin/${bin}"
    fi
  done
  rm -f "${gcloud_archive}"
}

install_python_tools() {
    # Alias python to python3 if not already set for convenience
    if ! command -v python >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
        ln -sf "$(command -v python3)" /usr/local/bin/python
        echo "Created python symlink to python3."
    fi

    echo "Installing Python package dependencies..."
    python3 -m pip install \
        'uv==0.11.6' \
        'matplotlib==3.9.4' \
        'awscli==1.46.3'
    echo "Python package dependencies installed."
}

install_opencode() {
  # OpenCode V2 CLI, installed from the npm registry tarball used by the
  # official installer (https://opencode.ai/v2/install). The linux-x64-baseline
  # build runs on CI machines without AVX2 support.
  local opencode_tarball="cli-linux-x64-baseline-${OPENCODE_VERSION}.tgz"
  local opencode_url="https://registry.npmjs.org/@opencode/cli-linux-x64-baseline/-/${opencode_tarball}"
  local opencode_archive="/tmp/${opencode_tarball}"
  local opencode_extract="/tmp/opencode-${OPENCODE_VERSION}"

  retry_command "${OPENCODE_RETRY_COUNT}" \
    curl -sSL --connect-timeout 10 --max-time 300 --fail \
      "${opencode_url}" \
      -o "${opencode_archive}"

  echo "${OPENCODE_SHA256}  ${opencode_archive}" | sha256sum -c -
  rm -rf "${opencode_extract}"
  mkdir -p "${opencode_extract}"
  tar -xzf "${opencode_archive}" -C "${opencode_extract}"
  mv "${opencode_extract}/package/bin/opencode" /usr/local/bin/opencode
  chmod 755 /usr/local/bin/opencode
  rm -rf "${opencode_archive}" "${opencode_extract}"
}

install_markdown_tools() {
  npm install -g \
    "markdownlint@v${MARKDOWNLINT_VERSION}" \
    "markdownlint-cli2@v${MARKDOWNLINT_CLI2_VERSION}" \
    "markdownlint-cli2-formatter-json@${MARKDOWNLINT_FORMATTER_JSON_VERSION}" \
    "markdownlint-cli2-formatter-pretty@${MARKDOWNLINT_FORMATTER_PRETTY_VERSION}" \
    "markdownlint-cli2-formatter-junit@${MARKDOWNLINT_FORMATTER_JUNIT_VERSION}"
}

cleanup_install_artifacts() {
  dnf clean all
  npm cache clean --force || true
  rm -rf /var/cache/dnf /root/.npm/_cacache
}

install_vale() {
  # Vale: local (offline) prose linter, used with the Red Hat documentation
  # style package. Grammar/typo checks in CI jobs must not call public web
  # APIs (LanguageTool's terms prohibit automated requests), so both the
  # binary and the styles are vendored into the image.
  # VALE_INSTALL_PREFIX defaults to /usr/local for image builds (root);
  # job pods run unprivileged and can point it at a writable location.
  local prefix="${VALE_INSTALL_PREFIX:-/usr/local}"
  mkdir -p "${prefix}/bin"
  retry_command "${VALE_RETRY_COUNT}" \
    curl -sSL --connect-timeout 10 --max-time 120 --fail \
      "https://github.com/errata-ai/vale/releases/download/v${VALE_VERSION}/vale_${VALE_VERSION}_Linux_64-bit.tar.gz" \
      -o /tmp/vale.tar.gz

  echo "${VALE_SHA256}  /tmp/vale.tar.gz" | sha256sum -c -
  tar -xzf /tmp/vale.tar.gz -C "${prefix}/bin" vale
  chmod +x "${prefix}/bin/vale"
  rm -f /tmp/vale.tar.gz

  # Red Hat documentation style package (the same ruleset openshift-docs
  # enforces), pinned by commit and checksum, vendored so jobs using vale
  # never need network access.
  retry_command "${VALE_RETRY_COUNT}" \
    curl -sSL --connect-timeout 10 --max-time 300 --fail \
      "https://api.github.com/repos/redhat-documentation/vale-at-red-hat/tarball/${VALE_REDHAT_STYLES_COMMIT}" \
      -o /tmp/vale-redhat-styles.tar.gz

  echo "${VALE_REDHAT_STYLES_SHA256}  /tmp/vale-redhat-styles.tar.gz" | sha256sum -c -
  rm -rf /tmp/vale-styles "${prefix}/share/vale/styles"
  mkdir -p /tmp/vale-styles "${prefix}/share/vale/styles"
  tar -xzf /tmp/vale-redhat-styles.tar.gz -C /tmp/vale-styles --strip-components=1
  cp -a /tmp/vale-styles/.vale/styles/. "${prefix}/share/vale/styles/"
  rm -rf /tmp/vale-styles /tmp/vale-redhat-styles.tar.gz
  echo "vale installed to ${prefix}/bin/vale, styles in ${prefix}/share/vale/styles"
}
