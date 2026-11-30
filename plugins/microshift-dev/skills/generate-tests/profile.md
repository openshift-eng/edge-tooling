# MicroShift Profile

Target-specific facts for the generate-tests pipeline. `SKILL.md` defines the
target-agnostic flow; this file defines what that flow means for MicroShift.
Read this file before generating tests.

## Test Tree Layout

- Test suites: `test/suites/<category>/<feature-name>.robot`
  (kebab-case, lowercase; categories include `network`, `storage`, `backup`,
  `certificates`, `configuration*`, etc. — list the directory rather than
  assuming a fixed set)
- Keywords and resources: `test/resources/*.resource`
  (e.g. `common.resource`, `kubeconfig.resource`, `certificates.resource`)

## Keyword/Resource Discovery Rule

Do not rely on hardcoded keyword directories (the historical
`test/extended/util/*.robot` layout no longer exists). Instead:

1. Grep `test/resources/*.resource` for the keywords you need
2. Grep existing suites in the feature's `test/suites/<category>/` for usage
   patterns and importing conventions
3. Follow the import style already used by neighboring suites

## Validation Commands

Robot Framework and Robocop come from a venv built off `test/requirements.txt`
(Robocop additionally needs packages the requirements file does not install,
e.g. `click`, `typing_extensions`). From the repo's `test/` directory:

```bash
<venv>/bin/robot --dryrun --outputdir /tmp/rf-out suites/<category>/<file>.robot
<venv>/bin/robocop check suites/<category>/<file>.robot
<venv>/bin/robocop format --check --diff --no-overwrite suites/<category>/<file>.robot
```

All three must pass: the CI `verify` job runs both `robocop check` and
`robocop format --check` (robotidy); a lint-clean file can still fail
formatting (observed 2026-11-12: a `Catenate SEPARATOR=\n` line over the
formatter's line length failed `ci/prow/verify` while `check` was clean).
