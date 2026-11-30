# Working in this repo

Tee Time Finder is a private FastAPI app deployed as three Lambda functions: the
HTTP API, course discovery, and booking-page fingerprinting.
`docs/architecture.md` explains the split; `docs/development.md` covers local
setup.

## Checks

    venv/bin/python -m pytest
    venv/bin/python -m flake8 --max-line-length=100 --extend-ignore=E501,W503,F401 <files>
    venv/bin/python -m black <files>

## Rules

- Never push directly to `main`. Work on a feature branch, push it, and open a
  pull request. Treat GitHub branch protection as the final enforcement layer;
  do not bypass it with administrative or force pushes.
- For every pull request, start from the latest `main` and create a fresh
  branch with a unique, intent-revealing name (for example,
  `codex/custom-cognito-login` or `codex/fix-course-discovery-retry`). Do not
  reuse a previous PR's branch name.
- Before pushing commits, check whether the branch's pull request is already
  merged or closed. Never push new work to a merged PR branch; start a fresh
  branch from the latest `main` and open a new pull request instead.
- Search reaches a course through an engine adapter: a course is a row in
  `tee-time-finder-courses`, not a subclass. To make a newly discovered course
  searchable, follow `docs/provider-adapters.md`.
- Never commit credentials, tokens, session cookies or account details. Provider
  secrets live in Secrets Manager or an untracked `.env`.
- Respect each site's terms, robots policy and rate limits. Keep requests paced;
  set `min_interval_seconds` on a new engine.
- `golfnow` and `members-only` are terminal verdicts, not engines: they tell
  discovery to stop probing, and neither counts as an adapter gap.
- To tell what a worker actually did, read its CloudWatch log group: it logs one
  line per run, per confirmed booking and per fingerprint verdict.
- For live operations and troubleshooting, prefer connected MCP integrations for
  AWS, GitHub, and Cloudflare when available. GitHub is currently connected;
  AWS and Cloudflare connections must be configured in the Codex environment
  before using them. Never add MCP tokens, credentials, or connection details
  to this repository.
