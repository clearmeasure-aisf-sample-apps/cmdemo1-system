# System context (C4 level 1)

```mermaid
C4Context
  title cmdemo1: system context
  Person(owner, "Jeffrey Palermo", "Owner: decisions, approvals, Hold labels")
  Person(users, "Church staff", "Use the work-order app")
  System_Ext(factory, "AI factory", "Works board items into pull requests (the factory bot, Pi lanes)")
  System(cmdemo1, "cmdemo1", "Work orders (ui), health dashboard, digital twin, system (infra and pipeline standard)")
  System_Ext(github, "GitHub", "Repositories, Actions (std-ci / std-release), rulesets, Projects board")
  System_Ext(octopus, "Octopus Deploy", "Releases and deployments tdd -> uat -> prod (Spaces-355)")
  System_Ext(azure, "Azure", "Container Apps, Azure SQL, Service Bus, Event Grid, ACR, Blob, Log Analytics")

  Rel(users, cmdemo1, "Uses", "HTTPS")
  Rel(owner, github, "Reviews, labels, approves")
  Rel(factory, github, "Opens and merges PRs under the merge bar")
  Rel(github, octopus, "std-release creates releases", "OIDC")
  Rel(octopus, azure, "Deploys", "Azure OIDC")
  Rel(github, cmdemo1, "Webhooks to the twin")
  Rel(octopus, cmdemo1, "Subscription webhooks to the twin")
  Rel(azure, cmdemo1, "Event Grid to the twin")
```

| Container | Repository | Runs on | Octopus project |
|---|---|---|---|
| ui (work orders) | cmdemo1-workorders | Container App + Azure SQL | cmdemo1-ui |
| dashboard | cmdemo1-dashboard | static site | cmdemo1-dashboard |
| digital twin | cmdemo1-digitaltwin | Container App + Azure SQL (Basic) + Service Bus | cmdemo1-digitaltwin |
| system | cmdemo1-system | Bicep / Terraform (environments, Octopus) | cmdemo1-system |
