---
trigger: always_on
---

# PR Push and Merge Policy (Two-Way vs. One-Way Doors)

Before pushing commits, opening a PR, or merging a PR, classify the change as either a **Two-Way Door** or a **One-Way Door**.

## Two-Way Doors (Auto-Push and Merge)
A change is a **Two-Way Door** if it is easily reversible with a standard `git revert` and causes no permanent side effects. Examples:
- Refactoring, UI/styling tweaks, documentation, tests, or internal logic changes.
- Adding new feature-flagged code or non-breaking additive endpoints.
- Dependency patch/minor updates that pass all tests and CI checks.

**Action:** Push the branch, open the PR, verify checks pass, and merge automatically without asking for confirmation.

## One-Way Doors (STOP and Warn)
A change is a **One-Way Door** if it is irreversible, destroys data, breaks external contracts, or is expensive/painful to undo once merged. Examples:
- Destructive database migrations (dropping tables/columns, altering data types in place).
- Changing public API contracts, auth/IAM policies, security rules, or billing/payment flows.
- Deleting production resources, modifying Terraform/IaC state destructively, or rewriting git history (`--force`).
- Exposing secrets, changing encryption keys, or altering compliance/audit logging.
- Making a private repository, branch, release, package, gist, or site public (public data is crawled and cached immediately; always audit working tree and full git history for secrets and personal info first).

**Action:** Do **NOT** push, merge, or publish. Stop immediately and present a warning using this exact structure in plain, non-jargon language:

1. **What this change does:** One or two simple sentences describing the action.
2. **Why it is a one-way door:** Clearly explain what makes it hard or impossible to undo.
3. **What it means for you (real-world impact):** Explain the concrete risk if something goes wrong (e.g., lost user data, downtime, broken integrations).
4. **Rollback path (if any):** State what it would take to undo if approved.
5. **Explicit confirmation:** Ask for a clear "yes" before proceeding.

## Under AgentRouter-Mac
When running as a router worker and hitting a **One-Way Door**, do not push, merge, or publish: hold with `agy finish --state NEEDS_INPUT` (concise decision block above `---` and the 5-point warning below) so the operator can reply "yes" into this run.
