---
name: pr-workflow
description: Pull request authoring and code review rules. Use when starting a big coding job, writing a PR title or body, deciding whether to split a diff into stacked PRs, dispatching reviewers for a diff or PR, or writing a build brief for work where a client and a server both hold the same state.
---

# Splitting a big job
Before starting a big job, split it into small commits that each do one thing and pass the tests on their own. The review brief tells the reviewer to check them one commit at a time. Don't wait for the owner between commits.

# PR authoring
Title: a standalone imperative sentence. Body: open with exactly 3 plain lines: what merging does, what breaks if it's wrong, and how to undo it. When the change is hard to judge from text, add one `Explainer: <url>` line after them. Put the rest in a `<details>` fold: why (issue link + problem), caveats and intentional exclusions, what as short bullets, then a `## Validation` section (commands + results) on every code PR. Teach what the diff can't; never re-narrate the diff or how you produced it; keep it shorter than the diff on small changes. Past ~200 lines, add a "start reading at" pointer. Prefer stacked single-purpose PRs. Before opening a PR, list the separate concerns in the diff. If there is more than one, split them into stacked PRs or say in the body why they belong together. Never use a line-count limit or a blocking size check to decide whether to split a PR; the self-review limit below only picks the review lane.

Write every PR body, PR comment, and review verdict to a file with the file tool first, then pass the file, so quotes and backticks reach GitHub byte for byte:

```sh
gh pr create --title "Add retry to the sync job" --body-file body.md
gh pr comment 123 --body-file verdict.md
```

The same goes for `gh issue create --body-file`, `gh issue comment N --body-file`, and `git commit -F <message.txt>`.

# Review lanes
A small diff gets a self review and no reviewer: when the PR changes at most 80 lines in at most 5 files (the `pr-merge-gate.sh` limit) and none of the risky kinds below, the coordinator reads the whole diff, checks it against what was asked, and records `Self review: pass <full 40-character head SHA> risk=low` as the first line of a PR comment. Only declare low risk after ruling out each risky kind below. If unsure, use blind review. Every other diff gets one blind `reviewer`, which checks the spec and correctness; a diff that changes only layout, styling, or copy gets no other. Add a red-team `reviewer` in parallel when the diff changes stored data, how saved state is loaded, logic that computes results, or takes outward or hard-to-undo actions (sending mail or messages, payments, deletes, unsubscribes, public posts). It gets the artifact plus a threat statement: who controls which inputs, and what the code can do outbound. It tries to make the code break a stated rule, and confirms each finding with a probe against fakes. The threat statement names the attack surface, not expected findings. Each review brief names its lane, `blind` or `red-team`.

The reviewer's severity ratings stand, with two exceptions for the coordinator, the session that reads the review. First, it may move a finding the reviewer rated major to a follow-up issue, without another review round, when all of these hold: the reviewer measured or estimated that it shows up in under about 2% of realistic cases, it loses or corrupts no data, it opens no security hole, and it fails no test. Second, the round cap: from a PR's second review on, the coordinator decides alone, without asking the owner, to fix only findings that lose or corrupt data, break normal use, expose private data or a security hole, or fail a test, and moves every other finding, whatever its rating, to the follow-up issue. A PR gets at most two reviewer runs per lane: the first review and one scoped re-review. After the second, the coordinator fixes what the round cap keeps, reads that fix diff itself, and records the pass. If a kept finding still stands that one more change won't fix, the design is wrong: stop patching, tell the owner what keeps failing, and park the PR. Never start a third review.

The pass rule: a review passes when every finding is minor, was moved under these exceptions, or was fixed as Blind review says. The coordinator files the moved findings as one follow-up issue and links it on the line under its pass verdict; under the round cap, that line also says `Round cap: review <n>, <count> findings moved`.

The reviewer writes its full findings to a file and returns the verdict, a one-line count by severity, and the path; one without a write tool returns the full report. The builder gets the path and reads the file. Delete a PR's findings files once it merges or closes.

A test suite that takes over 10 minutes runs once, on the final commit before merge, by the builder or coordinator. Every review round runs only the checks the diff touches; the reviewer's brief says so and names the commit the slow suite last passed on. If that final run fails, its fix follows Blind review. Suites under 10 minutes run as usual in every round.

# Blind review
A PR's first review is blind and full: give reviewers the artifact and the ticket's acceptance criteria without expected findings. After the blind review, the coordinator reads the fix diff itself and posts the pass comment for the new head, noting that no reviewer checked the fix. A fix goes back to a reviewer once at most, and only when it is larger than the self-review limit and changes stored data, how saved state is loaded, logic that computes results, or an outward or hard-to-undo action. The coordinator makes a fix within the self-review limit itself; a larger one goes to a fresh builder with the branch and the findings file, since a resumed builder re-reads its whole history on every call. That re-review is scoped: its brief gives that lane's earlier findings file and the fix range `<reviewed SHA>..HEAD`; the reviewer confirms each finding fixed, checks the fix diff for regressions, and reports anything else under "Outside this round". A brief may also list files or areas an earlier review verified, each with its commit; the reviewer skips those `git diff <commit>..HEAD` shows unchanged.

The review brief adds no criteria; a criterion found during review goes into the ticket first. Acceptance criteria, in tickets and briefs, state the supported envelope (inputs, rates, platforms, timing) and name what is out of scope. Write an absolute ("any input", "whatever the timing", "never") only for a guarantee whose breach should block a merge.

# Failure model
When a client holds state that a server also holds, the build brief states the failure model before review round 1: each request ends ok, refused, or reply lost; one request at a time per resource; resync from the server after a reply is lost; one source of truth for each list.
