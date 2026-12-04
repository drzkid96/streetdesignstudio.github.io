# Street Design Studio — standing illustration requirements

## Traffic arrows

Adrian's standing instruction: **use MUTCD arrow styles only, forever.**

- Every new or revised traffic-direction, lane-use and turn arrow must use a
  verified MUTCD or CA MUTCD source contour. Use `pipeline/mutcd_arrows.py` and its
  source catalog, `data/illustrations/source-assets/mutcd-arrows.json`. Use
  `pipeline/mutcd_sign_symbols.py` for sourced sign arrows such as W16-7P.
- Preserve source proportions. Only uniform scaling, rotation and the applicable
  left/right mirror are permitted. Do not invent arrowheads, bend a standard
  symbol to follow a path, stretch its width independently, or join generic
  line arrows to simulate a turn.
- Select the symbol for the actual movement: a pure turn must not use a combined
  through-and-turn symbol. Orient it from the approaching driver's direction.
- Extend the shared catalog only from an identifiable MUTCD/CA MUTCD figure or
  its referenced official marking detail, and record its provenance.
- Engineering dimension lines, annotation leaders and drainage/grade cues remain
  technical annotations. Do not use those generic arrows as traffic symbols.
- Verify revised arrows at the page's inline display size and at full resolution;
  check lane fit, direction, legibility and adjacent dimension labels.

---

## Portfolio-wide agent delivery contract (2026-12-04)

Canonical policy: https://github.com/StreetDesignStudio/streetdesignstudio.github.io/blob/main/docs/quality/agent-orchestration.md . Preserve prior AGENTS.md requirements.

1. Before acting read actual default branch HEAD, relevant source and generators, current PRs/issues, tests, last CI; determine canonical ownership and check other agent activity. One writer per file; independent tasks use separate branches.
2. Convert large ambitions to bounded complete user tasks with explicit acceptance. Maintain the rest as a backlog, prioritize repairing existing PRs, and never relaunch another competing rewrite without evidence.
3. Orchestrator owns outcome; delegate only independent tasks with exact paths, input SHA, tests, stop condition and real available tools. Use simpler execution for mechanical tasks and independent critical review for high-risk deliverables; never invent delegation.
4. Truthfully distinguish `implemented`, `checked`, `committed`, `pr`, `merged`, `deployed`, `verified`, `blocked`; name each PASS/FAIL/BLOCKED/NOT RUN test and environment. Never equate code checks with live website, generated DWG with native grip behavior, or plausible art with official engineering guidance.
5. After two identical failed attempts with no changed evidence, stop that approach, record exact blocker and next action. No silent omissions, proprietary disclosure, tokens/secrets, forced pushes, destructive changes, fabricated geometry or bypassed source-integrity gates.
6. Multi-step work leaves a durable issue/PR receipt: user job, acceptance, base SHA, owned files, commit, checks and links, release state, risks and next exact step. Read it on resumption. Written instructions are not actual branch protections.

## Repository-specific controls

Legacy personal mirror, not the canonical SDS. Preserve existing MUTCD source-contour, figure fidelity and reading-scale requirements. Do not duplicate content development across personal and org repos; only migration/redirect and justified compatibility work here.
