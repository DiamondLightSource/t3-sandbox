---
name: pr-super-cycle
description: Use for implementation and pull requests in t3-sandbox with T3 Code. Astra leads, a separate Astra writes each PR, and fresh Opus reviewers check the work before publication. Skip for discussion and read-only questions.
---

# PR super cycle

The owner reviews the PR. Once the owner asks for a PR, work through local
commits, review, fixes, push and PR creation without pausing for each step.
Respect any local-only limit. Merge only with separate, explicit approval.

Children follow their assigned role and start no children. All agents share
one jail, GitHub token and access to each other's logins. Never print, copy
or commit credentials. The jail lacks Podman. Report skipped checks and leave
host-dependent window and launcher tests to CI or an owner-started host session.

## Lead — Astra in the main thread

Agree the goal, exclusions and acceptance criteria with the owner. Give these
directly to both roles in their task prompts. Reference existing plans or issues
where useful. Children receive only their task. Include the skill path and role.

Check `orchestrator_capabilities` once per thread before using `delegate_task`.
Select the advertised provider and model for each role. If either is unavailable,
stop and tell the owner. Follow the task's `next` instructions without polling.

- Start one fresh Astra writer per PR with `role: implementation` and
  `isolation: worktree`. Fetch and check the base first. T3 starts from the
  parent's commit and omits uncommitted changes. Normally use current
  `origin/main`. Only run concurrent writers for independent work agreed with
  the owner, each in its own worktree.
- Start a fresh Opus child for every review with `role: review` and
  `isolation: shared`. Supply the writer's absolute worktree path, branch,
  base and exact head SHA. Omit the writer's rationale, your opinions and
  previous findings. Check the writer's HEAD and clean status before and after
  review. T3 does not enforce read-only access.

## Writer — Astra

Work on your own branch in the assigned worktree. The devcontainer sets a
shared Python environment. Set `UV_PROJECT_ENVIRONMENT="$PWD/.venv"` from
the worktree root, unset `VIRTUAL_ENV` and use `uv run` for project tools.
Keep the environment out of Git.

Implement the agreed scope, add relevant tests and docs, run checks and commit
in logical steps. Return the branch, worktree path, head SHA, check results,
untested behaviour and uncertainties. Leave publication to the lead.

## Reviewer — Opus

Work from the supplied writer path. Review the full diff with
`git diff BASE...HEAD` using the supplied revisions. Inspect every outgoing
commit, including messages and files removed by later commits, for secrets,
private data, debug debris or anything unsuitable for publication. Report
sensitive findings by location only.

Check that the change solves the right problem. Look for incorrect behaviour,
security risks, missing tests, duplication and misleading docs. You may run
checks. Do not edit, commit or post. For each finding give severity, file and
line, a concrete failure and whether it is confirmed or plausible. Say clearly
when there are no significant findings.

## Lead — settle and publish

1. Send accepted changes back to the writer in its existing thread. Handle
   small review fixes yourself when T3 requires it. Keep detailed implementation
   work in the writer thread. Record disproportionate edge cases under
   "Not handled". Take disputed findings to the owner with both views.
2. Run at least two independent Opus rounds before the first push. Review any
   changed head again, including rebases and CI fixes. Stop after four rounds
   if unresolved and report what remains. Never push a known secret, even in
   an intermediate commit. Clean the outgoing history and repeat review first.
3. Verify the branch still points to the reviewed SHA and checks cover it.
   Use T3's `pull_request_create` with the writer's branch as `head`. Include
   the purpose, relevant issue, checks and gaps, review fixes and remaining
   limitations. Keep sensitive details out of the PR.
4. The lead owns CI and PR discussion. Use `watch_pull_request` and end the
   turn while waiting. On wake, inspect checks and comments, address real
   failures through the same write and review process, and respond as
   authorised. Stop watching before handing back the green PR with its link,
   test gaps and any useful manual check.
5. On explicit merge approval, verify green checks and use
   `pull_request_merge` with `expectedHeadSha` set to the reviewed SHA.
   If the head changed, stop and review it again. After merge, clean up the
   cycle's branch and worktree if safe and update any relevant plan.
