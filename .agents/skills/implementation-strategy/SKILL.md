---
name: implementation-strategy
description: Choose supported scope and compatibility boundaries for SDK behavior changes; revisit when feedback changes the design.
---

# Implementation Strategy

## Workflow

Apply the [design principles](../../../AGENTS.md#design-principles) when choosing where the behavior belongs. Compare the cost of composing existing APIs correctly with the contract a new capability would add.

For example, if a generated link loses its fragment, check the source and what regeneration produces. Correct a bad source link or refresh stale output if that resolves the issue. If the transformation drops the fragment on valid input, fix it and verify that regeneration preserves the target. Avoid a downstream workaround that the next generation would overwrite.

1. Identify the surface you are changing or reviewing: released public API, unreleased branch-local API, internal helper, persisted schema, wire protocol, CLI/config/env surface, or docs/examples only.
2. When released compatibility is relevant, determine the latest release tag from `origin` first, falling back to local tags only when remote tags are unavailable. Reuse an already verified baseline within the task unless new release evidence or changed scope makes it stale:
   ```bash
   BASE_TAG="$(.agents/skills/final-release-review/scripts/find_latest_release_tag.sh origin 'v*' 2>/dev/null || git tag -l 'v*' --sort=-v:refname | head -n1)"
   echo "$BASE_TAG"
   ```
   Report a local-tag fallback as potentially stale.
3. Record the implementation scope contract below before coding.
4. Identify the nearest existing implementation pipeline and the functions, types, or modules that are the source of truth for each affected concern. Prefer adapting the required input into that pipeline over creating parallel schema, metadata, validation, naming, or execution machinery.
5. Before choosing the smallest coherent change, [check the decision at its point of use](#check-the-decision-at-its-point-of-use). Add compatibility machinery only for a required supported boundary.
6. Revisit only affected decisions when evidence changes scope, ownership, implementation shape or triggers a complexity reset. A new test for an unchanged rule can reuse the contract.
7. Before independent review, use focused results for the applicable effectiveness checks. Resolve gaps before freezing the diff.

## Implementation scope contract

Record these four items in the existing plan or working notes, and update them before widening or narrowing the implementation. A local fix can use one concise paragraph; mark unaffected dimensions as not applicable rather than inventing unsupported cases or creating another document:

1. **Required behavior:** The smallest user-visible scenario that must work.
2. **Compatibility requirements:** Supported released behavior or a durable boundary that must remain usable.
3. **Intentionally unsupported cases:** Nearby exclusions and any required rejection behavior. An exclusion alone does not require a new guard.
4. **Supported alternative:** An existing wrapper, override, adapter, configuration, or lower-level API; state `none` when absent.

If the intentionally unsupported cases cannot be stated clearly, do not start by adding a general resolver. First define a narrower behavior contract. If no adequate supported alternative exists, add one only when the task requires it; do not invent one speculatively.

A released-version reproducer proves reachability, not support. Treat the exact shape as a compatibility requirement only when intentionally covered by public documentation, examples, tests, or typing; required by a durable boundary; or backed by concrete user reliance or maintainer intent. Otherwise record the risk. Require a contract or a concrete consequence under AGENTS.md before adding validation.

## Check the decision at its point of use

When a change relies on representation, identity, ordering or ownership across a boundary, test the assumption before building around it. In the existing contract, name the effect and the evidence its consumer actually uses. Trace one supported operation from its producer through the change to that effect, including the next public operation if it consumes retained state. When an adapter transforms input, compare what validation or approval saw with what the recipient acts on.

Choose the closest supported case where the proposed shortcut and the required rule predict different outcomes. State the expected result and a healthy control using the contract or baseline. For example, two turns can contain identical prompts. After a skipped replacement, which turn should receive a later usage write? Check whether the proposed key can distinguish them at the write. If it cannot, change where the decision is made or what evidence reaches it before adding exceptions.

Use source and existing tests first. Reuse this case in focused verification and review coverage. No separate matrix, extra review or runtime execution is implied. For a local change with no such dependency, the ordinary caller example suffices.

## Review-feedback gate

Use this checkpoint only when feedback changes the scope contract or implementation shape. Reuse unchanged evidence instead of reconstructing it:

```text
Review checkpoint:
- Root cause and required behavior:
- Compatibility evidence and unsupported cases:
- Source of truth:
- Behavior-space change: narrows / unchanged / widens
- Action: focused patch / complexity reset / reject as unsupported
```

Classify each finding as a required-behavior defect, supported compatibility requirement, another combination of the same implementation dimensions, or unrelated issue. Widening the behavior space requires new contract evidence.

Before editing, compare validated findings across rounds, external feedback and handoffs. Group by the rule, who decides it and where its effect becomes observable. Different labels can describe the same failure. Duplicate reports and unrelated fixes under one label do not establish recurrence.

Run the complexity reset before extending the same decision with another condition, protocol hop, compatibility case or test permutation for a second distinct finding. Also reset if a local fix starts tracking another component's lifecycle. Require evidence that the case belongs to the supported contract before adding machinery.

After a reset spec is frozen, classify each later finding as a violation of that spec, an evidence-backed reason to revise it, an intentionally unsupported case, or an unrelated issue. Do not resume incremental patching merely because the new finding is locally fixable.

Example: if successive findings require traversing a direct wrapper, partial, nested wrapper, descriptor, and bound method, do not add another hop. Retain the required callable behavior. Reject ambiguous wrappers before invocation only when the contract or a concrete risk requires it.

## Core decision rules

- Preserve released public APIs, documented behavior, and supported durable boundaries, or provide an explicit migration path.
- Rewrite branch-local interfaces, internal helpers, same-branch tests, and post-release additions on `main` directly unless they already define a supported durable boundary.
- Unreleased persisted schema versions may be renumbered or squashed when intermediate snapshots are intentionally unsupported; update the support set and tests together.
- Do not equate a broad Python or third-party protocol with support for every representable shape.
- Prefer the nearest existing pipeline and one source of truth for schema, documentation, validation, identity, and invocation.
- Treat an interface as everything a caller must know to use the behavior correctly, including ordering, errors, lifecycle, configuration, and performance constraints when relevant; do not judge its size from the signature alone.
- Apply the deletion test before retaining a new abstraction: keep it when removing it would distribute required complexity across callers, but remove it when the complexity itself would disappear.
- Add a replaceable boundary only for demonstrated variation, ownership, or testability. One hypothetical adapter or a test-only indirection is not enough when the existing pipeline already provides a stable boundary.
- Add abstractions, state, classifications, branches, configuration, dependencies, or parallel paths only for a stated requirement, supported contract, or verified risk.
- Prefer deletion or direct replacement for unreleased code. Treat branch-local implementation and tests as disposable.
- When rejection is required, prefer an actionable error at the owning boundary and point to an existing alternative when available.
- Keep unrelated refactors and pre-existing failures out of the patch.
- Test the required behavior, nearest supported path and representative required rejections. Skip permutations without a supported producer, contract or verified risk.
- Call out changes to supported released behavior or durable formats in the plan and handoff.

## Complexity reset

Stop extending the current design when:

- Related findings keep combining the same dimensions, such as wrappers, descriptors, generics, binding, context injection, sync/async classification, or provider variants.
- The patch starts emulating a host-language or third-party protocol or separately infers representations that can drift.
- A narrow requirement starts accumulating recursive resolution, cached modes, parallel state or unrelated subsystem changes.
- Tests enumerate mechanics or the full diff keeps growing while the required scenario remains small.

When a trigger fires:

1. Stop editing and freeze the current revision for analysis instead of addressing comments one by one.
2. Group findings by root cause and re-read the original requirement, scope contract, and supported release or durable boundaries.
3. Write a candidate finding-derived reset spec using those inputs. Do not treat accumulated review explanations, branch-local machinery, or same-branch tests as requirements.
4. Audit the candidate spec against every affected entry point and the nearest supported alternatives. Compare fixing the owner with extending the current patch. Predict one neighboring case the design should already handle and check it alongside a healthy control. If the prediction fails, revisit the design before adding another exception. Freeze the revised spec before resuming edits.
5. Compare the complete diff with the intended merge base, check released compatibility separately, and map each abstraction, branch, and test to the frozen spec as `retain`, `replace`, or `delete`.
6. Delete unmapped machinery. Keep required rejections before the side effects they protect.
7. Rebuild tests around required behavior, supported compatibility, cross-entry-point consistency and representative required rejections.
8. Evaluate later findings against the frozen spec. Stop and record new contract evidence before changing the spec or widening the behavior space.

For a reset triggered by recurrence after a focused fix, use an independent pass within the existing review budget to challenge the design before editing. Reuse existing review evidence when it covers the question. Trace the rule forward from its owner and backward from each distinct kind of observable effect. If work changes hands or waits, follow one supported path through those transitions together. Verify which decision actually governs the effect when it starts. A local check can succeed against a different owner's state. If ownership can change again, test whether the same rule survives that crossing. Keep one representative failure and a healthy control per distinct mechanism.

For work spanning reviews or handoffs, keep the owner, prediction, exclusions and relevant check with the reset spec in the existing plan or notes. On resumption, compare that decision with current instructions, code and evidence. A missed application of a settled rule can use a focused correction within the spec. Revisit a disproved rule or ownership choice. Existing closure and escalation rules still apply. Resuming alone does not trigger a reset or another review.

Use this compact reset spec in the plan or working notes:

```text
Finding-derived reset spec:
- Original required outcome:
- Supported release or durable boundaries:
- Grouped findings and common root cause:
- Invariants across affected entry points:
- Allowed states and behavior:
- Rejected states, failure timing, and side-effect boundary:
- Trusted and untrusted boundaries:
- Single sources of truth:
- Persistence, resume, cleanup, or other lifecycle semantics:
- Non-goals and supported alternatives:
- Representative test categories:
- Diff reset: retain / replace / delete:
```

The candidate spec is a falsifiable design hypothesis, not a record of the current implementation. The audit may correct it before it is frozen. Once frozen, require explicit evidence to revise it and re-run the complete diff mapping after any revision.

Do not wait for the user or reviewer to request this reset when the signals are already present.

## Effectiveness check

Use existing evidence for each applicable question. Resolve gaps before independent review without producing another report.

- Can the required behavior be described without naming internal helper types or reflection mechanics?
- Does the implementation reuse the nearest existing pipeline rather than maintain a parallel interpretation?
- Does every new abstraction and branch map to the scope contract or a verified risk?
- Would deleting each new abstraction merely push required complexity into multiple callers, and does each new boundary correspond to demonstrated variation, ownership, or testability?
- Do required rejections precede the relevant side effects, with a supported alternative identified when available?
- Do tests exercise the highest stable caller boundary that reproduces the required behavior, with expected values independent of the implementation logic?
- Do the complete diff and tests cover the contract without making every constructible permutation supported?
- Does the latest review revision shrink or preserve the behavior space rather than widen it without evidence?
- When a complexity reset occurred, does every retained abstraction, branch, and test map to the frozen reset spec, with later findings classified against it?

## SDK-specific decision rules

- Treat released `RunState`, session persistence, and other explicitly durable serialized state as compatibility-sensitive across commits, processes, and machines.
- When unsupported OpenAI API or provider-adapter behavior already has a released default path, avoid turning it into a default hard error unless the latest release boundary justifies that break. Prefer an opt-in strict mode such as `strict_feature_validation=True`, while keeping the default path compatible through warning, ignoring unsupported data, or a clearly non-empty placeholder.
- For OpenAI API feature gaps, evaluate streaming and non-streaming paths together. Custom tool calls, multi-choice Chat Completions chunks, non-text tool outputs, and similar provider payload differences must not be strict in one path and permissive or malformed in the other.
- When a change creates new public SDK behavior, do not expose it only through hard-coded module globals. Prefer an explicit public configuration object or parameter, preserve the existing default behavior when compatibility-sensitive, and make opt-in SDK defaults explicit.
- For SDK-owned public configuration, accept existing typed objects and equivalent dictionaries at the public input boundary while preserving the internal typed representation. Respect the owning model's validation and extra-field policy instead of recreating arbitrary third-party schema semantics.
- Keep model-specific settings inside the existing `model_settings` parameter. Preserve released constructor arguments, typed-object behavior, and provider request payloads when adding dictionary support.
- Append new optional fields or constructor parameters to public dataclasses and constructors. Do not insert them before existing public fields unless you also provide a compatibility layer and regression coverage for the old positional call shape.
- Treat threshold and quota values as part of the API design when they affect runtime behavior. Distinguish OpenAI platform quota-derived values from defensive SDK defaults; if the value is not anchored in a documented platform limit, avoid making it an unconditional default-on behavior.
- Define `None` semantics deliberately for public configuration. For example, use separate meanings for "feature disabled or no SDK limit", "use SDK default limits", and "disable only this specific limit" rather than relying on implicit truthiness checks.

## When to stop and confirm

Confirm a consequential choice below only when it is not already resolved by the user's request or an approved scope contract. Ordinary remediation within that contract continues through review and verification.

- The change would alter supported behavior shipped in the latest release tag, or concrete evidence shows material reliance on behavior that the release incidentally accepted.
- The change would modify durable external data, protocol formats, or serialized state.
- The correct solution would materially expand beyond the requested outcome or require unrelated architectural work.
- A complexity reset trigger fires and the narrower replacement would change an already released supported contract rather than branch-local code.
- A requested compatibility, deprecation or migration policy leaves a consequential choice unresolved.

## Output expectations

When this skill materially affects the implementation approach, state the decision briefly in your reasoning or handoff, for example:

- `Compatibility boundary: latest release tag v0.x.y; branch-local interface rewrite, no shim needed.`
- `Implementation scope contract: support X; preserve Y; reject Z before side effects; use supported alternative W, or none exists.`
- `Complexity reset: repeated edge-case combinations show the approach is too broad; redesign from the original requirement instead of adding another branch.`
- `Finding-derived reset spec: findings F1-F3 expose invariant X across entry points A-C; freeze that contract, delete unmapped machinery, and review later findings against it.`
