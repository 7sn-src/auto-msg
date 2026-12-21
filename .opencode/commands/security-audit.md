---
description: Read-only security audit via the security-auditor subagent (secrets, auth, input, network, dependencies)
---

Use the `security-auditor` subagent to audit: `$ARGUMENTS`

Instructions for the main agent:
1. Scope: if arguments name files, a directory, a feature, or a concern, pass them; otherwise default to the whole project (`main.py`, `.gitignore`, `.env.example`, `requirements*.txt`, `config.yaml` structure, `.opencode/` config) excluding `.venv/`, caches, and `.env`.
2. Launch the `security-auditor` subagent. Tell it to load `security-and-hardening` and `py-security`, remain strictly read-only, never open `.env` or print secrets, and return severity-ordered findings (`Critical` > `High` > `Medium` > `Low` > `Info`) with `path:line`, evidence, realistic scenario, and concrete remediation, each marked Confirmed or Suspected. Ask it to check at minimum:
   - token lifecycle and logging (never logged/printed, generic error paths, third-party logger levels);
   - `TOKEN_SOURCE` strictness and fail-closed identity handling;
   - YAML/env/CLI input validation (safe loading, duplicate keys, ID/message bounds);
   - owner command authorization and reply handling;
   - retry/rate-limit/timeout bounds and cancellation behaviour;
   - dependency and supply-chain risk from `requirements*.txt` and `pip list` (read-only; do not install or run network scanners).
3. Verify the highest-severity findings yourself before reporting. Present confirmed findings first, then suspected items, then what was checked and found safe.
4. Do not modify code unless the user asks for remediation; if asked, fix confirmed issues minimally with tests and keep security behaviour covered by tests.
