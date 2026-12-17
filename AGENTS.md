# AGENTS.md

MIT-only add-on that gives LiteLLM OIDC UI-SSO and IdP-JWT API auth without enterprise code paths. Code, docs and commit
messages are in English.

## Commit messages

Format:

```
<summary>

- <change 1>
- <change 2>
```

Rules:

- Subject: just the summary, no type or scope prefix (no `feat:`, `fix:`, `docs:`, no `feat(<area>):`), no trailing
  period, at most 72 characters.
- Summary in English, imperative mood, capitalized: `Add`, `Update`, `Remove`, `Fix`, `Bump`.
- One blank line, then a bullet list (`- `), one bullet per logical change, each starting with a capitalized imperative
  verb and ending with a period.
- Put file names, modules, classes, functions, config keys and env vars in backticks: `littlessollm/asgi.py`,
  `CONFIG_FILE_PATH`, `/my-sso/*`.
- A version bump is its own bullet: `- Bump version to X.Y.Z.`
- Describe what the diff changes. Do not invent motivation, test results or deployment state.
- No emojis, no em dashes, no `Co-Authored-By` or other trailers, no closing remarks.
- Never copy secret values (tokens, passwords, private keys) or personal data (names, addresses, IPs, hostnames) from
  the diff into the message; name the variable or file instead.
- Output only the commit message, without a code fence.

Example:

```
Support Google routes in the parallel limit

- Count requests on the Google routes against the per-user parallel limit.
- Add tests for the new routes.
- Bump version to 0.0.11.
```

## Code

- Code comments: one line, only for constraints (what breaks, which version, which upstream bug), no em dashes.
- Ruff format and ruff check, mypy strict (`make prepare` or `make commit-checks` before committing).
- Markdown tables are column-aligned.
- Never put real credentials in this repo; secrets live in untracked `*.local.*` files (`repo_scripts/include.local.sh`)
  and git-crypt-protected paths, which are never printed.
