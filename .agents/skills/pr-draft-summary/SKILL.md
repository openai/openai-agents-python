---
name: pr-draft-summary
description: Prepare a local PR title, branch and template-based description, including the merged source PR for Python/TypeScript alignment.
---

# PR Draft Summary

## When to trigger

Follow [AGENTS.md](../../../AGENTS.md#mandatory-skill-routing) after required review and verification, including uncommitted local work. Editorial changes alone preserve behavior, expectations and documented meaning. Honor explicit draft requests and implementation-kickoff even for repo-meta work. Respect explicit opt-outs and the release-specific handoff. A draft grants no Git or publishing authority.

## Establish the complete change

Reuse the verified handoff evidence when current. Collect missing inputs without asking the user:

1. Identify the intended PR target (default `origin/main`). A feature branch's tracking ref may already contain the patch. Use `git merge-base <target> HEAD` for patch ownership, `git log --oneline <base>..HEAD` for intent and `git diff --stat <base>` plus `git diff <base>` for the net tracked change including staged and unstaged edits. Inspect the diff even on a clean branch.
2. Check `git status -sb` and `git ls-files --others --exclude-standard`. Include task-owned new files separately. Exclude unrelated or operational files. If there is no net task change, report that and skip the draft.
3. Explain the original problem, complete outcome and material limitations. For compatibility claims reuse the latest release boundary from implementation-strategy or establish it there when needed. Keep unreleased churn out of migration guidance.
4. Use `git branch --show-current`. Keep an existing feature branch, including `issue-<number>`. On main or detached HEAD, suggest an unused `feat/<slug>`, `fix/<slug>` or `docs/<slug>` with a numeric suffix on collision. Never suggest `HEAD`.

## Attribute SDK alignment automatically

When this change ports or aligns behavior from a merged counterpart, cite the original PR in the description even if the user did not ask for a link. Check the request, linked issues, working notes, commit messages and handoff. If the number is missing, use a bounded read-only lookup in the counterpart repository by distinctive symbol or behavior and merge history. Verify repository, PR number, merged status and matching scope from reliable evidence. Reuse prior verification on regeneration.

For example, write `This pull request aligns retry handling with openai/openai-agents-js#1234.` Use the actual source number and describe any narrower scope or intentional difference. For the reverse direction use `openai/openai-agents-python#1234` in the JS repository. Apply the same rule to each distinct verified source. Keep attribution in Summary, separate from issue closure and same-repository takeover credit.

Similarity, an open PR or an ambiguous match cannot establish merged provenance. If the source cannot be verified, omit the unsupported claim and flag the gap outside the draft. Skip counterpart searches for unrelated work.

## Output

Return one English `markdown` block following [GitHub-ready Output](../../../AGENTS.md#github-ready-output) and the [current template](../../../.github/PULL_REQUEST_TEMPLATE/pull_request_template.md). Keep local diagnostics and required handoff status outside it. Start the summary with "This pull request <verb> ...". For a takeover, lead with "This pull request supersedes #123 and ...". Use a concise imperative title suitable for a commit subject.

Normalize issue and PR links to native `#123` and `owner/repo#123` references and check the literal block before returning it. A branch name is an issue hint. Use closing keywords only for an issue the change actually resolves. Keep verified `Fixes` or `Resolves` lines separate from attribution. Report actual checks and limitations. Copy the template's Checks section and mark only verified steps, leaving unrun or inapplicable steps unchecked. Do not equate an independent pass with running `/review`.

```markdown
# Pull Request Draft

## Branch name suggestion

<branch name>

## Title

<imperative title>

## Description

### Summary

This pull request <change, motivation and any verified alignment source>.

### Test plan

<checks, results and relevant limitations>

### Issue number

<verified issue relationship or N/A>

### Checks

<current template checklist with accurate status>
```
