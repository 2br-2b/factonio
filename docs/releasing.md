# Releasing Factonio

Only the owner, GitHub user `tozes` (ID `1515772`), can publish a release. One dispatch of the **Release** workflow
(`.github/workflows/release.yml`) on `main` verifies that exact commit with the exhaustive CI graph and then creates tag
`vX.Y.Z` at that SHA and its published, non-draft, non-prerelease GitHub Release. Nothing else publishes: pushes, pull
requests and manual **CI** runs, with or without `full_suite`, never write tags or releases.

## Prepare

1. In a reviewed pull request, set the same new version in `plugin.yaml` (`version:`) and `dashboard/manifest.json`
   (`"version"`). `tools/check_repo_integrity.py` enforces their parity. Merge it to `main`.
2. Optional: dispatch **CI** on `main` with `full_suite` enabled to see the exhaustive result and the
   `sidebar-reports-<run>-<attempt>` benchmark artifact first. This never publishes.
3. Pick a version that has never been used, not even as a draft or deleted release. `v0.5.2` is already published.

## Release

Dispatch **Release** from `main` with the bare version (`0.5.3`, never `v0.5.3`):

```sh
gh workflow run release.yml --repo omnim-ai/factonio --ref main -f version=0.5.3
```

The run has three jobs:

- **Release admission** (read-only): the event, repository, `refs/heads/main`, both the original and the triggering
  actor (login and ID, also re-read from the run attempt API) and the version, which must equal both manifests at the
  dispatched commit.
- **Exhaustive verification** (read-only): `ci.yml` called with `full_suite: true` at the same commit. Lint, all six
  full test shards with owner-context flows, coverage and code health, the Harness hooks (Desktop, property, mutation,
  formal), both formal negative controls (each must exit 1) and both sidebar benchmarks must succeed. Benchmark
  timings are advisory. Missing or invalid samples fail.
- **Publish tag and GitHub Release** (the only job with `contents: write`): no tests, installs or artifact execution.
  It re-admits the attempt, checks the evidence and both benchmark reports for this repository, SHA, run and attempt,
  proves the commit is still on `main`, proves the tag and every release for it (all pages, drafts included) are
  absent, creates the tag, re-checks its target, `main` and release absence, creates the release, then confirms both.

The target is always the dispatched commit (`github.sha`). If `main` advanced during verification, the original commit
is still released as long as it is still reachable from `main`. Otherwise publication is refused.

## Inspect the Result

```sh
gh run view <run-id> --repo omnim-ai/factonio --json headSha,attempt,conclusion
gh api repos/omnim-ai/factonio/git/ref/tags/v0.5.3 --jq .object.sha   # must equal headSha
gh release view v0.5.3 --repo omnim-ai/factonio --json tagName,isDraft,isPrerelease,publishedAt
gh api 'repos/omnim-ai/factonio/releases?per_page=100' --paginate --jq '.[] | select(.tag_name=="v0.5.3") | .id'
```

The publish step prints `{"outcome", "reason", "writes"}` and the run summary repeats the outcome:

- `published`: the tag and release were created and confirmed.
- `denied`: refused before any write. Nothing changed.
- `stopped`: refused or uncertain after attempting a write. `writes` lists every attempted create.

## Concurrent Attempts

Publishers are serialized (`release-publish-omnim-ai-factonio`, never cancelled in progress). GitHub keeps only the
newest pending publisher, so an older pending one may be cancelled before it writes. The second publisher for a version
finds the first one's tag and stops without touching it. Ordinary CI cancellation never affects a release.

## Retries and Recovery

- **Admission or verification failed, or `denied`:** nothing was written. Fix the cause and dispatch a new run, or
  use **Re-run all jobs** as the owner. A complete new attempt produces fresh evidence and may publish.
- **Re-running only failed jobs or only the publish job** is refused: admission and evidence are bound to the attempt
  that produced them. A rerun by anyone other than the owner is refused before any write.
- **`stopped`:** do not retry blindly. Run the inspection commands above, then:
  - Tag at the candidate and no release: the tag is never adopted. Either create the release yourself for that tag
    (`gh release create v0.5.3 --verify-tag --title v0.5.3`) or deliberately delete the tag and dispatch again.
  - Tag at another commit, or a release you did not expect: another writer acted. Reconcile manually.
  - Release present but unconfirmed (for example a timeout): check it with `gh release view`. Do not dispatch again
    for the same version, which would be refused anyway.
- GitHub may reject a tag or release on an older commit whose workflow files differ, using `GITHUB_TOKEN`. That is
  reported as `stopped` or `denied`. Never substitute the tip or a personal token.

## Limits

GitHub has no transaction spanning `main`, a tag and a release. The publisher serializes cooperating runs and re-checks
right before each write, but assumes no other privileged writer rewrites refs between its final check and its write.
It never updates, moves or deletes anything and never repairs a partial result automatically.

## Offline Checks

These need no token, network or Actions run and never change GitHub (Python 3.12+, `actionlint`, `bash`):

```sh
actionlint .github/workflows/*.yml
python3 -B -m unittest discover -s tests -p 'test_owner_release*.py' -v
python3 -B tools/release_probe.py '{}'                       # simulated publication, exit 0
python3 -B tools/release_probe.py '{"version": "v0.5.3"}'    # denied before any write, exit 1
python3 -B tools/release_probe.py '{"fault": "release_timeout"}'  # stopped after attempting both writes, exit 1
```

`tools/release_probe.py` documents every override. It drives the real `tools/release_publish.py` sequence and
`tools/release_policy.py` decisions through the real request transport (inert in-process connection, placeholder
credential) against an in-memory GitHub that already holds `v0.5.2`.
