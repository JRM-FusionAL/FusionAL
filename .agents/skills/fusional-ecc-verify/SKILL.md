---
name: fusional-ecc-verify
description: Verify FusionAL code and dependency changes before a PR or BB worker handoff. Use for build, type, lint, test, defensive review, and change-specific verification.
---

# Verify a FusionAL change

Adapted from [ECC verification-loop v2.2.3](https://github.com/affaan-m/ECC/blob/93f9f6154d164ccb9f4dc38858a2bc2d5dcab222/skills/verification-loop/SKILL.md). See [MIT license](LICENSE).

1. Inspect the relevant diff and record the base and head revisions when available. Review changed paths for unintended behavior, missing error handling, and regressions.
2. Identify the actual runtime and dependency manifest for each changed path. Read `.github/workflows/ci.yml` for the current checks. Core CI installs from `core/requirements.txt`; a change to the root `requirements.txt` needs separate verification. Use an isolated environment for dependency installs and test the affected import or behavior.
3. Run applicable project build, type, lint, and test checks. For Python core changes, CI uses Ruff, MyPy, and pytest. Prefer targeted offline checks first and run broader checks when dependencies and services are available. Use the real target build when the change affects packaging. If a check needs Docker, a running service, or credentials, report whether it was exercised.
4. Review the changed code for defensive regressions such as accidental secret exposure, unsafe defaults, and weakened authorization. Use existing scanners when applicable. Report findings without printing secret values.
5. Return the evidence below. Compare failures against the base when practical. Record live verification separately when the task requires it and access is authorized.

| Evidence | Include |
|---|---|
| Revision | Base and head SHAs, or the working tree state |
| Verification | Commands, pass/fail/skipped, test counts, and coverage when collected |
| Findings | Regressions, baseline failures, and unverified behavior |
| Target | Environment and observed result when applicable |
| Cost | Elapsed time and model usage when measured |
