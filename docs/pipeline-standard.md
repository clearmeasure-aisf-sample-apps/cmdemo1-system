# cmdemo1 pipeline standard

Every deployable of the system (workorders' ui, dashboard, system) reaches tdd, uat and prod through the
same gates. A repository supplies parameters only (`pipeline.json`); the gates live here:

| What | Where |
|---|---|
| CI gates G1-G9, one required check `<job> / Pipeline result` | `.github/workflows/std-ci.yml` |
| Release gates R1-R5 (OIDC, built once, release-order guard, notes) | `.github/workflows/std-release.yml` |
| Gates and thresholds (GitOps: the versioned standard) | `std/std-vN.json` (read by std-ci at the pinned std-ref) |
| Shared steps | `.github/actions/std-config`, `std-coverage-gate`, `std-crap-gate`, `std-secret-scan` |
| Proof of the standard itself | `.github/workflows/std-selftest.yml` on the fixture in `std-fixture` |
| Deploy steps D1-D11 | `octopus/` (step templates, rolled out per project) |
| Promotion P1-P7 | `scripts/auto-promote/` |

Releases of the standard are tags `std-vN`. A repository calls
`clearmeasure-aisf-sample-apps/cmdemo1-system/.github/workflows/std-ci.yml@std-v1` with `std-ref: std-v1`, so a change
here reaches it only when it moves its pin. Changes here do not create a system release (system.yml ignores these paths).

## pipeline.json

```json
{
  "deployable": "dashboard",
  "version": { "major": 1, "minor": 0 },
  "language": "dotnet",
  "solution": "Dashboard.sln",
  "dotnet": { "globalJson": "global.json" },
  "format": true,
  "test": { "command": "dotnet test Dashboard.sln -c Release --no-build", "acceptance": "n/a" },
  "coverage": { "baselineFile": "coverage-baseline.json" },
  "codeql": { "languages": ["csharp", "actions"] },
  "artifact": { "kind": "zip", "name": "dashboard-site", "path": "publish/wwwroot",
                "buildCommand": "dotnet publish src/Dashboard -c Release --no-build -o publish" },
  "octopus": { "project": "cmdemo1-dashboard", "packageId": "cmdemo1-dashboard" }
}
```

`artifact.kind` is `zip` (Octopus built-in feed), `image` (`artifact.repository`, pushed to ACR over OIDC, tag
write-locked) or `n/a`. A gate that does not apply is declared `n/a`, never left out. `test.command` receives the
standard's `--logger trx --collect:"XPlat Code Coverage" --results-directory TestResults` arguments.

Also per repository: `crap.baselineFile` (default `crap-baseline.json`: `{"threshold": N, "allowed": {"Type::Method(sig)": score}}`,
threshold at most the standard's `gates.crap.maxThreshold`, may only go down, no method may be added) and
`qodana.baseline` (default `qodana.sarif.json`, required; `qodana: "n/a: <reason>"` only where the standard names no free
linter for the language). The integration build (build, tests, coverage, CRAP) has a hard 10-minute cap (G12).

**`language: "powershell"` (std-v1.3)**, for a repository of scripts and infrastructure code (cmdemo1-system):

```json
{
  "language": "powershell", "solution": "n/a",
  "test": { "command": "pwsh -NoProfile -File scripts/test-ci.ps1", "acceptance": "n/a" },
  "coverage": "n/a: <reason>", "crap": "n/a: <reason>", "dependencies": "n/a: <reason>", "qodana": "n/a: <reason>",
  "psscriptanalyzer": { "baselineFile": "psscriptanalyzer-baseline.json" },
  "powershell": { "paths": ["."] },
  "terraform": { "dirs": ["octopus"], "version": "1.16.4" },
  "codeql": { "languages": ["actions"] },
  "artifact": { "kind": "n/a" }
}
```

G1 parses every PowerShell script under `powershell.paths`, builds every Bicep file there (a warning fails) and runs
`terraform fmt -check`, `init -backend=false` and `validate` in each `terraform.dirs`. G2 is PSScriptAnalyzer
(the standard's pinned version, Error and Warning) against `psscriptanalyzer.baselineFile`
(`{"allowed": {"<Rule> <path>": count}}`): no rule and file may have more findings than its baseline count, and counts
only go down. `test.command` runs as given. Coverage, CRAP, dependencies and Qodana have no tooling for scripts and must
be declared `n/a` with the reason; artifact.kind is `n/a` (the repository releases itself).

## The standard

### 2.1 Principle

One pipeline, nine stages, the same gates everywhere. A repo supplies **parameters only**. A gate that doesn't apply (for example, DB migration for a static site) is explicitly `n/a` in the repo's parameter file and is reported as skipped-by-design in the summary. It is never silently absent.

### 2.2 Standard gate list (every deployable, every deploy)

**PR / CI stage: required checks on every PR, aggregated into ONE required check named `Pipeline result`**

| # | Gate | Pass bar |
|---|---|---|
| G1 | Build | Compile in Release with warnings as errors |
| G2 | Lint/format | `dotnet format --verify-no-changes` (style plus analyzers), or the language equivalent; `terraform fmt`, Bicep build and shell `bash -n` where such files exist |
| G3 | Unit tests | 100% pass |
| G4 | Integration tests | 100% pass (Testcontainers/SQL where the app has a DB) |
| G5 | Coverage / complexity | Cobertura collected; line coverage ≥ a per-repo **ratchet baseline** (can only go up) plus the CRAP gate (the workorders script made shared) |
| G6 | SAST | CodeQL (advanced setup inside the reusable workflow, `security-extended`), no new high or critical findings; Qodana stays an extra for workorders |
| G7 | Dependencies | `dotnet list package --vulnerable --include-transitive` (or `actions/dependency-review-action` on PRs) fails on high or critical; NuGet new-package gate |
| G8 | Secrets | gitleaks CLI on PR and push, plus GitHub secret scanning and push protection on |
| G9 | Acceptance in CI | Required where the app has a UI or API test suite (workorders Playwright); `n/a` must be declared |

**Release stage (only after `Pipeline result` is green on the default branch)**

| # | Gate | Pass bar |
|---|---|---|
| R1 | Versioning | `MAJOR.MINOR.<run>` from ONE place (`pipeline.json`), stamped into the artifact (`/_build` or `build-facts.json`, plus `version.json`) |
| R2 | Package once | One immutable artifact (image tag write-locked, or zip), built once and promoted unchanged tdd → uat → prod |
| R3 | Credentials | GitHub OIDC only (Azure and Octopus); `release` environment restricted to the default branch; no stored secrets, no ACR admin |
| R4 | Release-order guard | Never release a commit older than the newest release (the workorders logic made shared) |
| R5 | Release notes | Commit SHA, commit time, Build URL (for delivery facts and lead time) |

**Deploy stage: the same Octopus step templates and the same order in tdd, uat and prod**

| # | Step (standard step template) | tdd | uat | prod |
|---|---|---|---|---|
| D1 | Sign-off (answered by auto-promote) | – | yes | yes |
| D2 | Record restore point (image or package plus config; DB backup or PITR marker if there's a DB) | yes | yes | yes |
| D3 | Pin version | yes | yes | yes |
| D4 | Migrate DB (`n/a` without a DB) | yes | yes | yes |
| D5 | Deploy (Update deployable / Apply environment) | yes | yes | yes |
| D6 | **Verify deployed**: serving version = release (`/_build` commit and version) | yes | yes | yes |
| D7 | **Health**: `/_healthcheck` Healthy with dependency checks | yes | yes | yes |
| D8 | **Smoke**: the same `Smoke` suite, read-only and safe for prod (Playwright smoke for UIs; HTTP and API probes for API-only apps) | yes | yes | yes |
| D9 | Full acceptance (tdd only; it's destructive or uses a test DB) | yes | – | – |
| D10 | **Auto-rollback** on failure of D5–D8: revert to the restore point, verify the revert, revert the pin, open an issue | yes | yes | yes |
| D11 | Task log has no Error/Warning (test-deployment-logs rule) | yes | yes | yes |

**Promotion stage: the same bar for tdd→uat and uat→prod (ui-auto-promote, generalized as `auto-promote` and driven from system.json)**

| # | Criterion |
|---|---|
| P1 | Green build on the release commit (monitoring workflows excluded, as today) |
| P2 | The previous environment's deployment succeeded, with a clean task log |
| P3 | Health soak: ≥2 Healthy reads ≥5 min apart, the later ≥10 min after deploy, **from the deployable's real health endpoint** (no bare httpOk) |
| P4 | Smoke passed in the previous environment |
| P5 | No `Hold` label in the chain; pipeline or infra change → the 60-minute hold rule (unchanged owner decisions, including the GHSA exemption and test-project exemption). The chain is compared with the commit running in the target; when nothing is deployed there yet (a new environment such as staging), with the release running in the previous environment (owner, Dec 9 2026) |
| P6 | One deployable per environment at a time; a flagged release → `release-held` issue |
| P7 | **Every deployable is covered** (the digital twin, deprecated and removed from every environment on Dec 9 2026, is not one any more) |

**Environment-health signals that never block a release (G11)**
DB capacity, cost and drift are alarms, not deploy gates: they open or update an issue (as drift.yml does) and page. A release gate must judge the release (version, health, smoke, regressions), never only the environment's state. A capacity check may block only if the deploy makes it worse.

### 2.3 Where it lives: recommendation is **cmdemo1-system**

```
cmdemo1-system/
  .github/workflows/std-ci.yml          # reusable (workflow_call): G1–G9 → "Pipeline result"
  .github/workflows/std-release.yml     # reusable: R1–R5 (OIDC, push package, create release)
  .github/actions/std-version/          # composite: reads pipeline.json → MAJOR.MINOR.run
  .github/actions/std-coverage-gate/    # composite: Cobertura ratchet plus CRAP
  .github/actions/std-secret-scan/      # composite: pinned gitleaks CLI
  octopus/step-templates.tf             # D1–D11 as Octopus step templates (octopusdeploy_step_template)
  octopus/projects.tf                   # every project uses the templates, same order
  scripts/auto-promote/                 # P1–P7, deployable table from system.json
  docs/pipeline-standard.md
```

Callers (about 20 lines each):

```yaml
# cmdemo1-dashboard/.github/workflows/pipeline.yml
name: Pipeline
on: { pull_request: {}, push: { branches: [master] }, workflow_dispatch: {} }
jobs:
  ci:
    uses: clearmeasure-aisf-sample-apps/cmdemo1-system/.github/workflows/std-ci.yml@std-v1
    with: { config: pipeline.json }
  release:
    needs: ci
    if: github.event_name != 'pull_request'
    uses: clearmeasure-aisf-sample-apps/cmdemo1-system/.github/workflows/std-release.yml@std-v1
    with: { config: pipeline.json }
    permissions: { id-token: write, contents: read, actions: read }
```

Per-repo parameters (`pipeline.json`, the only thing that varies):

```json
{
  "deployable": "dashboard",
  "version": { "major": 1, "minor": 0 },
  "language": "dotnet",
  "solution": "Dashboard.sln",
  "test": { "unit": "dotnet test Dashboard.sln -c Release --no-build", "integration": "n/a", "acceptance": "n/a" },
  "coverage": { "baselineFile": "coverage-baseline.json" },
  "artifact": { "kind": "zip", "path": "publish/wwwroot" },
  "octopus": { "project": "cmdemo1-dashboard" },
  "health": { "path": "/_healthcheck", "smoke": "probes/smoke.json" },
  "db": "n/a"
}
```

Why system, not a new template repo:
- system already owns the Octopus Terraform (projects, lifecycle, kit scripts), `system.json` (the deployable registry with healthPath and buildPath) and the promoter. CI, deploy and promotion standards then sit in one place under one ruleset.
- It needs no new repo, App, token or role grant, because the repos are public and reusable workflows from a public repo in the same org can be called as they are.
- Callers pin `@std-v1` (a tag), so a template change rolls out on purpose, one repo at a time.

The cost of putting it in system, and its mitigation: a change under `.github/workflows/std-*` would otherwise create a system release, and the system deployment would get the pipeline-change hold. Step 1 adds `std-*` and `.github/actions/**` to system.yml's ignored paths, and the template gets its own `std-selftest.yml`.

Alternative: a new repo `cmdemo1-pipeline`. It gives a cleaner blast radius and its own version tags, but it splits the standard from the Octopus templates and needs a new repo plus its own ruleset. Pick it only if Jeffrey wants template changes kept fully separate from system releases.

### 2.4 Required checks and branch protection (identical ruleset on every deployable repo)

- Target `~DEFAULT_BRANCH`. Block deletion and non-fast-forward. Require a PR (0 approvals; the factory bar is automated).
- Required checks: **`Pipeline result`** plus **`secret-scan`**. Repo extras stay as additional required checks (workorders: NuGet package gate, Refactoring rationale).
- Turn on strict (up to date with the base), **or** turn on the merge queue (`merge_group` trigger in std-ci). Recommend the merge queue, because the factory merges in parallel at WIP 3/8 and strict alone causes rebase churn.
- Bypass: org admin only. Review whether the system App (5274931) still needs bypass on system; it pushes pins to environments/ and could instead be limited to those paths.
- GitHub `release` environment: deployment branches = default branch only.
- Repo settings: secret scanning plus push protection on, Dependabot security updates on, `dependabot.yml` for nuget, github-actions and docker (weekly, grouped). `delete_branch_on_merge` stays **false** (never `--delete-branch`).
- Manage it as code: one org ruleset (`cmdemo1-deployables`) targeting the repos by name, so it can't drift per repo. This needs org-admin rights (Jeffrey's call).

### 2.5 How the factory merge bar ties in

- The factory merge bar becomes simply "`Pipeline result` (plus repo extras) is green on the head SHA, and on the default branch after merge," which is the same check everywhere.
- The aggregator lists every gate, so the bar can't silently skip one (today's workorders bar quietly excludes the disabled Security Scan).
- Lanes still may not edit `.github/`. Template changes come from normal human-reviewed or factory PRs in cmdemo1-system, outside the lanes.
- Pipeline-script changes keep triggering the 60-minute pipeline-change hold through flag 3, which is unchanged.
- Update the pr-merge-quality-bar skill and the board gate to read `Pipeline result`, not the per-job list.

---


## Drift check (std-drift)

`.github/workflows/std-drift.yml` runs `std/drift.sh` nightly (06:41 UTC), on demand, and when `system.json` or `std/**` changes on main. For every repository that `system.json` gives a `pipelineStandard` (active deployables and `pipelineRepositories`) it checks, on the default branch:

- **pin**: a workflow calls `cmdemo1-system/.github/workflows/std-ci.yml@<std-vN>` with the declared version, and any `std-ref` matches it
- **no skipped gate**: `pipeline.json` exists and points at committed coverage, CRAP and Qodana baselines (Qodana may be `n/a` only for `language: none`); no `continue-on-error: true` in a workflow that calls std-ci
- **ruleset**: the default branch requires a pull request and the `<job> / Pipeline result` check
- **the standard itself**: `std/<std-vN>.json` keeps `integrationBuild.timeoutMinutes` at 10 or less, the `std-vN` tag exists, and std-ci at that tag sets `timeout-minutes` of 10 or less on the integration build

Findings go to one issue labelled `std-drift` (opened or commented while anything drifts, closed on the next clean run). Until every repository has finished its rollout step, the issue lists the repositories not yet on the standard; that list is the rollout's to-do list. Repair a finding by moving the repository forward, never by loosening the standard.

**Report-only switch.** `system.json` `pipelineStandardDrift.reportOnly` was `true` during the rollout (the nightly run updated the `std-drift` issue but did not fail). It is `false` since the final rollout step (16, after step 14's org ruleset `cmdemo1-deployables`): any drift updates the issue and fails the run.

## Red build (P1 and R6)

A red build of a commit is a **completed failure** (failure, timed_out, startup_failure, action_required) of a **default-branch** run on that commit, triggered by push or merge queue. A cancelled run is not red, a run of another branch that shares the commit (a branch created at master's head) is not that commit's build, and scheduled or dispatched monitoring runs never count (owner, 2026-11-21). ui-auto-promote flag 1 applies it (#1313); std-release step R6 applies it before a release (std `gates.promotion.redBuild`).

## Versioning (semantic, immutable tags)

Decision, Jeffrey Palermo, Nov 29 2026: tags are immutable.

- A released standard is a git tag `std-vX.Y` on cmdemo1-system plus its file `std/std-vX.Y.json`. Once a tag exists, nothing moves it, and nobody edits its JSON file.
- **Minor (`std-vX.Y+1`)** is for compatible changes: a new check that existing green repos pass, a tool or action bump, or a threshold that only gets stricter where every pinned repo already meets it. **Major (`std-vX+1.0`)** is for a change a repo must act on: a new required gate, a new baseline file, or a renamed input or check.
- **Releasing a version:**
  1. A PR adds `std/std-vX.Y.json` with its `changes` list.
  2. std-selftest is green on main.
  3. Tag the merge commit `std-vX.Y`.
- **std-release `release` (std-v1.4).** Optional in pipeline.json, for a deployable whose build job (not std-ci) makes its packages:
  `"release": { "artifacts": [{"name": "...", "path": "packages"}], "prepare": "pwsh -File scripts/ci/release-prepare.ps1", "image": {"dockerfile": "Dockerfile", "context": ".", "repository": "<slug>/<deployable>"}, "packages": ["packages/X.Database.{version}.nupkg"], "channel": "Default" }`.
  Order: R4 and R6, download, prepare (env VERSION, RUN_ID, RUN_URL, BUILT_AT, GH_TOKEN), packages, image (built, pushed, locked), push packages, release. Keep std-ci's `artifact.kind` at `n/a` with `release.image`.
- **std-ref fails closed (std-v1.3).** std-ci and std-release check out only a released tag (`std-vX` or `std-vX.Y`), without credentials, into `.std`; `self` is accepted only in cmdemo1-system (std-selftest), which uses its own checkout. Any other value fails the job.
- **Consumers pin exact tags.** `system.json` `pipelineStandard` names the tag for each deployable and pipeline repository. The repo's workflow uses `std-ci.yml@std-vX.Y` with `std-ref: std-vX.Y`. std-ci reads `std/<std-ref>.json`. std-drift reports any repo whose pin differs from system.json.
- **Rolling forward:** first a system PR changes `pipelineStandard`, then each repo gets a PR that changes its pin. Drift shows the repos that are still behind.

| Tag | Commit | Changes |
|---|---|---|
| std-v1 | 1cb4019 | First standard: G1–G12 (Qodana G10, CRAP G5b, 10-minute cap G12) and R1–R5 |
| std-v1.1 | (merge of this PR) | R6 red-build rule in std-release (#1314); std-ci reads `std/<std-ref>.json`; checkout v7.0.1 and qodana-action v2026.3 (Dependabot) |
| std-v1.3 | (merge of this PR) | Language profile `powershell` (rollout step 13): PowerShell parse, Bicep build and Terraform validate (G1), PSScriptAnalyzer ratchet (G2), tests as given; coverage, CRAP, dependencies and Qodana declared n/a. dotnet unchanged |
| std-v1.2 | (merge of this PR) | G5b CRAP gate compares compiler-generated members (async state machines, closures, local functions) without their ordinal numbers, so adding a method no longer makes baselined ones NEW; thresholds unchanged |
| std-v1.4 | (merge of this PR) | std-release `release` block (rollout step 12, workorders): extra artifacts, a prepare hook (build facts), an image built from the build's binaries, extra Octopus packages, a channel; tags write- and delete-locked. Gates unchanged |
| std-v1.5 | (merge of this PR) | std-release: the release.artifacts download has a 15-minute step timeout and retries a stalled `gh run download` (240 s per attempt, 3 attempts) (#1575; a stall cancelled workorders Build 2.4.3353). Gates and thresholds unchanged (std-v1.5.json = std-v1.4.json) |
