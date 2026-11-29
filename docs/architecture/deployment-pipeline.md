# Deployment and pipeline (C4 level 2, dynamic)

Every deployable follows the same path; only `pipeline.json` differs. Gate IDs are those of
[pipeline-standard.md](../pipeline-standard.md); thresholds come from `std/std-vN.json`, pinned per repository in
`system.json` (`pipelineStandard`).

```mermaid
flowchart LR
  subgraph PR["Pull request (required: ci / Pipeline result + secret-scan)"]
    direction TB
    G1["G1 build -warnaserror"] --> G2["G2 format/analyzers"] --> G34["G3+G4 tests"] --> G5["G5 coverage ratchet<br/>G5b CRAP gate"]
    G6["G6 CodeQL"]; G7["G7 vulnerable packages"]; G8["G8 gitleaks"]; G9["G9 acceptance"]; G10["G10 Qodana (community)"]
    G12["G12 integration build <= 10 min"]
  end
  PR -->|merge| MAIN["default branch: std-ci again"]
  MAIN --> REL["std-release<br/>R1 version, R2 built once,<br/>R3 OIDC, R4 order guard, R5 notes"]
  REL --> TDD
  subgraph OCT["Octopus (same step templates in every environment)"]
    TDD["tdd: restore point, pin, migrate, deploy,<br/>verify, health, smoke, full acceptance,<br/>auto-rollback on failure"]
    UAT["uat: sign-off, same steps,<br/>read-only smoke"]
    PROD["prod: sign-off, same steps,<br/>read-only smoke"]
  end
  TDD -->|"auto-promote P1-P7:<br/>green build, clean log,<br/>2 healthy reads 5 min apart,<br/>no Hold, pipeline-change 60 min"| UAT
  UAT -->|same bar| PROD
  DRIFT["std-drift (system, scheduled):<br/>pin, ruleset, no skipped gate,<br/>cap <= 10 min, baselines"] -.->|issue or fix PR| PR
```

```mermaid
sequenceDiagram
  participant Dev as Factory lane / developer
  participant GH as GitHub (std-ci)
  participant Rel as std-release
  participant Oct as Octopus
  participant AP as auto-promote (system)
  Dev->>GH: pull request
  GH-->>Dev: ci / Pipeline result (all gates)
  Dev->>GH: merge (no --delete-branch)
  GH->>Rel: green default-branch run
  Rel->>Oct: push artifact, create release (OIDC)
  Oct->>Oct: deploy tdd, verify, smoke, acceptance
  AP->>Oct: health soak, flags; answer Sign-off
  Oct->>Oct: deploy uat, verify, smoke
  AP->>Oct: same bar; answer Sign-off
  Oct->>Oct: deploy prod, verify, smoke; revert on failure
```
