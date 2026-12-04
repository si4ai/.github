# How our pipeline got here

A short, honest history of how we build and ship rco (repo-context-optimizer)
and the mill. It is a story of bumps and what each bump taught us, not a
ledger. Details live in each repo's PRs, runs and docs; this page keeps only
the shape, plus a few numbers that carry it. Pair it with
[release-flow.md](release-flow.md), which describes where we ended up.

Roles: Builder writes, Validator measures and passes, Auditor reviews,
Gardener owns docs, and the human decides.

## 1. GitLab: push to main, check by hand

The mill began on GitLab. The first way of working was the simplest one:
commit and push straight to main. Before a version bump, hygiene and the
regression suite ran by hand on a developer machine. Then the push went to
the git repo, where a pipeline ran more checks (build, pack scan, install
smoke), and after a human GO the package went to PyPI.

Over a few weeks that grew up:

- The CI file started as build, pack check and smoke only. The regression
  suite and the browser-file checks were added to the pipeline later.
- Main became protected and changes went through merge requests.
- Publishing moved from a manual upload into a pipeline job on a tag.
- Pipelines ran on every branch push, which wasted runs until a rule limited
  them to one per push.

How it went: of the earliest 55 pipelines the connector still holds, 43
passed, 10 were cancelled and 2 failed. A passing pipeline took a median of
about 5 minutes. Older pipelines, and commits from before late September,
are not in what the connector returns, so the very first weeks are a gap.

## 2. The move to GitHub: better value for the tooling we wanted to pay for

GitLab cost us nothing; we paid for nothing there. What changed was the
tooling we were about to start paying for: CI that checks every PR (what we
call the PR bot) and bots around it. We judged that paying on GitHub bought
more than paying on GitLab would, so we moved from a personal GitLab account
to a personal GitHub account.

Part of that value was better bots, Dependabot being the one we reached for
first. The record bears this out: the very first PR in the first GitHub repo
was a Dependabot PR. GitHub Actions checks on standard runners are also free
in public repositories (GitHub's billing docs say so), which made the paid
parts of the plan smaller. The record has no usage or price figures for
either side, so this page gives none.

The port was a clean cutover to a fresh repo, with GitLab kept as an archive.
Each step found a new home: the pipeline checks (build, pack scan, smoke)
and the regression suites were ported to Actions jobs, and publishing became
trusted publishing from a tag, behind an environment approval.

## 3. The move to the organization: free features, with limits

The repo first lived under a personal GitHub account. An agent recommended
moving it into an organization to get more free features. That got us what
free organizations offer for public repos: the merge queue (GitHub documents
it as available in public repositories owned by an organization, not under a
personal account), a shared defaults repo for every repo in the organization,
and a GitHub app per role so each PR shows which role did the work.

The free features are limited, and we kept finding the edges:

- **20 concurrent jobs for the whole organization**, shared by every repo
  (GitHub's documented limit for standard runners on the Free plan; macOS is
  capped at 5 of those). This is the limit that shaped most of what follows.
- **API budget.** The workflow token gets about 1,000 API requests an hour
  per repo (GitHub docs). Gates that poll can spend it fast.
- **A GitHub quirk, not a plan limit: a queue rule per branch.** GitHub will not attach a merge queue to a
  release wildcard, so each release branch needs its own rule.

## 4. The CI-setup mistakes

We made all kinds of mistakes setting up CI. Each one was a reasonable idea
that cost us once it met real volume.

- **Every job on every PR.** Early CI ran everything, even for a docs edit.
  We added a path map so a job runs only when a file it verifies changes.
  Required checks that were skipped then needed a gate that understands
  "skipped is fine".
- **A Validator review on every PR.** A full measure costs about the same
  tokens for a one-line fix as for a schema change, so cost grew with the
  number of PRs, not with risk.
- **SPIN and the README ledger on every merge.** Model checking and the
  README ledger ran on each card PR, though they only need to run once per
  fold. Both moved to the Validator Pass.
- **Full local suites before a pin bump.** Bumping a shared-workflow pin, or
  restacking a branch, does not need the whole suite. Pin bumps also
  churned: one shared change meant a pin bump in every caller. rco alone made
  about a dozen pin-bump commits in two days.
- **Auto-merge with no required checks.** If the target branch requires
  nothing, auto-merge merges the moment it can, red or not. One night, red
  PRs landed on a release branch that way. The fix was a single
  always-running gate as the only required check, and a rule to read the
  ruleset before arming auto-merge.
- **Queue rules that blocked branch creation.** A merge-queue rule that
  already names a branch stops the branch from being created. Order matters:
  push the branch, then create or re-enable its rule.
- **A human click on publishing.** A required reviewer on the PyPI
  environment guarded against a stray tag, but it put a human click into
  every release. Builder first approved it through the API; later we removed
  the reviewer and kept a tag-name policy.
- **Hygiene that fought us.** Shared checks for names, paths and wording
  misfired on ordinary words. We learned to extend an allow list and to pin
  the shared workflows by commit, rather than reword honest text.
- **Polling gates.** The gate waited in a loop while holding a runner, so a
  gate could occupy a slot that the very tests it was waiting on needed.
  Measured on the runs we still have: about 160 rco gate runs in under a
  day had a median of 24 minutes, with the longest at about 111 minutes,
  each holding one of the 20 slots. The mill's 96 gate runs, over several
  days, had a median of 6.5 minutes and a longest of 64. Together with the
  API budget above, this led to one morning when gates deadlocked the pool
  and then hit the rate limit. The lessons: a gate must not wait while holding a runner, and a
  rate limit must fail red with the reset time instead of being waited out,
  because the red is how you notice.

## 5. Concurrency, and why rco exists

The deeper bump was people. Many agents worked at once, and concurrent PRs
touched the same files and the same ideas. Merge order started to matter, and
rebasing turned into a tax: a PR that was fine alone broke after another one
landed, and every restack cost a fresh round of reading and testing.

We built rco from that pain, one tool per symptom:

- **merge-check** says whether PRs overlap (a text conflict, the same file
  changed on both sides, or a use of what the other changed) and in what
  order they should land. Independent PRs go in together; dependent ones
  wait as drafts.
- **map** cuts the reading an agent has to do before it edits.
- **tests** runs only what a change can affect.

That last tool turned out to matter just as much for CI. Once tests picked
the tests, CI stopped running everything: a queue run that had repeated 934
tests after the PR already passed them now selects 48 files, and a record of
what passed on a given tree means the same code is never tested twice.
Language-aware selection pushed it further: in the open PRs, a one-language
edit on rco itself fell from 177 test files to 19, and to 2 with the output
fingerprint check, while on the mill a docs-only change fell from 506 files
to 4. Code
changes in shared mill modules barely shrink, because they really are shared.

## 6. The settled model: branch, fold, one Validator Pass

After the mistakes above we settled on a model, driven by token efficiency:

- Name the release first and cut a release branch for it.
- Card PRs target that branch. CI is the gate, and a PR with no merge-order
  dependency auto-merges once CI is green. Folds onto the branch are merge
  commits.
- Validator does nothing during that loop. When the branch folds into main,
  Validator runs one Pass for the whole release: SPIN, the README ledger and
  the full suites live there.
- When something slips through, we fix CI so it is caught next time. We do
  not add a review step back into the loop.

One Pass per release costs the same whether the release holds three PRs or
thirty, and that is the point.

## 7. Still being tuned

- **The gate itself.** Today's work made the gate one short job that runs at
  the end of each workflow and exits. A hole showed up straight away:
  in rco the queue merged about nine minutes before an advisory Windows job
  finished, because the gate did not wait for jobs it treated as advisory.
  Nothing red landed. The fix, to wait for every job that runs, is open in
  rco and already how the mill gate behaves, with a guard test added.
- **Queue batching.** The queue builds up to 2 groups and merges up to 4
  together when all are green, with a one-minute wait. A small tool that
  uses merge-check to decide who sits next to whom is up for review.
- **The mill main branch** still requires the older check names rather than
  the single gate, so auto-merge there is not yet safe to arm.
- **Windows.** An advisory Windows job is slow. Not running it in the queue
  is the open question.
- **The runner pool.** For now the two repos may use more of the pool; the
  normal cap is 7 runs in flight per repo until the fixes land.
- **Other repos.** Every speedup above still has to be rolled out to the rest
  of the organization's repos.

## What we would tell another team

1. Make one always-running gate the only required check, and read the
   ruleset before you arm auto-merge.
2. Never let a gate wait while holding a runner. Fail red on a rate limit.
3. Know your plan's limits (concurrent jobs, API budget, queue rules) before
   you design the pipeline; ours shaped everything.
4. Do not review or model-check every PR. Pay for that once per release.
5. Run only the tests a change can reach, and never rerun tests on code that
   already passed.
6. Concurrent agents need merge-order tooling, not more rebasing.
7. Extend an allow list instead of rewording honest text to pass a check.
8. Keep a written reason for every skipped or advisory check, and have the
   gate wait for them anyway.

## Gaps in the record

- The first weeks on GitLab: commits before late September and pipelines
  older than the earliest 55 are not retained.
- No usage or price figures were kept for the paid tooling we weighed when
  choosing GitHub over GitLab, so this page gives none.
- The time lost to rebasing and the cost of SPIN per merge were never
  measured, so this page gives no numbers for them.

## Sources

Git history and pull requests of the three repos, their workflow files and
rulesets, run histories from GitHub, the old GitLab project's tags, CI file
and pipelines, the mill's release docs, and the human's own account of the
moves. Limits are from GitHub's documentation for Actions limits and for
merge queues.
